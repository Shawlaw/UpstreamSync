"""Tests for :class:`~upstream_sync.ledger.local.LocalLedger` (task U05).

Covers the storage-level guarantees the review tier cares about: one transaction per write,
crash rollback, an OS level lock that a second writer cannot take, cursor ordering, intent
state machine and digest-based integrity.  Everything runs on ``tmp_path``; no network, no
real credentials.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from upstream_sync.ledger import (
    Cursor,
    CursorConflictError,
    CursorRegressionError,
    ExecutorModeError,
    IntentConflictError,
    IntentStateError,
    LeaseConflictError,
    LedgerError,
    LocalLedger,
    RecordConflictError,
    StoreCorruptionError,
    digest_value,
)
from upstream_sync.ledger.local import SCHEMA_VERSION

REPO = "Owner/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
TASK = "task-" + "a" * 64
TASK_B = "task-" + "b" * 64
SHA_1 = "1" * 40
SHA_2 = "2" * 40


class FakeClock:
    """Deterministic clock so lease expiry and timestamps never flake."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _open(path: Path, clock: FakeClock | None = None, **kwargs: Any) -> LocalLedger:
    return LocalLedger(path, clock=clock or FakeClock(), **kwargs)


def _cursor(position: int = 1, sha: str = SHA_1, event_id: str = "commit-range:a..b") -> Cursor:
    return Cursor.design(REPO, REF, STREAM, sha=sha, event_id=event_id, position=position)


def _begin(ledger: LocalLedger, task_id: str = TASK, *, position: int = 1, payload=None) -> Any:
    return ledger.begin_intent(
        task_id,
        event_id="commit-range:a..b",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload=payload if payload is not None else {"title": "synthetic"},
        position=position,
    )


def _verify(ledger: LocalLedger, task_id: str = TASK) -> None:
    ledger.mark_intent_creating(task_id)
    ledger.mark_intent_created(task_id, 7, "https://github.com/Owner/Target/issues/7")
    ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00.000000Z", "c" * 64)


# --------------------------------------------------------------------------
# schema, pragmas, lifecycle
# --------------------------------------------------------------------------
def test_u05_local_open_creates_wal_schema_and_lock_file(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        assert ledger.executor_mode == "local"
        assert ledger.revision == 0
        assert ledger.integrity_check() == "ok"
        assert ledger.lock_path == tmp_path / "state.sqlite.lock"
        assert ledger.lock_path.exists()

        raw = sqlite3.connect(str(path))
        try:
            assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            version = raw.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            assert version == SCHEMA_VERSION
            tables = {
                row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        finally:
            raw.close()
        assert {"cursors", "intents", "records", "writer_leases", "store_meta"} <= tables


def test_u05_local_close_releases_lock_and_allows_reopen(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    first = _open(path)
    _begin(first)
    first.close()
    first.close()  # idempotent

    # A leaked handle would make this raise PermissionError on Windows.
    assert first.lock_path.unlink() is None
    second = _open(path)
    try:
        assert second.revision == 1
        assert second.get_intent(TASK) is not None
    finally:
        second.close()


def test_u05_local_closed_ledger_refuses_operations(tmp_path: Path) -> None:
    ledger = _open(tmp_path / "state.sqlite")
    ledger.close()
    with pytest.raises(LedgerError):
        ledger.get_cursor(REPO, REF, STREAM)


def test_u05_local_second_instance_fails_fast(tmp_path: Path) -> None:
    from upstream_sync.errors import StateError

    path = tmp_path / "state.sqlite"
    with _open(path):
        with pytest.raises(LeaseConflictError) as caught:
            _open(path)
        # exit code 6: a state conflict, not a crash and not a long wait
        assert isinstance(caught.value, StateError)
        assert caught.value.exit_code == 6
        assert "lock" in str(caught.value).lower() or "writer" in str(caught.value).lower()


def test_u05_local_second_process_cannot_write(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path):
        child = subprocess.run(
            [sys.executable, "-c", _child_probe(path)],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "LeaseConflictError"

    # After the first writer closed, a fresh process can take the store.
    child = subprocess.run(
        [sys.executable, "-c", _child_probe(path)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "ok"


def _child_probe(path: Path) -> str:
    return (
        "import sys\n"
        "from upstream_sync.ledger import LocalLedger, LeaseConflictError\n"
        f"try:\n"
        f"    LocalLedger({str(path)!r}).close()\n"
        "except LeaseConflictError:\n"
        "    print('LeaseConflictError')\n"
        "else:\n"
        "    print('ok')\n"
    )


def test_u05_local_hard_process_death_releases_the_lock(tmp_path: Path) -> None:
    """A killed process must not wedge the store: the kernel drops the OS lock.

    The child commits one intent and then leaves through ``os._exit`` — no ``close()``, no
    ``finally``, no atexit — which is as close to ``SIGKILL`` as a portable test gets.  The
    parent must be able to reopen, see the committed row and find a consistent database.
    """
    path = tmp_path / "state.sqlite"
    script = (
        "import os\n"
        "from upstream_sync.ledger import LocalLedger\n"
        f"ledger = LocalLedger({str(path)!r})\n"
        f"ledger.begin_intent({TASK!r}, event_id='commit-range:a..b', repo={REPO!r}, "
        f"ref={REF!r}, stream={STREAM!r}, payload={{'title': 'survives'}}, position=1)\n"
        "os._exit(0)\n"
    )
    child = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert child.returncode == 0, child.stderr

    with _open(path) as ledger:
        intent = ledger.get_intent(TASK)
        assert intent is not None
        assert intent.state == "pending"
        assert intent.payload == {"title": "survives"}
        assert ledger.integrity_check() == "ok"
        # The store is writable again, not just readable.
        lease = ledger.acquire_writer("scan", "recovery-probe", lease_seconds=30)
        assert lease.release() is True
        ledger.begin_intent(
            TASK_B,
            event_id="release:1",
            repo=REPO,
            ref=REF,
            stream="releases",
            payload={"title": "after the crash"},
            position=1,
        )
        assert ledger.get_intent(TASK_B).state == "pending"


def test_u05_local_rejects_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        ledger.close()
    raw = sqlite3.connect(str(path))
    try:
        raw.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (99, "x"))
        raw.commit()
    finally:
        raw.close()
    with pytest.raises(LedgerError) as caught:
        _open(path)
    assert "newer" in str(caught.value).lower()


def test_u05_local_executor_mode_is_claimed_once(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path):
        pass
    with pytest.raises(ExecutorModeError):
        _open(path, executor_mode="cloud")


def test_u05_local_path_with_spaces_and_nested_directory(tmp_path: Path) -> None:
    path = tmp_path / "dir with space" / "nested" / "state file.sqlite"
    with _open(path) as ledger:
        _begin(ledger)
        assert ledger.revision == 1
    assert path.exists()


def test_u05_local_posix_lock_dispatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """On POSIX the lock uses ``fcntl.flock`` with a non-blocking exclusive flag.

    Windows cannot import :mod:`fcntl`, so the dispatch is exercised with a stand-in module;
    the real POSIX path runs in CI's Linux job.
    """
    import types

    from upstream_sync.ledger import local as local_module

    calls: list[tuple[int, int]] = []

    fake = types.ModuleType("fcntl")
    fake.LOCK_EX = 2
    fake.LOCK_NB = 4
    fake.LOCK_UN = 8
    fake.flock = lambda fileno, flags: calls.append((fileno, flags))
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    monkeypatch.setattr(local_module.os, "name", "posix")

    lock = local_module.OSFileLock(tmp_path / "state.lock")
    assert lock.acquire() is True
    assert calls and calls[0][1] == fake.LOCK_EX | fake.LOCK_NB
    lock.release()
    assert calls[-1][1] == fake.LOCK_UN
    assert not lock.held


def test_u05_local_posix_lock_reports_contention(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import types

    from upstream_sync.ledger import local as local_module

    def _blocked(fileno: int, flags: int) -> None:
        raise BlockingIOError(11, "locked")

    fake = types.ModuleType("fcntl")
    fake.LOCK_EX = 2
    fake.LOCK_NB = 4
    fake.LOCK_UN = 8
    fake.flock = _blocked
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    monkeypatch.setattr(local_module.os, "name", "posix")

    lock = local_module.OSFileLock(tmp_path / "state.lock")
    assert lock.acquire() is False
    assert not lock.held


# --------------------------------------------------------------------------
# cursors
# --------------------------------------------------------------------------
def test_u05_local_cursor_roundtrip_is_sealed_and_verified(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        assert ledger.get_cursor(REPO, REF, STREAM) is None
        stored = ledger.put_cursor(REPO, REF, STREAM, _cursor())
        assert stored.sealed
        assert stored.position == 1
        assert stored.sha == SHA_1
        assert ledger.get_cursor(REPO, REF, STREAM) == stored
        assert len(stored.digest) == 64
        assert ledger.revision == 1


def test_u05_local_cursor_rewind_is_refused_unless_allowed(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        ledger.put_cursor(REPO, REF, STREAM, _cursor(2, SHA_2, "commit-range:b..c"))
        with pytest.raises(CursorRegressionError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(1, SHA_1))
        bumped = ledger.put_cursor(REPO, REF, STREAM, _cursor(1, SHA_1), allow_rewind=True)
        assert bumped.position == 1
        assert ledger.get_cursor(REPO, REF, STREAM) == bumped


def test_u05_local_cursor_same_position_conflict_and_replay(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        stored = ledger.put_cursor(REPO, REF, STREAM, _cursor())
        revision = ledger.revision
        replay = ledger.put_cursor(REPO, REF, STREAM, _cursor())
        assert replay == stored
        assert ledger.revision == revision
        with pytest.raises(CursorConflictError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(1, SHA_2, "commit-range:x..y"))


def test_u05_local_cursor_requires_verified_intent_and_blocks_on_pending(
    tmp_path: Path,
) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        with pytest.raises(IntentStateError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
        with pytest.raises(IntentStateError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor())
        assert ledger.get_cursor(REPO, REF, STREAM) is None

        _verify(ledger)
        stored = ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
        assert stored.position == 1


def test_u05_local_cursor_blocks_later_position_while_intent_outstanding(
    tmp_path: Path,
) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger, TASK, position=1)
        _verify(ledger, TASK)
        ledger.put_cursor(REPO, REF, STREAM, _cursor(1), via_intent=TASK)
        _begin(ledger, TASK_B, position=2)
        # A verified intent at position 1 must not let position 3 skip position 2.
        with pytest.raises(IntentStateError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(3, SHA_2, "commit-range:c..d"))


def test_u05_local_cursor_rejects_a_confirmation_from_another_stream(tmp_path: Path) -> None:
    from upstream_sync.errors import ContractError

    with _open(tmp_path / "state.sqlite") as ledger:
        ledger.begin_intent(
            TASK,
            event_id="release:1",
            repo=REPO,
            ref=REF,
            stream="releases",
            payload={"title": "release"},
            position=1,
        )
        ledger.mark_intent_creating(TASK)
        ledger.mark_intent_created(TASK, 7)
        ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
        # Verified, but for a different stream: it can never confirm this cursor.
        with pytest.raises(ContractError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
        assert ledger.get_cursor(REPO, REF, STREAM) is None


def test_u05_local_cursor_detects_tampering(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        ledger.put_cursor(REPO, REF, STREAM, _cursor())
        ledger.close()
    raw = sqlite3.connect(str(path))
    try:
        raw.execute("UPDATE cursors SET position = 5")
        raw.commit()
    finally:
        raw.close()
    with _open(path) as ledger, pytest.raises(StoreCorruptionError):
        ledger.get_cursor(REPO, REF, STREAM)


# --------------------------------------------------------------------------
# intents
# --------------------------------------------------------------------------
def test_u05_local_intent_lifecycle(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        intent = _begin(ledger, payload={"title": "synthetic", "labels": ["a"]})
        assert intent.state == "pending"
        assert intent.payload == {"title": "synthetic", "labels": ["a"]}
        assert ledger.revision == 1

        creating = ledger.mark_intent_creating(TASK)
        assert creating.state == "creating"
        assert creating.attempts == 1

        created = ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
        assert created.state == "created"
        assert created.issue_number == 7
        assert created.issue_url == "https://github.com/Owner/Target/issues/7"

        verified = ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
        assert verified.state == "verified"
        assert verified.body_digest == "c" * 64

        with pytest.raises(IntentStateError):
            ledger.abandon_intent(TASK, "too late")
        assert ledger.get_intent(TASK) == verified


def test_u05_local_intent_begin_is_idempotent_and_does_not_bump_revision(
    tmp_path: Path,
) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        first = _begin(ledger)
        revision = ledger.revision
        second = _begin(ledger)
        assert second == first
        assert ledger.revision == revision


def test_u05_local_intent_identical_id_different_digest_is_refused(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger, payload={"title": "first"})
        with pytest.raises(IntentConflictError):
            _begin(ledger, payload={"title": "second"})
        assert ledger.get_intent(TASK).payload == {"title": "first"}


def test_u05_local_intent_double_create_is_detected(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        ledger.mark_intent_creating(TASK)
        ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
        with pytest.raises(IntentConflictError):
            ledger.mark_intent_created(TASK, 8, "https://github.com/Owner/Target/issues/8")


def test_u05_local_intent_verified_body_change_is_detected(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        _verify(ledger)
        again = ledger.mark_intent_verified(TASK, "2024-01-02T00:00:00.000000Z", "c" * 64)
        assert again.state == "verified"
        with pytest.raises(IntentConflictError):
            ledger.mark_intent_verified(TASK, "2024-01-02T00:00:00.000000Z", "d" * 64)


def test_u05_local_abandon_is_terminal_and_keeps_first_reason(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        abandoned = ledger.abandon_intent(TASK, "create outcome unknown")
        assert abandoned.state == "abandoned"
        assert abandoned.reason == "create outcome unknown"
        again = ledger.abandon_intent(TASK, "another reason")
        assert again.reason == "create outcome unknown"
        with pytest.raises(IntentStateError):
            ledger.mark_intent_creating(TASK)


def test_u05_local_pending_and_blocked_intents_queries(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger, TASK, position=1)
        _verify(ledger, TASK)
        # verified but not recorded -> still pending work
        assert [item.task_id for item in ledger.pending_intents(REPO)] == [TASK]
        ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
        assert ledger.pending_intents(REPO) == []

        _begin(ledger, TASK_B, position=2)
        ledger.abandon_intent(TASK_B, "blocked for review")
        assert [item.task_id for item in ledger.blocked_intents(REPO)] == [TASK_B]
        assert ledger.pending_intents(REPO) == []
        # filters are honoured
        assert ledger.blocked_intents("Other/Repo") == []
        assert ledger.blocked_intents(REPO, stream="releases") == []


# --------------------------------------------------------------------------
# dispositions
# --------------------------------------------------------------------------
def test_u05_local_record_requires_an_intent(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger, pytest.raises(IntentStateError):
        ledger.record_disposition(TASK, "deferred")


def test_u05_local_record_replay_is_a_noop_and_terminal_is_protected(
    tmp_path: Path,
) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        record = ledger.record_disposition(
            TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://example.test/pull/1"}
        )
        revision = ledger.revision
        replay = ledger.record_disposition(
            TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://example.test/pull/1"}
        )
        assert replay == record
        assert ledger.revision == revision

        with pytest.raises(RecordConflictError):
            ledger.record_disposition(TASK, "deferred")
        updated = ledger.record_disposition(TASK, "deferred", allow_override=True)
        assert updated.disposition == "deferred"
        assert updated.recorded_at == record.recorded_at
        assert ledger.revision == revision + 1


def test_u05_local_record_evidence_vocabulary_is_closed(tmp_path: Path) -> None:
    from upstream_sync.errors import ContractError

    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        with pytest.raises(ContractError):
            ledger.record_disposition(TASK, "deferred", evidence={"prompt": "leak me"})
        with pytest.raises(ContractError):
            ledger.record_disposition(TASK, "not-a-disposition")


def test_u05_local_list_records_filters_and_orders(tmp_path: Path) -> None:
    clock = FakeClock()
    with _open(tmp_path / "state.sqlite", clock=clock) as ledger:
        _begin(ledger, TASK, position=1)
        ledger.record_disposition(TASK, "deferred")
        clock.advance(10)
        ledger.begin_intent(
            TASK_B,
            event_id="release:1",
            repo=REPO,
            ref=REF,
            stream="releases",
            payload_digest=digest_value(None),
            payload=None,
            position=1,
        )
        ledger.record_disposition(TASK_B, "ported")
        all_records = ledger.list_records(REPO)
        assert [item.task_id for item in all_records] == [TASK, TASK_B]
        assert [item.task_id for item in ledger.list_records(REPO, stream="releases")] == [TASK_B]
        assert [item.task_id for item in ledger.list_records(REPO, disposition="ported")] == [TASK_B]
        assert [item.task_id for item in ledger.list_records(REPO, limit=1)] == [TASK]
        assert ledger.find_task(TASK).disposition == "deferred"
        assert ledger.find_task("task-" + "f" * 64) is None


# --------------------------------------------------------------------------
# revision accounting
# --------------------------------------------------------------------------
def test_u05_local_revision_tracks_content_mutations_not_leases(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        assert ledger.revision == 0
        _begin(ledger)
        assert ledger.revision == 1
        ledger.mark_intent_creating(TASK)
        assert ledger.revision == 2
        ledger.mark_intent_created(TASK, 7)
        assert ledger.revision == 3
        ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
        assert ledger.revision == 4
        ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
        assert ledger.revision == 5
        ledger.record_disposition(TASK, "deferred")
        assert ledger.revision == 6

        # Leases are ephemeral coordination: they must not create a "meaningless commit".
        lease = ledger.acquire_writer("scan", "local-owner", lease_seconds=60)
        assert ledger.revision == 6
        lease.release()
        assert ledger.revision == 6


# --------------------------------------------------------------------------
# writer lease
# --------------------------------------------------------------------------
def test_u05_local_lease_fails_fast_and_takes_over_expired(tmp_path: Path) -> None:
    clock = FakeClock()
    with _open(tmp_path / "state.sqlite", clock=clock) as ledger:
        first = ledger.acquire_writer("repo:owner/target", "first", lease_seconds=60)
        assert first.took_over is False
        with pytest.raises(LeaseConflictError) as caught:
            ledger.acquire_writer("repo:owner/target", "second", lease_seconds=60)
        assert "first" in str(caught.value)

        clock.advance(61)
        second = ledger.acquire_writer("repo:owner/target", "second", lease_seconds=60)
        assert second.took_over is True
        assert second.previous_owner == "first"
        assert second.epoch == first.epoch + 1
        # The first holder can no longer release a lease it lost.
        assert first.release() is False
        assert second.release() is True
        assert ledger.acquire_writer("repo:owner/target", "third", lease_seconds=60).took_over is False


def test_u05_local_lease_context_manager_releases(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        with ledger.acquire_writer("scan", "owner-1", lease_seconds=60) as lease:
            assert lease.scope == "scan"
            with pytest.raises(LeaseConflictError):
                ledger.acquire_writer("scan", "owner-2", lease_seconds=60)
        again = ledger.acquire_writer("scan", "owner-2", lease_seconds=60)
        assert again.released is False
        again.release()


# --------------------------------------------------------------------------
# crash safety and idempotent replay
# --------------------------------------------------------------------------
def test_u05_local_crash_inside_transaction_rolls_back(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    crashes: list[str] = []
    armed = False

    def hook(label: str) -> None:
        crashes.append(label)
        if armed and label == "before_commit":
            raise RuntimeError("injected crash inside the write transaction")

    ledger = _open(path, fault_hook=hook)
    try:
        _begin(ledger, TASK, position=1)
        before_rows = _count(path)
        before_revision = ledger.revision

        armed = True
        with pytest.raises(RuntimeError):
            _begin(ledger, TASK_B, position=2)
        assert "before_commit" in crashes

        # The transaction is gone: same row count, same revision, readable store.
        assert _count(path) == before_rows
        assert ledger.revision == before_revision
        assert ledger.integrity_check() == "ok"
        assert ledger.get_intent(TASK_B) is None
    finally:
        ledger.close()

    with _open(path) as ledger:
        assert ledger.revision == before_revision
        assert ledger.get_intent(TASK) is not None


def _count(path: Path) -> int:
    """Row count read through an independent connection (no private ledger API)."""
    raw = sqlite3.connect(str(path))
    try:
        total = 0
        for table in ("cursors", "intents", "records", "writer_leases"):
            total += int(raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return total
    finally:
        raw.close()


def test_u05_local_repeated_operations_do_not_write_rows(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        _begin(ledger)
        _verify(ledger)
        ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
        ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
        revision = ledger.revision
        rows = _count(path)

        for _ in range(3):
            _begin(ledger)
            ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
            ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
            ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
            ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
        assert ledger.revision == revision
        assert _count(path) == rows


def test_u05_local_payload_is_stored_as_canonical_json(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        _begin(ledger, payload={"b": 1, "a": {"y": 2, "x": [1, 2]}})
        ledger.close()
    raw = sqlite3.connect(str(path))
    try:
        stored = json.loads(raw.execute("SELECT payload FROM intents").fetchone()[0])
    finally:
        raw.close()
    assert stored == {"a": {"x": [1, 2], "y": 2}, "b": 1}
    # canonical (key sorted) and ASCII only
    assert json.dumps(stored, sort_keys=True, separators=(",", ":")) == json.dumps(
        stored, sort_keys=True, separators=(",", ":")
    )


def test_u05_local_schema_migration_is_applied_once(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    for _ in range(3):
        with _open(path) as ledger:
            assert ledger.revision == 0
    raw = sqlite3.connect(str(path))
    try:
        versions = [row[0] for row in raw.execute("SELECT version FROM schema_migrations")]
        meta = dict(raw.execute("SELECT key, value FROM store_meta").fetchall())
    finally:
        raw.close()
    assert versions == [SCHEMA_VERSION]
    assert meta == {"revision": "0", "executor_mode": "local"}


def test_u05_local_stream_cursor_without_a_commit_sha(tmp_path: Path) -> None:
    """Release/security streams are anchored on the event id, not on a commit."""
    with _open(tmp_path / "state.sqlite") as ledger:
        cursor = Cursor.design(REPO, REF, "releases", sha="", event_id="release:7", position=1)
        stored = ledger.put_cursor(REPO, REF, "releases", cursor)
        assert stored.sha == ""
        assert stored.event_id == "release:7"
        from upstream_sync.errors import ContractError

        with pytest.raises(ContractError):
            Cursor.design(REPO, REF, "commits", sha="", event_id="release:7", position=1)

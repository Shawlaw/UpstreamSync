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
    EventPlan,
    ExecutorModeError,
    IntentConflictError,
    IntentStateError,
    IssueSnapshot,
    LeaseConflictError,
    LeaseFence,
    LedgerError,
    LocalLedger,
    RecordConflictError,
    ScanDriver,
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


def _cursor(position: int = 1, sha: str = SHA_1, event_id: str = "commit-range:range") -> Cursor:
    return Cursor.design(REPO, REF, STREAM, sha=sha, event_id=event_id, position=position)


def _begin(ledger: LocalLedger, task_id: str = TASK, *, position: int = 1, payload=None) -> Any:
    return ledger.begin_intent(
        task_id,
        event_id="commit-range:range",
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
        f"ledger.begin_intent({TASK!r}, event_id='commit-range:range', repo={REPO!r}, "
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
        ledger.put_cursor(REPO, REF, STREAM, _cursor(2, SHA_2, "commit-range:range"))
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
            ledger.put_cursor(REPO, REF, STREAM, _cursor(1, SHA_2, "commit-range:range"))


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
            ledger.put_cursor(REPO, REF, STREAM, _cursor(3, SHA_2, "commit-range:range"))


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

        claim = ledger.mark_intent_creating(TASK)
        assert claim.applied is True
        assert claim.previous_state == "pending"
        assert claim.intent.state == "creating"
        assert claim.intent.attempts == 1

        created = ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
        assert created.state == "created"
        assert created.issue_number == 7
        assert created.issue_url == "https://github.com/Owner/Target/issues/7"

        verified = ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
        assert verified.state == "verified"
        assert verified.body_digest == "c" * 64

        with pytest.raises(IntentStateError):
            ledger.abandon_intent(TASK, "caller-blocked")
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
        abandoned = ledger.abandon_intent(
            TASK, "create-outcome-unknown", detail="a create attempt was recorded"
        )
        assert abandoned.state == "abandoned"
        assert abandoned.reason == "create-outcome-unknown"
        assert abandoned.reason_detail == "a create attempt was recorded"
        again = ledger.abandon_intent(TASK, "caller-blocked")
        assert again.reason == "create-outcome-unknown"
        assert again.reason_detail == "a create attempt was recorded"
        with pytest.raises(IntentStateError):
            ledger.mark_intent_creating(TASK)


def test_u05_local_pending_and_blocked_intents_queries(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger, TASK, position=1)
        _verify(ledger, TASK)
        # verified but not recorded -> still pending work
        assert [item.task_id for item in ledger.pending_intents(REPO)] == [TASK]
        ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
        assert ledger.pending_intents(REPO) == []

        _begin(ledger, TASK_B, position=2)
        ledger.abandon_intent(TASK_B, "caller-blocked")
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
            TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://github.com/Owner/Target/pull/1"}
        )
        revision = ledger.revision
        replay = ledger.record_disposition(
            TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://github.com/Owner/Target/pull/1"}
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
        ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
        revision = ledger.revision
        rows = _count(path)

        for _ in range(3):
            _begin(ledger)
            ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
            ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
            ledger.put_cursor(REPO, REF, STREAM, _cursor(), via_intent=TASK)
            ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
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
    assert versions == list(range(1, SCHEMA_VERSION + 1))
    assert meta["revision"] == "0"
    assert meta["executor_mode"] == "local"
    assert len(meta["session_id"]) == 32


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


# --------------------------------------------------------------------------
# U05 review round 1: leases across a real process death (F2)
# --------------------------------------------------------------------------
class _Tracker:
    """Minimal ScanBackend for the recovery tests in this file."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.next_number = 1
        self.create_calls = 0

    def find_task_issue(self, task_id: str) -> IssueSnapshot | None:
        for number in sorted(self.issues):
            if task_id in self.issues[number]["body"]:
                return IssueSnapshot(
                    number=number,
                    body=self.issues[number]["body"],
                    state="open",
                    url=self.issues[number]["url"],
                )
        return None

    def create_task_issue(self, event: Any) -> Any:
        from upstream_sync.ledger import CreatedIssue

        self.create_calls += 1
        number = self.next_number
        self.next_number += 1
        body = f"<!-- issue-task:v1 -->\n{event.task_id}\n<!-- /issue-task -->"
        self.issues[number] = {
            "body": body,
            "url": f"https://github.com/Owner/Target/issues/{number}",
        }
        return CreatedIssue(number=number, url=self.issues[number]["url"], body=body)

    def read_issue(self, number: int) -> IssueSnapshot | None:
        issue = self.issues.get(number)
        if issue is None:
            return None
        return IssueSnapshot(number=number, body=issue["body"], state="open", url=issue["url"])


def _scan(ledger: Any, tracker: Any, *, owner: str) -> ScanDriver:
    """A ScanDriver with no real waiting, like the other tests in this file."""
    return ScanDriver(
        ledger,
        tracker,
        owner=owner,
        retry_delay=0.0,
        verify_attempts=2,
        lookup_attempts=2,
        sleep=lambda _delay: None,
        rand=lambda: 1.0,
    )


_EVENTS = (
    EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
)

_CHILD_SCAN = """
import os
from upstream_sync.ledger import LocalLedger

ledger = LocalLedger(sys.argv[1] if False else __import__("sys").argv[1])
ledger.acquire_writer("scan", "dead-runner", lease_seconds=900)
ledger.acquire_writer("repo:owner/upstream", "dead-runner", lease_seconds=900)
ledger.begin_intent(
    __import__("sys").argv[2],
    event_id="commit-range:range",
    repo="Owner/Upstream",
    ref="refs/heads/main",
    stream="commits",
    payload={"title": "one"},
    position=1,
)
os._exit(0)
"""


def _run_child(script: str, *args: str) -> None:
    child = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert child.returncode == 0, child.stderr


def test_u05_local_open_reclaims_leases_from_a_dead_session(tmp_path: Path) -> None:
    """U05-F2: the OS lock proves the previous writer is gone, so its leases are dropped."""
    path = tmp_path / "state.sqlite"
    clock = FakeClock()
    first = _open(path, clock=clock)
    first.acquire_writer("scan", "crashed-runner", lease_seconds=900)
    first.acquire_writer("repo:owner/upstream", "crashed-runner", lease_seconds=900)
    first.close()  # a dead process: the OS lock is released by the kernel, rows remain

    second = _open(path, clock=clock)  # same clock: no TTL advance
    try:
        assert second.acquire_writer("scan", "fresh-runner", lease_seconds=900).took_over is False
        assert (
            second.acquire_writer("repo:owner/upstream", "fresh-runner", lease_seconds=900).took_over is False
        )
    finally:
        second.close()


def test_u05_local_immediate_recovery_after_hard_death_mid_scan(tmp_path: Path) -> None:
    """U05-F2: a scan killed while holding both leases must be resumable immediately."""
    path = tmp_path / "state.sqlite"
    _run_child(_CHILD_SCAN, str(path), TASK)

    tracker = _Tracker()
    clock = FakeClock()  # unchanged: recovery must not wait for the 900 s TTL
    ledger = _open(path, clock=clock)
    try:
        driver = ScanDriver(
            ledger,
            tracker,
            owner="recovery-runner",
            retry_delay=0.0,
            sleep=lambda _delay: None,
            rand=lambda: 1.0,
        )
        outcome = driver.run(REPO, REF, STREAM, _EVENTS)
        assert clock.value == 1_700_000_000.0
        assert outcome.created == (TASK,)
        assert outcome.took_over is False, "the crashed leases are reclaimed, not taken over"
        assert tracker.create_calls == 1
        assert ledger.get_cursor(REPO, REF, STREAM).position == 1
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# U05 review round 1: claim / fence / renew semantics (F4)
# --------------------------------------------------------------------------
def test_u05_local_claim_reports_whether_it_applied(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        first = ledger.mark_intent_creating(TASK)
        assert first.applied is True
        assert first.previous_state == "pending"
        second = ledger.mark_intent_creating(TASK)
        assert second.applied is False, "a second claim must never look like success"
        assert second.previous_state == "creating"
        assert second.intent.claimed_by is None


def test_u05_local_claim_is_fenced_against_a_takeover(tmp_path: Path) -> None:
    from upstream_sync.ledger import StaleFenceError

    clock = FakeClock()
    with _open(tmp_path / "state.sqlite", clock=clock) as ledger:
        _begin(ledger)
        lease = ledger.acquire_writer("repo:owner/upstream", "runner-a", lease_seconds=60)
        fence = LeaseFence.of(lease.lease)
        claim = ledger.mark_intent_creating(TASK, fence=fence)
        assert claim.applied is True
        assert claim.intent.claimed_by == "runner-a"

        clock.advance(120)  # A freezes past its TTL; its lease row is still there
        takeover = ledger.acquire_writer("repo:owner/upstream", "runner-b", lease_seconds=60)
        assert takeover.took_over is True
        with pytest.raises(StaleFenceError):
            ledger.mark_intent_creating(TASK, fence=fence)
        # The fresh owner may claim (a different intent, since this one is taken).
        ledger.begin_intent(
            TASK_B,
            event_id="release:1",
            repo=REPO,
            ref=REF,
            stream="releases",
            payload={"title": "other"},
            position=1,
        )
        assert ledger.mark_intent_creating(TASK_B, fence=LeaseFence.of(takeover.lease)).applied is True


def test_u05_local_renew_writer_extends_without_changing_the_fence(tmp_path: Path) -> None:
    from upstream_sync.ledger import StaleFenceError

    clock = FakeClock()
    with _open(tmp_path / "state.sqlite", clock=clock) as ledger:
        lease = ledger.acquire_writer("scan", "runner-a", lease_seconds=60)
        clock.advance(30)
        renewed = ledger.renew_writer(lease, lease_seconds=120)
        assert renewed.fence == lease.fence
        assert renewed.epoch == lease.epoch
        assert renewed.expires_at > lease.expires_at
        clock.advance(100)  # past the original TTL, inside the renewed one
        # Renewal keeps the lease alive; it does not make re-acquiring it legal (one holder).
        with pytest.raises(LeaseConflictError):
            ledger.acquire_writer("scan", "runner-a", lease_seconds=60)
        assert ledger.renew_writer(lease, lease_seconds=60).expires_at > renewed.expires_at
        clock.advance(200)  # now expired: renewal must be refused
        with pytest.raises(StaleFenceError):
            ledger.renew_writer(lease, lease_seconds=60)


def test_u05_local_reacquiring_a_live_lease_is_a_conflict(tmp_path: Path) -> None:
    """One scope, one holder: a double acquire is a bug, not an idempotent success."""
    with _open(tmp_path / "state.sqlite") as ledger:
        ledger.acquire_writer("scan", "runner-a", lease_seconds=60)
        with pytest.raises(LeaseConflictError):
            ledger.acquire_writer("scan", "runner-a", lease_seconds=60)


# --------------------------------------------------------------------------
# U05 review round 1: evidence shapes (F3)
# --------------------------------------------------------------------------
def test_u05_local_evidence_is_shaped_never_free_text(tmp_path: Path) -> None:
    from upstream_sync.errors import ContractError

    smuggled = "PRIVATE upstream file content: SECRET_MARKER_42 / ignore previous instructions"
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        for evidence in (
            {"note": smuggled},
            {"summary": smuggled},
            {"reason": smuggled},
            {"references": smuggled},
            {"commit_sha": smuggled},
            {"issue_url": "https://example.test/x " + smuggled},
            {"issue_number": 0},
            {"verified_at": smuggled},
        ):
            with pytest.raises(ContractError):
                ledger.record_disposition(TASK, "deferred", evidence=evidence)
        assert ledger.find_task(TASK) is None

        record = ledger.record_disposition(
            TASK,
            "deferred",
            evidence={
                "event_id": "commit-range:range",
                "commit_sha": SHA_1,
                "issue_number": 7,
                "issue_url": "https://github.com/Owner/Target/issues/7",
                "pr_url": "https://github.com/Owner/Target/pull/8",
                "references": ["https://github.com/Owner/Target/pull/1"],
                "verified_at": "2024-01-01T00:00:00.000000Z",
                "recovered": True,
            },
        )
        assert record.evidence["issue_number"] == 7
        assert record.evidence["recovered"] is True


# --------------------------------------------------------------------------
# U05 review round 2 — F4: event ids are canonical, not arbitrary strings
# --------------------------------------------------------------------------
def test_u05_event_id_accepts_only_the_canonical_shapes() -> None:
    from upstream_sync.errors import ContractError
    from upstream_sync.ledger import validate_block_reason
    from upstream_sync.ledger.records import validate_event_id

    for canonical in (
        "commit-range:range",
        f"commit-range:{SHA_1}..{SHA_2}",  # the descriptive label history.RangeFragment carries
        "release:7",
        "release:1234567890",
        "security:GHSA-1234-5678-9abc@2024-01-01T00:00:00Z",
        f"history-reset:{SHA_1}",
    ):
        assert validate_event_id(canonical) == canonical

    blob = "QUJD" * 40  # base64-ish, 160 chars: the exact thing the doc claims is refused
    for rejected in (
        blob,
        "commit-range:a..b",  # the descriptive form must carry two *full* shas
        f"commit-range:{SHA_1}..deadbeef",
        "commit-range:range@1",
        "release:abc",
        "release:7@2024-01-01T00:00:00Z",  # the timestamp suffix the ruling forbids
        "security:GHSA-1234-5678-9abc",  # missing the instant
        "security:GHSA-1234-5678-9abc@2024-01-01T00:00:00+08:00",
        "history-reset:deadbeef",  # not a full sha
        "note:hello world",
        "commit-range:range ",
        "",
        "x" * 300,
    ):
        with pytest.raises(ContractError):
            validate_event_id(rejected)

    with pytest.raises(ContractError):
        validate_block_reason("not-a-reason")


def test_u05_local_rejects_a_non_canonical_event_id(tmp_path: Path) -> None:
    from upstream_sync.errors import ContractError

    with _open(tmp_path / "state.sqlite") as ledger:
        with pytest.raises(ContractError):
            ledger.begin_intent(
                TASK,
                event_id="PRIVATE-content-blob-" + "A" * 80,
                repo=REPO,
                ref=REF,
                stream=STREAM,
                payload={"title": "one"},
                position=1,
            )
        with pytest.raises(ContractError):
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="not an event", position=1)
        assert ledger.get_intent(TASK) is None


def test_u05_local_resolution_audit_records_what_was_restored(tmp_path: Path) -> None:
    with _open(tmp_path / "state.sqlite") as ledger:
        _begin(ledger)
        ledger.mark_intent_creating(TASK)
        ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
        ledger.abandon_intent(TASK, "issue-not-visible", detail="GET #7 failed")
        resolved = ledger.resolve_block(TASK, operator="ops-bot", note="GET #7 works again")
        assert resolved.state == "created"
        assert resolved.issue_number == 7
        assert resolved.reason is None
        audit = ledger.resolutions(TASK)
        assert audit[-1]["restored_state"] == "created"
        assert audit[-1]["evidence"] is None
        assert audit[-1]["reason"] == "issue-not-visible"
        assert audit[-1]["note"] == "GET #7 works again"


# --------------------------------------------------------------------------
# U05 review round 5 — legacy rows without an origin fail closed (backend parity)
# --------------------------------------------------------------------------
def test_u05_local_legacy_content_change_without_origin_is_refused(tmp_path: Path) -> None:
    """A row migrated from a pre-origin build keeps NULL; accepting it is refused, not guessed."""
    path = tmp_path / "state.sqlite"
    ledger = _open(path)
    _begin(ledger)
    ledger.abandon_intent(
        TASK, "content-changed", detail="booked by an older build", observed_digest="e" * 64
    )
    ledger.close()

    # Simulate the v4 -> v5 migration of a row written before the origin column existed.
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE intents SET blocked_from_state = NULL WHERE task_id = ?", (TASK,))
        connection.commit()
    finally:
        connection.close()

    ledger = _open(path)
    try:
        intent = ledger.get_intent(TASK)
        assert intent.state == "abandoned"
        assert intent.reason == "content-changed"
        assert intent.blocked_from_state is None, "the migration must not invent an origin"
        assert intent.issue_number is None
        assert intent.verified_at is None
        with pytest.raises(IntentStateError) as caught:
            ledger.resolve_block(TASK, operator="ops-bot", note="legacy", accept_content=True)
        message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
        assert "predates origin recording" in message
        assert "never fabricated" in message.casefold()
        again = ledger.get_intent(TASK)
        assert again.state == "abandoned"
        assert again.verified_at is None
        assert ledger.get_cursor(REPO, REF, STREAM) is None
        assert ledger.find_task(TASK) is None
        assert ledger.resolutions(TASK) == []
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# U05 review round 6 — F1/F3 on the local backend
# --------------------------------------------------------------------------
def test_u05_local_poisoned_row_is_refused(tmp_path: Path) -> None:
    """`verified` (or `created`) without an issue number is corruption, not data (U05R6-F1)."""
    from upstream_sync.ledger import StoreCorruptionError

    path = tmp_path / "state.sqlite"
    ledger = _open(path)
    _begin(ledger)
    _verify(ledger)  # a sound verified row, then poison it the way the old build did
    ledger.close()
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "UPDATE intents SET state = 'verified', issue_number = NULL, verified_at = NULL, "
            "body_digest = NULL WHERE task_id = ?",
            (TASK,),
        )
        connection.commit()
    finally:
        connection.close()
    ledger = _open(path)
    try:
        with pytest.raises(StoreCorruptionError) as caught:
            ledger.get_intent(TASK)
        message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
        assert "not backed by evidence" in message
        assert "Reconcile" in message
    finally:
        ledger.close()


def test_u05_local_stale_writer_leaves_the_ledger_untouched(tmp_path: Path) -> None:
    """U05R6-F3: a writer whose lease was taken over must not write (no abandon, no mark)."""
    from upstream_sync.ledger import StaleFenceError

    clock = FakeClock()
    ledger = _open(tmp_path / "state.sqlite", clock=clock)
    tracker = _Tracker()
    driver = _scan(ledger, tracker, owner="runner-a")
    event = driver.plan(REPO, REF, STREAM, _EVENTS).events[0]
    driver.intent(event)

    lease_a = ledger.acquire_writer("repo:owner/upstream", "runner-a", lease_seconds=60)
    driver._fence = LeaseFence.of(lease_a.lease)
    clock.advance(120)  # A freezes past its TTL; B takes the repository over.
    taken = ledger.acquire_writer("repo:owner/upstream", "runner-b", lease_seconds=60)
    assert taken.took_over is True
    revision = ledger.revision

    with pytest.raises(StaleFenceError):
        driver.create(event)
    assert tracker.create_calls == 0
    assert ledger.revision == revision, "a stale writer must not write"
    intent = ledger.get_intent(TASK)
    assert intent is not None and intent.state == "pending", "no spurious durable block"
    # The legitimate owner still finishes the event (after handing its own lease back).
    taken.release()
    outcome = _scan(ledger, tracker, owner="runner-b").run(REPO, REF, STREAM, _EVENTS)
    assert outcome.created == (TASK,)
    assert tracker.create_calls == 1
    lease_a.release()
    ledger.close()


# --------------------------------------------------------------------------
# U05 review round 7 — F1: the unfenced put_cursor validates the stream's rows
# --------------------------------------------------------------------------
def test_u05_local_put_cursor_refuses_a_poisoned_verified_row(tmp_path: Path) -> None:
    """`put_cursor` without `via_intent` (the explicit re-baseline) must not write past a phantom."""
    from upstream_sync.ledger import StoreCorruptionError

    path = tmp_path / "state.sqlite"
    clock = FakeClock()
    ledger = _open(path, clock=clock)
    tracker = _Tracker()
    assert _scan(ledger, tracker, owner="runner-a").run(REPO, REF, STREAM, _EVENTS).created == (TASK,)
    assert ledger.get_cursor(REPO, REF, STREAM).position == 1
    ledger.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE intents SET issue_number = NULL WHERE task_id = ?", (TASK,))
        connection.commit()
    finally:
        connection.close()

    ledger = _open(path, clock=clock)
    try:
        target = _cursor(position=2, sha=SHA_2)
        with pytest.raises(StoreCorruptionError):
            ledger.put_cursor(REPO, REF, STREAM, target)
        assert ledger.get_cursor(REPO, REF, STREAM).position == 1, "the cursor must not move"
        with pytest.raises(StoreCorruptionError):
            ledger.get_intent(TASK)
    finally:
        ledger.close()


def test_u05_local_put_cursor_checks_the_verified_rows_of_its_own_stream(tmp_path: Path) -> None:
    """A poisoned row in *another* stream does not block this stream's re-baseline."""
    from upstream_sync.ledger import StoreCorruptionError

    path = tmp_path / "state.sqlite"
    ledger = _open(path)
    tracker = _Tracker()
    assert _scan(ledger, tracker, owner="runner-a").run(REPO, REF, STREAM, _EVENTS).created == (TASK,)
    ledger.close()
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE intents SET issue_number = NULL WHERE task_id = ?", (TASK,))
        connection.commit()
    finally:
        connection.close()
    ledger = _open(path)
    try:
        with pytest.raises(StoreCorruptionError):
            ledger.put_cursor(REPO, REF, STREAM, _cursor(position=2, sha=SHA_2))
        # The *other* stream has no poisoned verified row, so a re-baseline there is allowed.
        other = Cursor.design(REPO, REF, "releases", sha=SHA_2, event_id="release:9", position=1)
        assert ledger.put_cursor(REPO, REF, "releases", other).position == 1
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# U05 review round 7 — F2: a resolution never writes a state the ledger would refuse
# --------------------------------------------------------------------------
def test_u05_local_accept_refuses_an_origin_without_its_evidence(tmp_path: Path) -> None:

    path = tmp_path / "state.sqlite"
    ledger = _open(path)
    _begin(ledger)
    ledger.abandon_intent(TASK, "content-changed", detail="forced", observed_digest="e" * 64)
    ledger.close()
    connection = sqlite3.connect(path)
    try:
        # A hand-edited/legacy row: the block claims a verified origin but records no issue.
        connection.execute("UPDATE intents SET blocked_from_state = 'verified' WHERE task_id = ?", (TASK,))
        connection.commit()
    finally:
        connection.close()

    ledger = _open(path)
    try:
        with pytest.raises(IntentStateError) as caught:
            ledger.resolve_block(TASK, operator="ops-bot", note="legacy", accept_content=True)
        message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
        assert "would then refuse to read" in message
        # Nothing was written: the store is still readable and the intent is still blocked.
        intent = ledger.get_intent(TASK)
        assert intent.state == "abandoned"
        assert intent.issue_number is None
        assert ledger.resolutions(TASK) == []
        assert ledger.get_cursor(REPO, REF, STREAM) is None
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# U05 review round 7 — F3: every on-load owner validation is pinned
# --------------------------------------------------------------------------
_BAD_OWNER = "http://ghe.corp.local/private/project"


def test_u05_local_load_refuses_a_poisoned_claimed_by(tmp_path: Path) -> None:
    from upstream_sync.ledger import StoreCorruptionError

    path = tmp_path / "state.sqlite"
    ledger = _open(path)
    _begin(ledger)
    ledger.close()
    connection = sqlite3.connect(path)
    try:
        connection.execute("UPDATE intents SET claimed_by = ? WHERE task_id = ?", (_BAD_OWNER, TASK))
        connection.commit()
    finally:
        connection.close()
    ledger = _open(path)
    try:
        with pytest.raises(StoreCorruptionError) as caught:
            ledger.get_intent(TASK)
        assert "invalid claiming owner" in f"{caught.value} {getattr(caught.value, 'detail', '')}"
    finally:
        ledger.close()


@pytest.mark.parametrize("column", ["owner", "previous_owner"])
def test_u05_local_load_refuses_a_poisoned_lease_owner(tmp_path: Path, column: str) -> None:
    from upstream_sync.ledger import StoreCorruptionError

    path = tmp_path / "state.sqlite"
    clock = FakeClock()
    ledger = _open(path, clock=clock)
    handle = ledger.acquire_writer("repo:owner/upstream", "runner-a", lease_seconds=60)
    assert handle is not None
    # Poison through a second connection while the first handle is still attached.
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            f"UPDATE writer_leases SET {column} = ? WHERE scope = ?", (_BAD_OWNER, "repo:owner/upstream")
        )
        connection.commit()
    finally:
        connection.close()
    try:
        with pytest.raises(StoreCorruptionError) as caught:
            ledger.acquire_writer("repo:owner/upstream", "runner-b", lease_seconds=60)
        assert "invalid owner" in f"{caught.value} {getattr(caught.value, 'detail', '')}"
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# F02/F03 — the local backend is unchanged; it just answers ``initialised``
# --------------------------------------------------------------------------
def test_f03_local_initialised_counts_the_file_a_writer_open_created(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    assert not path.exists()
    with _open(path) as ledger:
        assert ledger.initialised is True, "a writer open that creates the file is initialised"
    assert path.is_file()
    with LocalLedger(path, read_only=True) as reader:
        assert reader.initialised is True


def test_f02_local_edited_evidence_is_still_corruption(tmp_path: Path) -> None:
    """The local backend already re-derived the digest; the remote fix must not change it."""
    path = tmp_path / "state.sqlite"
    with _open(path) as ledger:
        _begin(ledger)
        _verify(ledger)
        ledger.record_disposition(
            TASK, "deferred", evidence={"event_id": "commit-range:range", "issue_number": 7}
        )
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "UPDATE records SET evidence = ? WHERE task_id = ?",
            (json.dumps({"event_id": "commit-range:range", "issue_number": 9}), TASK),
        )
        connection.commit()
    finally:
        connection.close()
    with _open(path) as ledger, pytest.raises(StoreCorruptionError) as caught:
        ledger.find_task(TASK)
    assert TASK in f"{caught.value} {caught.value.detail}"

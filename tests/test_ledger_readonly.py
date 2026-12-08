"""Tests for the additive read-only open mode of :class:`LocalLedger`.

``scan --dry-run`` must report the plan ``--apply`` would execute, so a dry run has to
read the recorded cursors, intents and blocked state.  Opening the store for that used
to be impossible without writing (the constructor created the directory, the database,
the sidecar lock and a WAL), which is why this mode exists.

The contract pinned here:

* a read-only handle opens an **existing** file with the SQLite URI ``file:…?mode=ro``;
  for a **cleanly closed** store it creates no directory, database, lock or WAL sidecar,
  and it does not take the writer lock (so it can read while a writer is open).  A store
  left by a *crashed* writer may have its existing sidecars touched by SQLite's read-only
  WAL access — the database file and the WAL contents are never modified;
* ``immutable=1`` is only trusted while the store is clean and unchanged; a writer that
  starts later (or lands between the post-open re-check and the mark) forces a plain
  ``mode=ro`` connection, and a refresh on a store that is clean again reopens immutable
  so it creates nothing;
* cursors, intents, blocked intents and records are readable;
* every mutating method refuses with ``StateError`` (exit code 6) through the single
  write guard, and the store is left byte-identical; and
* an absent file, a non-ledger file and an unsupported schema all fail closed.

The write-mode behaviour is unchanged: the existing ``tests/test_ledger_local.py``
suite still passes on the same code.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from upstream_sync.errors import EXIT_STATE, StateError
from upstream_sync.ledger import (
    Cursor,
    ExecutorModeError,
    LedgerError,
    LocalLedger,
    StoreCorruptionError,
    WriterLease,
    WriterLeaseHandle,
)

REPO = "Example/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
TASK = "task-" + "0" * 64
SHA_A = "a" * 40
SHA_B = "b" * 40


def _file_state(root: Path) -> dict[str, tuple[int, int]]:
    """Names + sizes + mtimes of every file under ``root`` (byte-identity proxy)."""
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _seed(path: Path) -> None:
    """Create a real ledger with one cursor and one BLOCKED intent."""
    with LocalLedger(path) as writer:
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=0),
        )
        writer.begin_intent(
            TASK,
            event_id="commit-range:range",
            repo=REPO,
            ref=REF,
            stream=STREAM,
            payload={"title": "synthetic blocked event"},
        )
        writer.abandon_intent(TASK, "verify-failed", detail="synthetic")


def _lease(scope: str = "scan") -> WriterLease:
    return WriterLease(
        scope=scope,
        owner="ro-test",
        fence="f" * 32,
        epoch=1,
        acquired_at="2024-01-01T00:00:00Z",
        expires_at="2024-01-01T00:15:00Z",
    )


# --------------------------------------------------------------------------
# what a read-only open can read
# --------------------------------------------------------------------------
def test_readonly_open_reads_cursors_intents_and_blocked_intents(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    before = _file_state(tmp_path)
    reader = LocalLedger(path, read_only=True)
    try:
        assert reader.read_only is True
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None
        assert (cursor.sha, cursor.position) == (SHA_A, 0)
        blocked = reader.blocked_intents(REPO, ref=REF, stream=STREAM)
        assert [intent.task_id for intent in blocked] == [TASK]
        assert blocked[0].reason == "verify-failed"
        assert reader.pending_intents(REPO, ref=REF, stream=STREAM) == []
        assert reader.get_intent(TASK) is not None
        assert reader.find_task(TASK) is None
        assert reader.integrity_check() == "ok"
    finally:
        reader.close()
    assert _file_state(tmp_path) == before, "a read-only open must not create or touch a file"


def test_readonly_open_on_an_absent_file_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "missing" / "ledger.sqlite"
    with pytest.raises(LedgerError, match="never creates"):
        LocalLedger(path, read_only=True)
    assert not path.exists()
    assert not path.parent.exists()


def test_readonly_open_does_not_take_the_writer_lock(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    writer = LocalLedger(path)
    try:
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=0),
        )
        # The writer holds the exclusive OS lock; a read-only handle must not need it.
        reader = LocalLedger(path, read_only=True)
        try:
            assert reader.read_only is True
            assert reader._lock.held is False  # noqa: SLF001 - the decision under test
            assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_A
        finally:
            reader.close()
        # ... and the writer is still the writer.
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=1),
        )
        assert writer.get_cursor(REPO, REF, STREAM).sha == SHA_B
    finally:
        writer.close()


def test_readonly_reader_sees_commits_made_by_a_live_writer_through_the_wal(
    tmp_path: Path,
) -> None:
    """Prove WAL visibility instead of relying on ``immutable=1`` for a live WAL.

    SQLite only lets a read-only connection create the WAL sidecars when it can, so the
    immutable fast path is restricted to a store with no ``-wal``/``-shm``; once the
    writer is live those files exist and the reader must see its committed frames.
    """
    path = tmp_path / "ledger.sqlite"
    writer = LocalLedger(path)
    reader = None
    try:
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=0),
        )
        assert (tmp_path / "ledger.sqlite-wal").exists()
        reader = LocalLedger(path, read_only=True)
        assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_A
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=1),
        )
        assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_B
    finally:
        if reader is not None:
            reader.close()
        writer.close()


# --------------------------------------------------------------------------
# every mutation is refused through the single write guard
# --------------------------------------------------------------------------
def _mutations(reader: LocalLedger) -> list[tuple[str, object]]:
    return [
        (
            "put_cursor",
            lambda: reader.put_cursor(
                REPO,
                REF,
                STREAM,
                Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=1),
            ),
        ),
        (
            "begin_intent",
            lambda: reader.begin_intent(
                "task-" + "1" * 64,
                event_id="commit-range:range",
                repo=REPO,
                ref=REF,
                stream=STREAM,
                payload={"title": "synthetic"},
            ),
        ),
        ("mark_intent_creating", lambda: reader.mark_intent_creating(TASK)),
        ("mark_intent_created", lambda: reader.mark_intent_created(TASK, 7)),
        (
            "mark_intent_verified",
            lambda: reader.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64),
        ),
        ("abandon_intent", lambda: reader.abandon_intent(TASK, "verify-failed")),
        ("resolve_block", lambda: reader.resolve_block(TASK, operator="op", note="note")),
        ("record_disposition", lambda: reader.record_disposition(TASK, "ported")),
        ("acquire_writer", lambda: reader.acquire_writer("scan", "ro-test", lease_seconds=60)),
        (
            "release_writer",
            lambda: reader.release_writer(WriterLeaseHandle(reader, _lease())),
        ),
        (
            "renew_writer",
            lambda: reader.renew_writer(WriterLeaseHandle(reader, _lease())),
        ),
    ]


@pytest.mark.parametrize(
    "method",
    [
        "put_cursor",
        "begin_intent",
        "mark_intent_creating",
        "mark_intent_created",
        "mark_intent_verified",
        "abandon_intent",
        "resolve_block",
        "record_disposition",
        "acquire_writer",
        "release_writer",
        "renew_writer",
    ],
)
def test_readonly_refuses_every_mutation(tmp_path: Path, method: str) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    before = _file_state(tmp_path)
    reader = LocalLedger(path, read_only=True)
    try:
        revision_before = reader.revision
        actions = dict(_mutations(reader))
        with pytest.raises(StateError) as excinfo:
            actions[method]()
        assert excinfo.value.exit_code == EXIT_STATE
        assert "read-only" in str(excinfo.value)
        assert reader.revision == revision_before
    finally:
        reader.close()
    assert _file_state(tmp_path) == before


# --------------------------------------------------------------------------
# fail-closed opening
# --------------------------------------------------------------------------
def test_readonly_refuses_a_file_that_is_not_a_ledger(tmp_path: Path) -> None:
    path = tmp_path / "not-a-ledger.sqlite"
    connection = sqlite3.connect(str(path))
    connection.execute("CREATE TABLE unrelated (x INTEGER)")
    connection.commit()
    connection.close()
    before = _file_state(tmp_path)
    with pytest.raises(StoreCorruptionError, match="not an upstream-sync ledger"):
        LocalLedger(path, read_only=True)
    assert _file_state(tmp_path) == before


def test_readonly_refuses_a_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    connection = sqlite3.connect(str(path))
    connection.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (999, 'future')")
    connection.commit()
    connection.close()
    with pytest.raises(LedgerError, match="not the supported version"):
        LocalLedger(path, read_only=True)


def test_write_mode_remains_the_default(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    writer = LocalLedger(path)
    try:
        assert writer.read_only is False
        assert path.is_file()
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=0),
        )
    finally:
        writer.close()
    with LocalLedger(path, read_only=True) as reader:
        assert reader.read_only is True
        assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_A


# --------------------------------------------------------------------------
# LEDGER-RO-F1: immutable handles refresh after a writer starts
# --------------------------------------------------------------------------
SHA_C = "c" * 40


def test_readonly_sees_a_writer_that_starts_after_a_clean_open(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)  # position 0, no WAL: the handle opens immutable
    reader = LocalLedger(path, read_only=True)
    writer = None
    try:
        assert reader.get_cursor(REPO, REF, STREAM).position == 0
        writer = LocalLedger(path)
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=1),
        )
        # The writer's WAL appeared after the immutable open: the read must not stay stale.
        assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_B
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_C, position=2),
        )
        assert reader.get_cursor(REPO, REF, STREAM).sha == SHA_C
        # Refreshing changed the connection, not the mode: writes stay refused.
        with pytest.raises(StateError):
            reader.put_cursor(
                REPO,
                REF,
                STREAM,
                Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=3),
            )
        assert reader.read_only is True
    finally:
        if writer is not None:
            writer.close()
        reader.close()


def test_readonly_repeated_refreshes_keep_working(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    reader = LocalLedger(path, read_only=True)
    writer = LocalLedger(path)
    try:
        shas = ["1" * 40, "2" * 40, "3" * 40, "4" * 40]
        for position, sha in enumerate(shas, start=1):
            writer.put_cursor(
                REPO,
                REF,
                STREAM,
                Cursor.design(REPO, REF, STREAM, sha=sha, position=position),
            )
            assert reader.get_cursor(REPO, REF, STREAM).sha == sha, position
    finally:
        writer.close()
        reader.close()
    # The writer's close checkpoints and removes the WAL; the handle is still usable.
    reader = LocalLedger(path, read_only=True)
    try:
        assert reader.get_cursor(REPO, REF, STREAM).sha == "4" * 40
    finally:
        reader.close()


_CHILD_READONLY = """
import sys
sys.path.insert(0, sys.argv[1])
from upstream_sync.ledger import LocalLedger

ledger = LocalLedger(sys.argv[2], read_only=True)
print("ready", flush=True)
for line in sys.stdin:
    command = line.strip()
    if command == "read":
        cursor = ledger.get_cursor("Example/Upstream", "refs/heads/main", "commits")
        print("position", None if cursor is None else cursor.position, flush=True)
    elif command == "quit":
        break
ledger.close()
"""


def test_readonly_cross_process_sees_commits_after_a_clean_open(tmp_path: Path) -> None:
    """A read-only handle in another process refreshes when this process writes."""
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    root = Path(__file__).resolve().parents[1]
    process = subprocess.Popen(
        [sys.executable, "-c", _CHILD_READONLY, str(root / "src"), str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    writer = None
    try:
        assert process.stdout is not None and process.stdin is not None
        assert process.stdout.readline().strip() == "ready"
        writer = LocalLedger(path)
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=3),
        )
        process.stdin.write("read\n")
        process.stdin.flush()
        assert process.stdout.readline().strip() == "position 3"
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_C, position=4),
        )
        process.stdin.write("read\n")
        process.stdin.flush()
        assert process.stdout.readline().strip() == "position 4"
        process.stdin.write("quit\n")
        process.stdin.flush()
        assert process.wait(timeout=30) == 0, process.stderr.read() if process.stderr else ""
    finally:
        if writer is not None:
            writer.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)


# --------------------------------------------------------------------------
# LEDGER-RO-F3: an unopenable existing file is a ledger error
# --------------------------------------------------------------------------
def test_readonly_connect_failure_is_a_ledger_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)

    def sharing_violation(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked by another process")

    monkeypatch.setattr(sqlite3, "connect", sharing_violation)
    with pytest.raises(LedgerError) as excinfo:
        LocalLedger(path, read_only=True)
    assert excinfo.value.exit_code == EXIT_STATE
    assert "read-only" in str(excinfo.value)


# --------------------------------------------------------------------------
# LEDGER-RO-F4: the post-open sidecar race
# --------------------------------------------------------------------------
def test_readonly_post_open_sidecar_race_reopens_and_reads_the_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)
    state: dict[str, object] = {"calls": 0, "writer": None}

    def racing_sidecar_check(self: LocalLedger) -> bool:
        state["calls"] = int(state["calls"]) + 1
        if state["calls"] == 1:
            return False  # clean store: the immutable connection is opened
        writer = state["writer"]
        if writer is None:
            # A writer starts between the immutable open and the post-open re-check.
            writer = LocalLedger(path)
            writer.put_cursor(
                REPO,
                REF,
                STREAM,
                Cursor.design(REPO, REF, STREAM, sha=SHA_B, position=1),
            )
            state["writer"] = writer
        return True

    monkeypatch.setattr(LocalLedger, "_sidecars_exist", racing_sidecar_check)
    reader = LocalLedger(path, read_only=True)
    writer = state["writer"]
    try:
        assert int(state["calls"]) >= 2
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None and cursor.sha == SHA_B, "the racing writer's WAL must be read"
        assert reader.read_only is True
    finally:
        reader.close()
        if writer is not None:
            writer.close()  # type: ignore[union-attr]


# --------------------------------------------------------------------------
# LEDGER-RO-F2: a crashed writer's database and WAL bytes are never modified
# --------------------------------------------------------------------------
_CHILD_CRASH = """
import os
import sys
sys.path.insert(0, sys.argv[1])
from upstream_sync.ledger import Cursor, LocalLedger

ledger = LocalLedger(sys.argv[2])
ledger.put_cursor(
    "Example/Upstream",
    "refs/heads/main",
    "commits",
    Cursor.design("Example/Upstream", "refs/heads/main", "commits", sha="d" * 40, position=0),
)
os._exit(0)  # crash: no close, no checkpoint
"""


def test_readonly_crashed_writer_database_and_wal_bytes_are_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    root = Path(__file__).resolve().parents[1]
    crashed = subprocess.run(
        [sys.executable, "-c", _CHILD_CRASH, str(root / "src"), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert crashed.returncode == 0, crashed.stderr
    wal_path = Path(str(path.resolve()) + "-wal")
    assert path.is_file() and wal_path.is_file(), "the crash must leave an uncheckpointed WAL"
    database_before = path.read_bytes()
    wal_before = wal_path.read_bytes()

    reader = LocalLedger(path, read_only=True)
    try:
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None and cursor.sha == "d" * 40, "the WAL contents must stay visible"
    finally:
        reader.close()
    assert path.read_bytes() == database_before
    assert wal_path.read_bytes() == wal_before


# --------------------------------------------------------------------------
# read-only reports the stored executor mode (never claims one)
# --------------------------------------------------------------------------
def test_readonly_reports_the_stored_executor_mode(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    with LocalLedger(path, executor_mode="cloud") as writer:
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_A, position=0),
        )
    with pytest.raises(ExecutorModeError):
        LocalLedger(path)  # a write-open refuses the other executor mode
    with LocalLedger(path, read_only=True) as reader:
        assert reader.executor_mode == "cloud"
        assert reader.read_only is True


# --------------------------------------------------------------------------
# LEDGER-RO2-F1: a mark is trusted only when the store was clean when taken
# --------------------------------------------------------------------------
SHA_D = "d" * 40


def test_readonly_never_trusts_a_mark_that_is_already_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer landing between the post-open re-check and the mark must not be ignored."""
    path = tmp_path / "ledger.sqlite"
    _seed(path)  # clean
    state: dict[str, object] = {"raced": False, "writer": None}
    original_mark = LocalLedger._store_mark

    def racing_mark(self: LocalLedger) -> tuple[int, int, bool, bool]:
        if not state["raced"]:
            state["raced"] = True
            writer = LocalLedger(path)
            writer.put_cursor(
                REPO,
                REF,
                STREAM,
                Cursor.design(REPO, REF, STREAM, sha=SHA_D, position=5),
            )
            state["writer"] = writer
        return original_mark(self)

    # ``racing_mark`` runs during construction, before the handle exists.
    monkeypatch.setattr(LocalLedger, "_store_mark", racing_mark)
    reader = LocalLedger(path, read_only=True)
    writer = state["writer"]
    try:
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None and cursor.position == 5, "the racing writer's WAL must be read"
        assert reader.read_only is True
    finally:
        reader.close()
        if writer is not None:
            writer.close()  # type: ignore[union-attr]


# --------------------------------------------------------------------------
# LEDGER-RO2-F2: a refresh on a clean store creates no sidecar
# --------------------------------------------------------------------------
def test_readonly_refresh_on_a_clean_store_creates_no_sidecar(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)  # clean: the handle opens immutable
    reader = LocalLedger(path, read_only=True)
    writer = LocalLedger(path)
    try:
        writer.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_C, position=6),
        )
    finally:
        writer.close()  # checkpoint + WAL removal: the store is clean again
    wal_path = Path(str(path.resolve()) + "-wal")
    shm_path = Path(str(path.resolve()) + "-shm")
    try:
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None and cursor.position == 6
        # The refresh chose immutable again for the clean store: nothing was created.
        assert not wal_path.exists() and not shm_path.exists()
    finally:
        reader.close()
    assert not wal_path.exists() and not shm_path.exists()
    assert {item.name for item in tmp_path.iterdir()} <= {"ledger.sqlite", "ledger.sqlite.lock"}


# --------------------------------------------------------------------------
# LEDGER-RO2-F3: a read that overlaps a commit is retaken after fetch
# --------------------------------------------------------------------------
def test_readonly_retakes_a_read_when_a_writer_commits_before_fetchall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "ledger.sqlite"
    _seed(path)  # position 0, clean: the handle opens immutable
    reader = LocalLedger(path, read_only=True)
    original_fetch = LocalLedger._fetch_all
    state: dict[str, bool] = {"committed": False}

    def racing_fetch(self: LocalLedger, cursor: sqlite3.Cursor) -> list[sqlite3.Row]:
        if self is reader and not state["committed"]:
            # A writer commits after the statement started but before its rows are materialised.
            state["committed"] = True
            writer = LocalLedger(path)
            try:
                writer.put_cursor(
                    REPO,
                    REF,
                    STREAM,
                    Cursor.design(REPO, REF, STREAM, sha=SHA_C, position=7),
                )
            finally:
                writer.close()
        return original_fetch(self, cursor)

    monkeypatch.setattr(LocalLedger, "_fetch_all", racing_fetch)
    try:
        cursor = reader.get_cursor(REPO, REF, STREAM)
        assert cursor is not None and cursor.position == 7, "the overlapping read must be retaken"
    finally:
        reader.close()


# --------------------------------------------------------------------------
# LEDGER-RO2-F4: a failed refresh leaves the handle usable for the next read
# --------------------------------------------------------------------------
def test_readonly_failed_refresh_leaves_the_handle_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from upstream_sync.ledger import local as local_module

    path = tmp_path / "ledger.sqlite"
    _seed(path)  # clean: the handle opens immutable
    reader = LocalLedger(path, read_only=True)
    writer = LocalLedger(path)
    writer.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_C, position=8),
    )
    real_connect = local_module.sqlite3.connect
    attempts: list[int] = []

    def flaky_connect(*args: object, **kwargs: object) -> object:
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("simulated transient open failure")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(local_module.sqlite3, "connect", flaky_connect)
    try:
        with pytest.raises(LedgerError):
            reader.get_cursor(REPO, REF, STREAM)  # the refresh fails...
        assert attempts == [1]
        cursor = reader.get_cursor(REPO, REF, STREAM)  # ...the handle is still usable
        assert cursor is not None and cursor.position == 8
        assert reader.read_only is True
    finally:
        reader.close()
        writer.close()

"""Tests for the additive read-only open mode of :class:`LocalLedger`.

``scan --dry-run`` must report the plan ``--apply`` would execute, so a dry run has to
read the recorded cursors, intents and blocked state.  Opening the store for that used
to be impossible without writing (the constructor created the directory, the database,
the sidecar lock and a WAL), which is why this mode exists.

The contract pinned here:

* a read-only handle opens an **existing** file with the SQLite URI ``file:…?mode=ro``;
  it creates no directory, database, lock or WAL sidecar, and it does not take the
  writer lock (so it can read while a writer is open);
* ``immutable=1`` is only used when no WAL sidecar exists (a live WAL must stay visible;
  the cleanly-closed-store case is what keeps the tree byte-identical);
* cursors, intents, blocked intents and records are readable;
* every mutating method refuses with ``StateError`` (exit code 6) through the single
  write guard, and the store is left byte-identical; and
* an absent file, a non-ledger file and an unsupported schema all fail closed.

The write-mode behaviour is unchanged: the existing ``tests/test_ledger_local.py``
suite still passes on the same code.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from upstream_sync.errors import EXIT_STATE, StateError
from upstream_sync.ledger import (
    Cursor,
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

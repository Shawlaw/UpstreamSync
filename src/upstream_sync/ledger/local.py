"""SQLite ledger: WAL + explicit transactions + an OS file lock (task U05).

``LocalLedger`` stores cursors, intents, dispositions and writer leases in one SQLite file
next to a sidecar lock file.  It is the local executor's durable state, so the properties it
must have are "never half-written", "never two writers", "never rewritten" rather than raw
speed.

Decisions recorded here
-----------------------
One writer per store, enforced twice
    The constructor takes an exclusive, *non-blocking* OS lock (``msvcrt.locking`` on Windows,
    ``fcntl.flock`` elsewhere) on ``<db>.lock``.  A second process (or a second instance in the
    same process) fails immediately with :class:`~upstream_sync.ledger.records.LeaseConflictError`
    instead of waiting: a waiting writer would look like a hang and hide the misconfiguration.
    SQLite's own locking plus ``BEGIN IMMEDIATE`` is the second line of defence, not the first.
    The lock is an OS handle, so the kernel releases it when the process dies.  That is a
    *stronger* liveness proof than a lease TTL, and it is used as one: opening the store
    reclaims every lease row written by an earlier session (see
    :meth:`LocalLedger._claim_session`), so a process killed mid-scan neither blocks its own
    retry for 15 minutes nor needs a timestamp comparison.  The lock file is deliberately
    **not** deleted on close: unlinking a lock file lets a new opener lock a fresh inode while
    an old holder still owns the original, which is the classic split-brain bug.  It is a
    zero-length file.

Every mutation is one transaction
    A public mutating method opens exactly one ``BEGIN IMMEDIATE`` transaction, performs its
    checks *inside* it (so the decision is made against the state it commits), bumps
    ``revision`` and commits.  Any exception — including one injected by ``fault_hook`` —
    rolls the transaction back, which is what makes "crash mid-write leaves the old state"
    true rather than hoped for.  The tests inject a fault at every write stage.

``revision`` counts content, not coordination
    Cursors, intents and records bump ``revision``; writer lease acquire/release do not.  A
    lease is ephemeral coordination, and in ``RemoteLedger`` a revision bump is a git commit on
    the ``upstream-state`` ref.  Leases are still *writes* there, which is why
    :meth:`~upstream_sync.ledger.base.ScanDriver.run` plans first and does not take a lease at
    all when there is nothing to do (an idle scan is write-free in both backends).
    ``lease_epoch`` still advances monotonically so a takeover is observable.

Idempotent replays do not churn
    Re-writing an identical cursor, re-opening the same intent with the same payload digest,
    or re-recording the same disposition is a no-op: no row change, no ``revision`` bump, and
    the original timestamps are preserved.  Two tests pin this down, because it is the
    difference between "the scan ran again" and "the scan found something new".

Payloads stay local, digests travel
    The payload column stores the opaque task payload as canonical JSON.  A local store is
    private to the user's machine, so this is allowed here and only here; the digest column is
    what identity comparisons use, so a payload rewritten with different content is refused
    (:class:`~upstream_sync.ledger.records.IntentConflictError`) instead of replaced.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

from ..errors import ContractError, StateError
from .base import Ledger, WriterLeaseHandle
from .records import (
    BLOCKING_CURSOR_INTENT_STATES,
    Claim,
    Cursor,
    ExecutorModeError,
    Intent,
    IntentStateError,
    LeaseConflictError,
    LeaseFence,
    LedgerError,
    Record,
    StaleFenceError,
    StoreCorruptionError,
    WriterLease,
    canonical_json,
    cursor_digest,
    decide_abandon,
    decide_begin_intent,
    decide_block_resolution,
    decide_claim_intent,
    decide_cursor_advance,
    decide_lease,
    decide_lease_renewal,
    decide_mark_created,
    decide_mark_verified,
    decide_record,
    digest_value,
    intent_evidence_problem,
    new_lease_token,
    record_digest,
    utc_now,
    validate_block_reason,
    validate_count,
    validate_digest,
    validate_disposition,
    validate_event_id,
    validate_evidence,
    validate_lease_fence,
    validate_lease_seconds,
    validate_mode,
    validate_operator_note,
    validate_owner,
    validate_payload,
    validate_reason_detail,
    validate_ref,
    validate_repo,
    validate_scope,
    validate_sha,
    validate_stream,
    validate_task_id,
    validate_timestamp,
)
from .records import (
    payload_digest as payload_digest_of,
)

#: Current schema version.  A store written by a newer version is refused, never downgraded.
SCHEMA_VERSION = 5
#: Bytes locked in the sidecar file (any non-empty range works for both platforms).
LOCK_BYTES = 1
#: SQLite's own timeout, for the pathological case of an external connection in the file.
BUSY_TIMEOUT_MS = 5000

#: Forward migrations: ``(version, statements)``.  Statements are executed one by one inside a
#: transaction (``executescript`` is avoided because it commits implicitly).
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS store_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cursors (
                repo TEXT NOT NULL,
                ref TEXT NOT NULL,
                stream TEXT NOT NULL,
                sha TEXT NOT NULL,
                event_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                digest TEXT NOT NULL,
                PRIMARY KEY (repo, ref, stream)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS intents (
                task_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL,
                repo TEXT NOT NULL,
                ref TEXT NOT NULL,
                stream TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                payload TEXT,
                position INTEGER,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT,
                issue_number INTEGER,
                issue_url TEXT,
                verified_at TEXT,
                body_digest TEXT,
                reason TEXT,
                CHECK (state IN ('pending', 'creating', 'created', 'verified', 'abandoned')),
                CHECK (attempts >= 0)
            )
            """,
            "CREATE INDEX IF NOT EXISTS intents_stream_state ON intents (repo, ref, stream, state)",
            "CREATE INDEX IF NOT EXISTS intents_state ON intents (state)",
            """
            CREATE TABLE IF NOT EXISTS records (
                task_id TEXT PRIMARY KEY REFERENCES intents (task_id),
                repo TEXT NOT NULL,
                ref TEXT NOT NULL,
                stream TEXT NOT NULL,
                event_id TEXT NOT NULL,
                disposition TEXT NOT NULL,
                evidence TEXT NOT NULL,
                evidence_digest TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                digest TEXT NOT NULL,
                CHECK (disposition IN ('ported', 'equivalent', 'not-applicable', 'deferred', 'blocked'))
            )
            """,
            "CREATE INDEX IF NOT EXISTS records_repo ON records (repo, ref, stream, disposition)",
            """
            CREATE TABLE IF NOT EXISTS writer_leases (
                scope TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                fence TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                acquired_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                took_over INTEGER NOT NULL DEFAULT 0,
                previous_owner TEXT,
                previous_expires_at TEXT
            )
            """,
        ),
    ),
    (
        2,
        (
            # Which store session wrote a lease.  A local store is single-writer by OS lock, so
            # any lease from another session belongs to a process that no longer exists and is
            # reclaimed on open (see ``_reclaim_foreign_leases``).
            "ALTER TABLE writer_leases ADD COLUMN session TEXT NOT NULL DEFAULT ''",
            # Who claimed the create step, and the human-readable BLOCKED detail.  The detail is
            # local-only: the remote document carries the reason code and nothing free-form.
            "ALTER TABLE intents ADD COLUMN claimed_by TEXT",
            "ALTER TABLE intents ADD COLUMN reason_detail TEXT",
            """
            CREATE TABLE IF NOT EXISTS resolutions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES intents (task_id),
                operator TEXT NOT NULL,
                note TEXT NOT NULL,
                evidence INTEGER,
                reason TEXT,
                resolved_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS resolutions_task ON resolutions (task_id, id)",
        ),
    ),
    (
        3,
        (
            # Which state a resolution restored (``created``/``creating``/``pending``), so the
            # audit says what the operator's decision actually did.
            "ALTER TABLE resolutions ADD COLUMN restored_state TEXT",
        ),
    ),
    (
        4,
        (
            # The digest of the observed payload that raised a ``content-changed`` block.  It is
            # what an ``accept_content`` resolution acknowledges: ``plan`` accepts either digest,
            # while the recorded ``payload_digest`` is never overwritten.
            "ALTER TABLE intents ADD COLUMN observed_digest TEXT",
        ),
    ),
    (
        5,
        (
            # Which state the intent was in when it went BLOCKED.  ``accept_content`` restores
            # *that* state: fabricating ``verified`` would report an event as handled with no
            # issue in existence.
            "ALTER TABLE intents ADD COLUMN blocked_from_state TEXT",
            # The two digests a content-change resolution decided between, kept in the audit.
            "ALTER TABLE resolutions ADD COLUMN payload_digest TEXT",
            "ALTER TABLE resolutions ADD COLUMN observed_digest TEXT",
        ),
    ),
)

_CURSOR_COLUMNS = "repo, ref, stream, sha, event_id, position, updated_at, digest"
_INTENT_COLUMNS = (
    "task_id, event_id, repo, ref, stream, payload_digest, payload, position, state, attempts, "
    "created_at, updated_at, expires_at, issue_number, issue_url, verified_at, body_digest, "
    "reason, reason_detail, claimed_by, observed_digest, blocked_from_state"
)
_RECORD_COLUMNS = (
    "task_id, repo, ref, stream, event_id, disposition, evidence, evidence_digest, "
    "recorded_at, updated_at, digest"
)
_LEASE_COLUMNS = (
    "scope, owner, fence, epoch, acquired_at, expires_at, took_over, previous_owner, "
    "previous_expires_at, session"
)


# --------------------------------------------------------------------------
# OS level lock
# --------------------------------------------------------------------------
def _lock_handle(handle: IO[bytes], *, blocking: bool) -> None:
    """Take an exclusive OS lock on the first :data:`LOCK_BYTES` bytes of ``handle``.

    Raises :class:`OSError` when the lock is held elsewhere (``blocking=False``).  The POSIX
    branch raises ``BlockingIOError`` (an ``OSError``), the Windows branch raises a plain
    ``OSError``; both are treated as "someone else owns the store".
    """
    if os.name == "nt":  # pragma: no cover - exercised on Windows, faked on POSIX
        import msvcrt

        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        msvcrt.locking(handle.fileno(), mode, LOCK_BYTES)
        return
    import fcntl  # pragma: no cover - not importable on Windows

    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    fcntl.flock(handle.fileno(), flags)


def _unlock_handle(handle: IO[bytes]) -> None:
    """Release the OS lock held on ``handle`` (best effort: never raises for a lost lock)."""
    if os.name == "nt":  # pragma: no cover - exercised on Windows, faked on POSIX
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, LOCK_BYTES)
        return
    import fcntl  # pragma: no cover - not importable on Windows

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class OSFileLock:
    """Exclusive, non-blocking, crash-released lock on a sidecar file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._handle: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> bool:
        """Try to take the lock.  Returns ``False`` when another holder owns it."""
        if self._handle is not None:
            return True
        handle = self.path.open("a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                # msvcrt locks a byte *range*; make sure the range exists.
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            _lock_handle(handle, blocking=False)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        """Release the lock and close the handle (idempotent, never leaks a handle)."""
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            with contextlib.suppress(OSError):
                _unlock_handle(handle)
        finally:
            handle.close()

    def __enter__(self) -> OSFileLock:
        if not self.acquire():
            raise LeaseConflictError(f"could not acquire {self.path.name}")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


# --------------------------------------------------------------------------
# the ledger
# --------------------------------------------------------------------------
class LocalLedger(Ledger):
    """SQLite-backed ledger for the local executor (WAL, one transaction per write).

    Parameters
    ----------
    path:
        Database file.  A sidecar ``<name>.lock`` file is created next to it and an exclusive
        OS lock is taken on it for as long as this instance is open.
    executor_mode:
        ``local`` (default).  The mode is recorded in the store and a reopen with the other
        mode is refused (:class:`~upstream_sync.ledger.records.ExecutorModeError`).
    clock:
        Injectable ``() -> float`` epoch clock, so lease expiry and timestamps are testable.
    fault_hook:
        Test seam: called with a label (``after_intent_row``, ``after_cursor_row``,
        ``after_lease_row``, ``after_record_row``, ``before_commit``) inside every write
        transaction.  Raising from it aborts the transaction, which is how the crash-safety
        tests prove that a half-written state is impossible.
    read_only:
        Open an **existing** store for reading only (``scan --dry-run`` needs the recorded
        cursors).  The file is opened with the SQLite URI ``file:…?mode=ro`` (plus
        ``immutable=1`` only when no WAL sidecar exists, so a live or uncheckpointed WAL is
        never ignored); the store's directory, database and sidecar lock are never created,
        the writer is not disturbed, no migration or session claim runs, and the recorded
        ``executor_mode`` is read (never claimed).  An immutable connection is trusted only
        while the store stays exactly what it was at the open; every read re-checks that mark
        and reopens through the same chooser (plain ``mode=ro`` while a writer's sidecars
        exist, immutable again when the store is clean) as soon as a writer touched the store,
        retrying a read that overlapped the change.  Guarantee: **nothing is created for a
        cleanly closed store; a crashed store's sidecars may be touched by SQLite's read-only
        WAL access — the database file and the WAL contents are never modified.**

        Known residual of these lock-free reads: the mark is the main file's size and
        ``mtime_ns`` plus sidecar existence, so a writer that commits within the same
        filesystem timestamp tick without changing the file size can go unnoticed for the
        lifetime of one handle.  A dry run simply re-reads on the next scan; this never
        affects a writer's own view, and closing the gap would require a lock a read-only
        handle must not take.

        An absent file is an error here — callers that want "no state" semantics check
        ``Path.exists`` first.  Every mutating method refuses with
        :class:`~upstream_sync.errors.StateError` (exit code 6) through the single guard in
        :meth:`_transaction`, so a read-only open can never advance state.

    Crash recovery and leases
    -------------------------
    The exclusive OS lock is proof that no other process is writing this store, so on open this
    instance *reclaims every lease left behind by an earlier session* (``writer_leases`` rows
    whose ``session`` is not the fresh one).  Without that, a process killed mid-scan would wedge
    its own retry for the whole lease TTL — the OS lock proves the writer is gone, so waiting for
    ``expires_at`` would be pure ceremony.  Each open therefore starts with zero leases and a new
    :attr:`session` id.  A ``read_only`` open does none of that: it never writes and holds no
    lease.
    """

    name = "local-sqlite"

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        executor_mode: str = "local",
        clock: Callable[[], float] = time.time,
        fault_hook: Callable[[str], None] | None = None,
        read_only: bool = False,
    ) -> None:
        self._path = Path(path)
        self._lock_path = self._path.with_name(self._path.name + ".lock")
        self._mode = validate_mode(executor_mode)
        self._clock = clock
        self._fault_hook = fault_hook
        self._guard = threading.RLock()
        self._closed = False
        self._read_only = bool(read_only)
        #: Shape of the store when the current read-only connection was opened with
        #: ``immutable=1`` (see :meth:`_store_mark`); ``None`` once the handle reads through a
        #: plain ``mode=ro`` connection instead.
        self._immutable_mark: tuple[int, int, bool, bool] | None = None
        self._session = uuid.uuid4().hex
        self._conn: sqlite3.Connection | None = None
        self._lock = OSFileLock(self._lock_path)
        #: Whether the ledger file exists: a read-only open requires it and a writer open that
        #: creates it counts as initialised, so an open instance always reports ``True``.  The
        #: "not initialised" case is a caller that could not open a ledger at all (the CLI maps
        #: an absent file to ``None`` before constructing one).
        self._initialised = self._path.is_file()
        if self._read_only:
            self._open_read_only()
            self._initialised = True
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._lock.acquire():
            raise LeaseConflictError(
                "another writer already holds this ledger",
                detail=(
                    f"{self._path}: could not take the exclusive OS lock "
                    f"{self._lock_path.name}; a second writer must fail instead of waiting"
                ),
            )
        try:
            self._conn = sqlite3.connect(
                str(self._path),
                isolation_level=None,
                check_same_thread=False,
                timeout=BUSY_TIMEOUT_MS / 1000,
            )
            self._conn.row_factory = sqlite3.Row
            self._apply_pragmas()
            self._migrate()
            self._claim_executor_mode()
            self._claim_session()
        except BaseException:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
            self._lock.release()
            raise
        # A writer open creates the file (and its schema) when it was absent.
        self._initialised = True

    # -- read-only construction -------------------------------------------
    def _open_read_only(self) -> None:
        """Open the existing store without writing anything (no dir, lock, file or sidecar)."""
        if not self._path.is_file():
            raise LedgerError(
                "the ledger file does not exist; a read-only open never creates it",
                detail=str(self._path),
            )
        self._conn, self._immutable_mark = self._open_read_only_connection()
        try:
            self._verify_read_only_schema()
            # A read-only open never claims an executor mode: it reads the stored one.
            self._mode = self._read_stored_executor_mode()
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None
            raise

    def _sidecar_paths(self) -> tuple[Path, Path]:
        """The ``-wal`` and ``-shm`` paths that belong to the store file."""
        resolved = self._path.resolve()
        return Path(str(resolved) + "-wal"), Path(str(resolved) + "-shm")

    def _sidecars_exist(self) -> bool:
        """Whether any WAL sidecar exists (a live writer creates them before its first commit)."""
        wal_path, shm_path = self._sidecar_paths()
        return wal_path.exists() or shm_path.exists()

    def _connect_uri(self, *, immutable: bool) -> sqlite3.Connection:
        """Open one read-only SQLite connection, mapping every failure into the taxonomy."""
        query = "&immutable=1" if immutable else ""
        try:
            connection = sqlite3.connect(
                f"{self._path.resolve().as_uri()}?mode=ro{query}",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
                timeout=BUSY_TIMEOUT_MS / 1000,
            )
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        except sqlite3.Error as exc:
            raise LedgerError(
                "could not open the ledger read-only",
                detail=f"{self._path}: {type(exc).__name__}: {exc}",
            ) from exc
        return connection

    def _open_read_only_connection(
        self,
    ) -> tuple[sqlite3.Connection, tuple[int, int, bool, bool] | None]:
        """Choose, open and validate one read-only connection, returning it with its mark.

        A cleanly closed WAL store has no ``-wal``/``-shm`` file, and ``immutable=1`` then
        reads the main database without SQLite creating the WAL sidecars.  When a WAL sidecar
        exists (a live writer, or a crashed writer's uncheckpointed commits) ``immutable=1``
        would *ignore* those commits, so the plain ``mode=ro`` URI is used instead and the WAL
        stays visible; no mark is returned because nothing is trusted without re-checking.
        Guarantee: nothing is created for a cleanly closed store; a crashed store's sidecars
        may be touched by SQLite's read-only WAL access — the database file and the WAL
        contents are never modified.

        ``immutable=1`` is a promise that the file never changes, so the open records the
        store mark (:meth:`_store_mark`) and every read re-checks it; a writer that starts
        *after* this open therefore cannot leave the handle on stale pages.  The existence
        check is repeated right after the open too, and the mark itself is trusted only when
        it shows a clean store: a writer landing between the re-check and the mark is visible
        in the mark's sidecar flags and forces the plain ``mode=ro`` connection.
        """
        if self._sidecars_exist():
            return self._connect_uri(immutable=False), None
        connection = self._connect_uri(immutable=True)
        if self._sidecars_exist():  # a writer started while this open was in flight
            with contextlib.suppress(sqlite3.Error):
                connection.close()
            return self._connect_uri(immutable=False), None
        mark = self._store_mark()
        if mark[2] or mark[3]:  # ...or a writer landed between the re-check and the mark
            with contextlib.suppress(sqlite3.Error):
                connection.close()
            return self._connect_uri(immutable=False), None
        return connection, mark

    def _store_mark(self) -> tuple[int, int, bool, bool]:
        """Identifies the bytes an immutable connection may trust.

        Main-file size and ``mtime_ns`` plus the existence of the WAL sidecars: a writer
        changes at least one of them before (sidecars) or at (size/mtime) its first commit.
        """
        wal_path, shm_path = self._sidecar_paths()
        try:
            stat = self._path.stat()
        except OSError as exc:
            raise LedgerError("the ledger file is no longer accessible", detail=str(exc)) from exc
        return (stat.st_size, stat.st_mtime_ns, wal_path.exists(), shm_path.exists())

    def _refresh_read_only_connection(self) -> None:
        """Reopen through the open's chooser once the store changed after an immutable open.

        An immutable connection ignores a WAL and caches the pages it has read, so after a
        writer starts it would answer stale or mixed data.  The replacement uses the same
        chooser as the open — plain ``mode=ro`` while the writer's sidecars exist, immutable
        with a fresh mark when the store is clean again — so a store that is cleanly closed
        gets no sidecar files from the refresh either.  The replacement is opened *before* the
        live connection and mark are touched: a failed reopen leaves the handle exactly as it
        was, so the next read retries instead of hitting a closed connection.
        """
        if not self._read_only or self._immutable_mark is None:
            return
        if self._store_mark() == self._immutable_mark:
            return
        connection, mark = self._open_read_only_connection()
        previous = self._conn
        self._conn = connection
        self._immutable_mark = mark
        with contextlib.suppress(sqlite3.Error):
            if previous is not None:
                previous.close()

    def _read_stored_executor_mode(self) -> str:
        """The executor mode recorded in the store (a read-only open reports, never claims)."""
        row = self._read_one("SELECT value FROM store_meta WHERE key = 'executor_mode'", ())
        if row is None:
            raise StoreCorruptionError("the ledger does not record its executor mode", detail=str(self._path))
        return validate_mode(str(row[0]))

    def _verify_read_only_schema(self) -> None:
        """Refuse a file that is not a supported ledger before any query trusts it."""
        try:
            rows = self._read_all("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1", ())
        except LedgerError as exc:
            raise StoreCorruptionError(
                "the file is not an upstream-sync ledger",
                detail=f"{self._path}: {exc.message}",
            ) from exc
        if not rows:
            raise StoreCorruptionError(
                "the file is not an upstream-sync ledger",
                detail=f"{self._path}: no schema version is recorded",
            )
        version = int(rows[0][0])
        if version != SCHEMA_VERSION:
            raise LedgerError(
                "the ledger schema is not the supported version for a read-only open",
                detail=(
                    f"{self._path}: stored schema {version}, this build reads {SCHEMA_VERSION}; "
                    "run an --apply scan (or reconcile) first to migrate it"
                ),
            )

    # -- construction helpers ---------------------------------------------
    def _apply_pragmas(self) -> None:
        connection = self._require_connection()
        # WAL survives crashes and lets a reader coexist with the writer; synchronous=FULL is
        # the durability level a progress ledger needs (a lost commit means a duplicate issue).
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
        if mode is None or str(mode[0]).lower() != "wal":
            raise LedgerError(
                "could not enable WAL on the ledger database",
                detail=f"{self._path}: journal_mode={mode[0] if mode else 'unknown'}",
            )
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")

    def _migrate(self) -> None:
        connection = self._require_connection()
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            rows = connection.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            current = int(rows[-1][0]) if rows else 0
            if current > SCHEMA_VERSION:
                raise LedgerError(
                    "the ledger was written by a newer version of upstream-sync",
                    detail=f"{self._path}: schema {current} > supported {SCHEMA_VERSION}",
                )
            now = utc_now(self._clock)
            for version, statements in MIGRATIONS:
                if version <= current:
                    continue
                for statement in statements:
                    connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, now),
                )
            connection.execute("INSERT OR IGNORE INTO store_meta (key, value) VALUES ('revision', '0')")
        except BaseException:
            connection.rollback()
            raise
        connection.commit()

    def _claim_executor_mode(self) -> None:
        connection = self._require_connection()
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute("SELECT value FROM store_meta WHERE key = 'executor_mode'").fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO store_meta (key, value) VALUES ('executor_mode', ?)",
                    (self._mode,),
                )
            elif str(row[0]) != self._mode:
                raise ExecutorModeError(
                    "this ledger was created for the other executor mode",
                    detail=(
                        f"{self._path}: stored executor_mode={row[0]!r}, requested "
                        f"{self._mode!r}; local and cloud executors never share a queue"
                    ),
                )
        except BaseException:
            connection.rollback()
            raise
        connection.commit()

    def _claim_session(self) -> None:
        """Record this store session and reclaim leases from a session that no longer exists.

        The exclusive OS lock is held at this point, so a lease row written by another session
        belongs to a process that is gone: keeping it would refuse the recovery run for the whole
        lease TTL (``PROTOCOL.md`` §Claim 与证据 allows expiry-based reclamation, but the OS lock
        is a *stronger* proof, so the reclaim is immediate).
        """
        connection = self._require_connection()
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                "INSERT INTO store_meta (key, value) VALUES ('session_id', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (self._session,),
            )
            connection.execute("DELETE FROM writer_leases WHERE session != ?", (self._session,))
            connection.execute("INSERT OR IGNORE INTO store_meta (key, value) VALUES ('revision', '0')")
        except BaseException:
            connection.rollback()
            raise
        connection.commit()

    # -- introspection ----------------------------------------------------
    @property
    def path(self) -> Path:
        return self._path

    @property
    def session(self) -> str:
        """Identity of this store session (used to reclaim dead processes' leases)."""
        return self._session

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def executor_mode(self) -> str:
        return self._mode

    @property
    def read_only(self) -> bool:
        """Whether this handle was opened for reading only (it never writes)."""
        return self._read_only

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def initialised(self) -> bool:
        """Whether the ledger file exists (a writer open that created it counts as initialised)."""
        return self._initialised

    @property
    def revision(self) -> int:
        row = self._read_one("SELECT value FROM store_meta WHERE key = 'revision'", ())
        if row is None:
            raise StoreCorruptionError("the ledger has no revision counter")
        return int(row[0])

    def now(self) -> float:
        return float(self._clock())

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"LocalLedger({str(self._path)!r}, mode={self._mode!r}, "
            f"read_only={self._read_only!r}, closed={self._closed})"
        )

    def integrity_check(self) -> str:
        """``PRAGMA integrity_check`` (``"ok"`` for a healthy store)."""
        rows = self._read_all("PRAGMA integrity_check", ())
        return str(rows[0][0]) if rows else "no result"

    # -- plumbing ---------------------------------------------------------
    def _require_connection(self) -> sqlite3.Connection:
        if self._closed or self._conn is None:
            raise LedgerError("the ledger is closed")
        return self._conn

    def _fault(self, label: str) -> None:
        if self._fault_hook is not None:
            self._fault_hook(label)

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """One atomic write: ``BEGIN IMMEDIATE`` ... ``COMMIT`` (rollback on any exception).

        This is the single write gate of the store: a read-only handle refuses here, so every
        mutating method (cursor, intent, record, lease) fails with
        :class:`~upstream_sync.errors.StateError` before touching the database.
        """
        if self._read_only:
            raise StateError(
                "the ledger is opened read-only; refusing to write",
                detail=str(self._path),
            )
        with self._guard:
            connection = self._require_connection()
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                raise LedgerError("could not start a ledger write transaction", detail=str(exc)) from exc
            try:
                yield connection
                self._fault("before_commit")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    connection.rollback()
                raise
            connection.commit()

    def _read_all(self, sql: str, params: Sequence[Any]) -> list[sqlite3.Row]:
        with self._guard:
            if self._read_only:
                # ``immutable=1`` is only valid while the store is unchanged: before reading,
                # fall back to ``mode=ro`` if a writer has touched it since the open.
                self._refresh_read_only_connection()
            connection = self._require_connection()
            try:
                rows = self._fetch_all(connection.execute(sql, params))
            except sqlite3.DatabaseError as exc:
                raise LedgerError("could not read the ledger", detail=str(exc)) from exc
            if (
                self._read_only
                and self._immutable_mark is not None
                and self._store_mark() != self._immutable_mark
            ):
                # The store changed while this statement ran: an immutable read of a moving
                # file is not trustworthy, so take it again on the refreshed connection.
                self._refresh_read_only_connection()
                return self._read_all(sql, params)
            return rows

    def _fetch_all(self, cursor: sqlite3.Cursor) -> list[sqlite3.Row]:
        """Materialise one statement's rows (the seam a test uses to interleave a commit)."""
        return list(cursor.fetchall())

    def _read_one(self, sql: str, params: Sequence[Any]) -> sqlite3.Row | None:
        rows = self._read_all(sql, params)
        return rows[0] if rows else None

    @staticmethod
    def _bump_revision(connection: sqlite3.Connection) -> int:
        connection.execute(
            "UPDATE store_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE key = 'revision'"
        )
        row = connection.execute("SELECT value FROM store_meta WHERE key = 'revision'").fetchone()
        if row is None:
            raise StoreCorruptionError("the ledger has no revision counter")
        return int(row[0])

    # -- row mapping ------------------------------------------------------
    @staticmethod
    def _row_to_cursor(row: sqlite3.Row) -> Cursor:
        cursor = Cursor(
            repo=str(row["repo"]),
            ref=str(row["ref"]),
            stream=str(row["stream"]),
            sha=str(row["sha"]),
            event_id=str(row["event_id"]),
            position=int(row["position"]),
            updated_at=str(row["updated_at"]),
            digest=str(row["digest"]),
        )
        if cursor.digest != cursor_digest(cursor):
            raise StoreCorruptionError(
                "stored cursor failed its digest check",
                detail=f"{cursor.repo} {cursor.ref} {cursor.stream}: position {cursor.position}",
            )
        return cursor

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> Intent:
        raw_payload = row["payload"]
        payload: dict[str, Any] | None = None
        if raw_payload is not None:
            try:
                loaded = json.loads(str(raw_payload))
            except json.JSONDecodeError as exc:
                raise StoreCorruptionError(
                    "stored intent payload is not valid JSON", detail=str(row["task_id"])
                ) from exc
            if not isinstance(loaded, dict):
                raise StoreCorruptionError(
                    "stored intent payload is not an object", detail=str(row["task_id"])
                )
            payload = loaded
            if payload_digest_of(payload) != str(row["payload_digest"]):
                raise StoreCorruptionError(
                    "stored intent payload does not match its digest",
                    detail=str(row["task_id"]),
                )
        intent = Intent(
            task_id=str(row["task_id"]),
            event_id=str(row["event_id"]),
            repo=str(row["repo"]),
            ref=str(row["ref"]),
            stream=str(row["stream"]),
            payload_digest=str(row["payload_digest"]),
            payload=payload,
            position=int(row["position"]) if row["position"] is not None else None,
            state=str(row["state"]),
            attempts=int(row["attempts"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            expires_at=row["expires_at"],
            issue_number=int(row["issue_number"]) if row["issue_number"] is not None else None,
            issue_url=row["issue_url"],
            verified_at=row["verified_at"],
            body_digest=row["body_digest"],
            reason=row["reason"],
            reason_detail=row["reason_detail"],
            claimed_by=row["claimed_by"],
            observed_digest=row["observed_digest"],
            blocked_from_state=row["blocked_from_state"],
        )
        problem = intent_evidence_problem(intent)
        if problem is not None:
            # A state without its evidence is a fabricated state; refuse the row (U05R6-F1).
            raise StoreCorruptionError(
                "intent state is not backed by evidence",
                detail=f"{intent.task_id}: {problem}",
            )
        if intent.claimed_by is not None:
            try:
                validate_owner(intent.claimed_by)
            except ContractError as exc:
                raise StoreCorruptionError(
                    "intent records an invalid claiming owner", detail=intent.task_id
                ) from exc
        return intent

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> Record:

        try:
            evidence = json.loads(str(row["evidence"]))
        except json.JSONDecodeError as exc:
            raise StoreCorruptionError(
                "stored evidence is not valid JSON", detail=str(row["task_id"])
            ) from exc
        if not isinstance(evidence, dict):
            raise StoreCorruptionError("stored evidence is not an object", detail=str(row["task_id"]))
        if digest_value(evidence) != str(row["evidence_digest"]):
            raise StoreCorruptionError(
                "stored evidence does not match its digest", detail=str(row["task_id"])
            )
        record = Record(
            task_id=str(row["task_id"]),
            repo=str(row["repo"]),
            ref=str(row["ref"]),
            stream=str(row["stream"]),
            event_id=str(row["event_id"]),
            disposition=str(row["disposition"]),
            evidence=evidence,
            evidence_digest=str(row["evidence_digest"]),
            recorded_at=str(row["recorded_at"]),
            updated_at=str(row["updated_at"]),
            digest=str(row["digest"]),
        )
        if record.digest != record_digest(record):
            raise StoreCorruptionError("stored record failed its digest check", detail=record.task_id)
        return record

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> WriterLease:
        for column in ("owner", "previous_owner"):
            value = row[column]
            if value is None:
                continue
            try:
                validate_owner(str(value))
            except ContractError as exc:
                raise StoreCorruptionError(
                    "lease records an invalid owner", detail=str(row["scope"])
                ) from exc
        return WriterLease(
            scope=str(row["scope"]),
            owner=str(row["owner"]),
            fence=str(row["fence"]),
            epoch=int(row["epoch"]),
            acquired_at=str(row["acquired_at"]),
            expires_at=str(row["expires_at"]),
            took_over=bool(row["took_over"]),
            previous_owner=row["previous_owner"],
            previous_expires_at=row["previous_expires_at"],
        )

    def _read_intent_row(self, task_id: str) -> Intent | None:
        row = self._read_one(f"SELECT {_INTENT_COLUMNS} FROM intents WHERE task_id = ?", (task_id,))
        return None if row is None else self._row_to_intent(row)

    # -- cursors ----------------------------------------------------------
    def get_cursor(self, repo: str, ref: str, stream: str) -> Cursor | None:
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        row = self._read_one(
            f"SELECT {_CURSOR_COLUMNS} FROM cursors WHERE repo = ? AND ref = ? AND stream = ?",
            (repo, ref, stream),
        )
        return None if row is None else self._row_to_cursor(row)

    def put_cursor(
        self,
        repo: str,
        ref: str,
        stream: str,
        cursor: Cursor,
        *,
        via_intent: str | None = None,
        allow_rewind: bool = False,
    ) -> Cursor:
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        if not isinstance(cursor, Cursor):
            raise ContractError("cursor must be a Cursor", detail=type(cursor).__name__)
        validate_count(cursor.position, label="cursor position", minimum=0)
        if (cursor.repo, cursor.ref, cursor.stream) != (repo, ref, stream):
            raise ContractError(
                "cursor does not belong to the requested stream",
                detail=f"cursor={cursor.repo} {cursor.ref} {cursor.stream}",
            )
        validate_sha(cursor.sha, stream=stream)
        if cursor.event_id:
            validate_event_id(cursor.event_id)
        sealed = replace(
            cursor,
            updated_at=utc_now(self._clock),
            digest="",
        )
        sealed = replace(sealed, digest=cursor_digest(sealed))
        with self._transaction() as connection:
            stored_row = connection.execute(
                f"SELECT {_CURSOR_COLUMNS} FROM cursors WHERE repo = ? AND ref = ? AND stream = ?",
                (repo, ref, stream),
            ).fetchone()
            stored = None if stored_row is None else self._row_to_cursor(stored_row)
            placeholders = ", ".join("?" for _ in sorted(BLOCKING_CURSOR_INTENT_STATES))
            blocking_rows = connection.execute(
                "SELECT "
                + _INTENT_COLUMNS
                + " FROM intents WHERE repo = ? AND ref = ? AND stream = ? AND state IN ("
                + placeholders
                + ") ORDER BY position IS NULL, position, task_id",
                (repo, ref, stream, *sorted(BLOCKING_CURSOR_INTENT_STATES)),
            ).fetchall()
            blocking = [self._row_to_intent(row) for row in blocking_rows]
            # A cursor is never written past a state the ledger could not read back: the unfenced
            # path (``via_intent=None``, e.g. the explicit re-baseline) validates the stream's
            # ``verified`` rows exactly like the fenced path does (U05R7-F1).  Validation only —
            # these rows are not blockers.
            verified_rows = connection.execute(
                "SELECT "
                + _INTENT_COLUMNS
                + " FROM intents WHERE repo = ? AND ref = ? AND stream = ? AND state = 'verified'",
                (repo, ref, stream),
            ).fetchall()
            for row in verified_rows:
                self._row_to_intent(row)
            via = None
            if via_intent is not None:
                via_row = connection.execute(
                    f"SELECT {_INTENT_COLUMNS} FROM intents WHERE task_id = ?",
                    (validate_task_id(via_intent),),
                ).fetchone()
                if via_row is None:
                    raise IntentStateError("the confirming intent does not exist", detail=via_intent)
                via = self._row_to_intent(via_row)
            decision = decide_cursor_advance(
                stored,
                sealed,
                blocking_intents=blocking,
                via_intent=via,
                allow_rewind=allow_rewind,
            )
            if decision == "noop":
                assert stored is not None
                return stored
            connection.execute(
                "INSERT INTO cursors (repo, ref, stream, sha, event_id, position, updated_at, digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (repo, ref, stream) DO UPDATE SET "
                "sha = excluded.sha, event_id = excluded.event_id, position = excluded.position, "
                "updated_at = excluded.updated_at, digest = excluded.digest",
                (
                    repo,
                    ref,
                    stream,
                    sealed.sha,
                    sealed.event_id,
                    sealed.position,
                    sealed.updated_at,
                    sealed.digest,
                ),
            )
            self._fault("after_cursor_row")
            self._bump_revision(connection)
            return sealed

    # -- intents ----------------------------------------------------------
    def begin_intent(
        self,
        task_id: str,
        *,
        event_id: str,
        repo: str,
        ref: str,
        stream: str,
        payload_digest: str | None = None,
        payload: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
        position: int | None = None,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        event_id = validate_event_id(event_id)
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        materialised = validate_payload(payload)
        computed = payload_digest_of(materialised)
        if position is not None:
            validate_count(position, label="position", minimum=0)
        if payload_digest is not None:
            validate_digest(payload_digest, label="payload_digest")
            if materialised is not None and payload_digest != computed:
                raise ContractError(
                    "payload_digest does not match the payload",
                    detail=f"declared {payload_digest[:12]}…, computed {computed[:12]}…",
                )
            digest = payload_digest
        else:
            digest = computed
        if expires_at is not None:
            validate_timestamp(expires_at, "expires_at")
        if position is not None and (isinstance(position, bool) or not isinstance(position, int)):
            raise ContractError("position must be an integer", detail=repr(position))
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT {_INTENT_COLUMNS} FROM intents WHERE task_id = ?", (task_id,)
            ).fetchone()
            existing = None if row is None else self._row_to_intent(row)
            decision = decide_begin_intent(existing, payload_digest=digest)
            if decision == "noop":
                assert existing is not None
                return existing
            now = utc_now(self._clock)
            connection.execute(
                "INSERT INTO intents (task_id, event_id, repo, ref, stream, payload_digest, "
                "payload, position, state, attempts, created_at, updated_at, expires_at, "
                "issue_number, issue_url, verified_at, body_digest, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, NULL, NULL, NULL, NULL, NULL)",
                (
                    task_id,
                    event_id,
                    repo,
                    ref,
                    stream,
                    digest,
                    None if materialised is None else _dump_json(materialised),
                    position,
                    now,
                    now,
                    expires_at,
                ),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            created = connection.execute(
                f"SELECT {_INTENT_COLUMNS} FROM intents WHERE task_id = ?", (task_id,)
            ).fetchone()
        assert created is not None
        return self._row_to_intent(created)

    def get_intent(self, task_id: str) -> Intent | None:
        return self._read_intent_row(validate_task_id(task_id))

    def mark_intent_creating(
        self,
        task_id: str,
        *,
        attempt: int = 1,
        fence: LeaseFence | None = None,
    ) -> Claim:
        task_id = validate_task_id(task_id)
        validate_count(attempt, label="attempt")
        validate_lease_fence(fence)
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            lease = None
            if fence is not None:
                lease = self._lease_in_tx(connection, fence.scope)
            decision = decide_claim_intent(intent, fence=fence, lease=lease)
            if decision == "noop":
                return Claim(applied=False, previous_state=intent.state, intent=intent)
            connection.execute(
                "UPDATE intents SET state = 'creating', attempts = MAX(attempts, ?), "
                "claimed_by = ?, updated_at = ? WHERE task_id = ?",
                (
                    attempt,
                    fence.owner if fence is not None else None,
                    utc_now(self._clock),
                    task_id,
                ),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            updated = self._intent_in_tx(connection, task_id)
            return Claim(applied=True, previous_state=intent.state, intent=updated)

    def mark_intent_created(self, task_id: str, issue_number: int, issue_url: str | None = None) -> Intent:
        task_id = validate_task_id(task_id)
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            decision = decide_mark_created(intent, issue_number=issue_number, issue_url=issue_url)
            if decision == "noop":
                return intent
            connection.execute(
                "UPDATE intents SET state = 'created', issue_number = ?, issue_url = ?, "
                "updated_at = ? WHERE task_id = ?",
                (issue_number, issue_url, utc_now(self._clock), task_id),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            return self._intent_in_tx(connection, task_id)

    def mark_intent_verified(self, task_id: str, verified_at: str, body_digest: str) -> Intent:
        task_id = validate_task_id(task_id)
        if not isinstance(verified_at, str) or not verified_at:
            raise ContractError("verified_at must be an ISO-8601 timestamp")
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            decision = decide_mark_verified(intent, body_digest=body_digest)
            if decision == "noop":
                return intent
            connection.execute(
                "UPDATE intents SET state = 'verified', verified_at = ?, body_digest = ?, "
                "updated_at = ? WHERE task_id = ?",
                (verified_at, body_digest, utc_now(self._clock), task_id),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            return self._intent_in_tx(connection, task_id)

    def abandon_intent(
        self,
        task_id: str,
        reason: str,
        *,
        detail: str | None = None,
        observed_digest: str | None = None,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        reason = validate_block_reason(reason)
        detail = validate_reason_detail(detail)
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            if decide_abandon(intent, reason=reason, observed_digest=observed_digest) == "noop":
                return intent
            connection.execute(
                "UPDATE intents SET state = 'abandoned', reason = ?, reason_detail = ?, "
                "observed_digest = COALESCE(?, observed_digest), blocked_from_state = ?, "
                "updated_at = ? WHERE task_id = ?",
                (reason, detail, observed_digest, intent.state, utc_now(self._clock), task_id),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            return self._intent_in_tx(connection, task_id)

    def resolve_block(
        self,
        task_id: str,
        *,
        operator: str,
        note: str,
        evidence: int | None = None,
        allow_retry: bool = False,
        accept_content: bool = False,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        operator = validate_owner(operator)
        note = validate_operator_note(note)
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            restored_state, number = decide_block_resolution(
                intent,
                evidence_issue=evidence,
                allow_retry=allow_retry,
                accept_content=accept_content,
            )
            now = utc_now(self._clock)
            connection.execute(
                "INSERT INTO resolutions (task_id, operator, note, evidence, reason, "
                "restored_state, payload_digest, observed_digest, resolved_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    operator,
                    note,
                    evidence,
                    intent.reason,
                    restored_state,
                    intent.payload_digest,
                    intent.observed_digest,
                    now,
                ),
            )
            connection.execute(
                "UPDATE intents SET state = ?, issue_number = COALESCE(?, issue_number), "
                "reason = NULL, reason_detail = NULL, claimed_by = NULL, updated_at = ? "
                "WHERE task_id = ?",
                (restored_state, number, now, task_id),
            )
            self._fault("after_intent_row")
            self._bump_revision(connection)
            return self._intent_in_tx(connection, task_id)

    def resolutions(self, task_id: str) -> list[dict[str, Any]]:
        """The audit trail of explicit BLOCKED resolutions for one task (oldest first)."""
        task_id = validate_task_id(task_id)
        rows = self._read_all(
            "SELECT operator, note, evidence, reason, restored_state, payload_digest, "
            "observed_digest, resolved_at FROM resolutions WHERE task_id = ? ORDER BY id",
            (task_id,),
        )
        return [dict(row) for row in rows]

    def pending_intents(
        self,
        repo: str | None = None,
        older_than: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        clauses = [
            "(i.state IN ('pending', 'creating', 'created') OR (i.state = 'verified' AND r.task_id IS NULL))"
        ]
        params: list[Any] = []
        if repo is not None:
            clauses.append("i.repo = ?")
            params.append(validate_repo(repo))
        if ref is not None:
            clauses.append("i.ref = ?")
            params.append(validate_ref(ref))
        if stream is not None:
            clauses.append("i.stream = ?")
            params.append(validate_stream(stream))
        if older_than is not None:
            validate_timestamp(older_than, "older_than")
            clauses.append("i.created_at <= ?")
            params.append(older_than)
        rows = self._read_all(
            "SELECT i.task_id, i.event_id, i.repo, i.ref, i.stream, i.payload_digest, i.payload, "
            "i.position, i.state, i.attempts, i.created_at, i.updated_at, i.expires_at, "
            "i.issue_number, i.issue_url, i.verified_at, i.body_digest, i.reason, "
            "i.reason_detail, i.claimed_by, i.observed_digest, i.blocked_from_state "
            "FROM intents AS i LEFT JOIN records AS r ON r.task_id = i.task_id "
            "WHERE " + " AND ".join(clauses) + " ORDER BY i.created_at, i.task_id",
            params,
        )
        return [self._row_to_intent(row) for row in rows]

    def blocked_intents(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        clauses = ["state = 'abandoned'"]
        params: list[Any] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(validate_repo(repo))
        if ref is not None:
            clauses.append("ref = ?")
            params.append(validate_ref(ref))
        if stream is not None:
            clauses.append("stream = ?")
            params.append(validate_stream(stream))
        rows = self._read_all(
            f"SELECT {_INTENT_COLUMNS} FROM intents WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, task_id",
            params,
        )
        return [self._row_to_intent(row) for row in rows]

    def _lease_in_tx(self, connection: sqlite3.Connection, scope: str) -> WriterLease | None:
        row = connection.execute(
            f"SELECT {_LEASE_COLUMNS} FROM writer_leases WHERE scope = ?", (scope,)
        ).fetchone()
        return None if row is None else self._row_to_lease(row)

    def _intent_in_tx(self, connection: sqlite3.Connection, task_id: str) -> Intent:
        row = connection.execute(
            f"SELECT {_INTENT_COLUMNS} FROM intents WHERE task_id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise IntentStateError("no intent is recorded for this task", detail=task_id)
        return self._row_to_intent(row)

    # -- dispositions -----------------------------------------------------
    def record_disposition(
        self,
        task_id: str,
        disposition: str,
        *,
        evidence: Mapping[str, Any] | None = None,
        allow_override: bool = False,
    ) -> Record:
        task_id = validate_task_id(task_id)
        disposition = validate_disposition(disposition)
        materialised = validate_evidence(evidence)
        evidence_digest = digest_value(materialised)
        with self._transaction() as connection:
            intent = self._intent_in_tx(connection, task_id)
            row = connection.execute(
                f"SELECT {_RECORD_COLUMNS} FROM records WHERE task_id = ?", (task_id,)
            ).fetchone()
            existing = None if row is None else self._row_to_record(row)
            decision = decide_record(
                existing,
                disposition=disposition,
                evidence_digest=evidence_digest,
                allow_override=allow_override,
            )
            if decision == "noop":
                assert existing is not None
                return existing
            now = utc_now(self._clock)
            digest = digest_value(
                {
                    "task_id": task_id,
                    "disposition": disposition,
                    "evidence_digest": evidence_digest,
                }
            )
            if decision == "create":
                connection.execute(
                    "INSERT INTO records (task_id, repo, ref, stream, event_id, disposition, "
                    "evidence, evidence_digest, recorded_at, updated_at, digest) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        intent.repo,
                        intent.ref,
                        intent.stream,
                        intent.event_id,
                        disposition,
                        _dump_json(materialised),
                        evidence_digest,
                        now,
                        now,
                        digest,
                    ),
                )
            else:
                connection.execute(
                    "UPDATE records SET disposition = ?, evidence = ?, evidence_digest = ?, "
                    "updated_at = ?, digest = ? WHERE task_id = ?",
                    (disposition, _dump_json(materialised), evidence_digest, now, digest, task_id),
                )
            self._fault("after_record_row")
            self._bump_revision(connection)
            written = connection.execute(
                f"SELECT {_RECORD_COLUMNS} FROM records WHERE task_id = ?", (task_id,)
            ).fetchone()
        assert written is not None
        return self._row_to_record(written)

    def find_task(self, task_id: str) -> Record | None:
        task_id = validate_task_id(task_id)
        row = self._read_one(f"SELECT {_RECORD_COLUMNS} FROM records WHERE task_id = ?", (task_id,))
        return None if row is None else self._row_to_record(row)

    def list_records(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
        disposition: str | None = None,
        limit: int | None = None,
    ) -> list[Record]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo is not None:
            clauses.append("repo = ?")
            params.append(validate_repo(repo))
        if ref is not None:
            clauses.append("ref = ?")
            params.append(validate_ref(ref))
        if stream is not None:
            clauses.append("stream = ?")
            params.append(validate_stream(stream))
        if disposition is not None:
            clauses.append("disposition = ?")
            params.append(validate_disposition(disposition))
        sql = f"SELECT {_RECORD_COLUMNS} FROM records"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY recorded_at, task_id"
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ContractError("limit must be a non-negative integer", detail=repr(limit))
            sql += " LIMIT ?"
            params.append(limit)
        return [self._row_to_record(row) for row in self._read_all(sql, params)]

    # -- writer leases ----------------------------------------------------
    def acquire_writer(
        self, scope: str, owner: str, *, lease_seconds: int | float = 900
    ) -> WriterLeaseHandle:
        scope = validate_scope(scope)
        owner = validate_owner(owner)
        seconds = _positive_seconds(lease_seconds)
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT {_LEASE_COLUMNS} FROM writer_leases WHERE scope = ?", (scope,)
            ).fetchone()
            existing = None if row is None else self._row_to_lease(row)
            now = self.now()
            decision = decide_lease(existing, scope=scope, owner=owner, now=now)
            if decision == "held":
                assert existing is not None
                raise LeaseConflictError(
                    "another writer holds a live lease",
                    detail=(
                        f"{scope} is owned by {existing.owner!r} until {existing.expires_at}; "
                        "a second writer must fail fast, not wait"
                    ),
                )
            acquired_at = utc_now(self._clock)
            expires_at = utc_now(lambda: now + float(seconds))
            epoch = (existing.epoch + 1) if existing is not None else 1
            took_over = decision == "takeover"
            connection.execute(
                "INSERT INTO writer_leases (scope, owner, fence, epoch, acquired_at, expires_at, "
                "took_over, previous_owner, previous_expires_at, session) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (scope) DO UPDATE SET owner = excluded.owner, fence = excluded.fence, "
                "epoch = excluded.epoch, acquired_at = excluded.acquired_at, "
                "expires_at = excluded.expires_at, took_over = excluded.took_over, "
                "previous_owner = excluded.previous_owner, "
                "previous_expires_at = excluded.previous_expires_at, session = excluded.session",
                (
                    scope,
                    owner,
                    new_lease_token(),
                    epoch,
                    acquired_at,
                    expires_at,
                    1 if took_over else 0,
                    existing.owner if existing is not None else None,
                    existing.expires_at if existing is not None else None,
                    self._session,
                ),
            )
            self._fault("after_lease_row")
            stored = connection.execute(
                f"SELECT {_LEASE_COLUMNS} FROM writer_leases WHERE scope = ?", (scope,)
            ).fetchone()
        assert stored is not None
        return WriterLeaseHandle(self, self._row_to_lease(stored))

    def release_writer(self, handle: WriterLeaseHandle) -> bool:
        if not isinstance(handle, WriterLeaseHandle):
            raise ContractError("release_writer expects a WriterLeaseHandle")
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT {_LEASE_COLUMNS} FROM writer_leases WHERE scope = ?", (handle.scope,)
            ).fetchone()
            if row is None:
                return False
            stored = self._row_to_lease(row)
            if stored.fence != handle.fence:
                # Someone else took the lease over; releasing it would steal their slot.
                return False
            connection.execute("DELETE FROM writer_leases WHERE scope = ?", (handle.scope,))
            self._fault("after_lease_row")
            return True

    def renew_writer(self, handle: WriterLeaseHandle, *, lease_seconds: int | float = 900) -> WriterLease:
        if not isinstance(handle, WriterLeaseHandle):
            raise ContractError("renew_writer expects a WriterLeaseHandle")
        seconds = _positive_seconds(lease_seconds)
        with self._transaction() as connection:
            existing = self._lease_in_tx(connection, handle.scope)
            if existing is None or existing.fence != handle.fence:
                raise StaleFenceError(
                    "cannot renew a lease this writer no longer holds",
                    detail=f"{handle.scope}: fence {handle.fence[:8]}…",
                )
            now = self.now()
            decide_lease_renewal(
                existing,
                fence=LeaseFence.of(existing),
                scope=handle.scope,
                owner=handle.owner,
                now=now,
            )
            expires_at = utc_now(lambda: now + float(seconds))
            connection.execute(
                "UPDATE writer_leases SET expires_at = ? WHERE scope = ?",
                (expires_at, handle.scope),
            )
            self._fault("after_lease_row")
            renewed = self._lease_in_tx(connection, handle.scope)
        assert renewed is not None
        return renewed

    # -- lifecycle --------------------------------------------------------
    def close(self) -> None:
        """Close the database and release the OS lock.  Idempotent, never leaks a handle."""
        if self._closed:
            return
        self._closed = True
        connection, self._conn = self._conn, None
        try:
            if connection is not None:
                with contextlib.suppress(sqlite3.Error):
                    connection.close()
        finally:
            self._lock.release()

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _dump_json(value: Any) -> str:
    return canonical_json(value)


def _positive_seconds(value: int | float) -> float:
    """Lease duration in seconds; shared bounds (finite, ``(0, MAX_LEASE_SECONDS]``)."""
    return validate_lease_seconds(value)


__all__ = [
    "BUSY_TIMEOUT_MS",
    "LOCK_BYTES",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "LocalLedger",
    "OSFileLock",
]

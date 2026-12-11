#!/usr/bin/env python3
"""A minimal **local** consumer for tasks exported by ``upstream-sync export --format jsonl``.

What this example is
--------------------
A complete, reviewable implementation of the consumer half of the issue-task protocol: it
reads one contract task per line on **stdin**, verifies it three ways (contract schema,
deterministic identity, and the trusted ledger), claims it in its own SQLite store
with a single-writer OS lock, writes the two artefacts an executor needs, and **stops**.

The trusted ledger is whichever the configuration selects: a local SQLite file
(``state_mode = "local"``) or the ``upstream-state`` document (``state_mode = "remote"``),
opened read-only with ordinary ``GET`` requests. With remote state the export recovers each
payload from the target repository issue; this consumer re-reads the same document to prove
that the intent is still ``verified``, that a disposition is still recorded and that the
payload digest matches, so it never trusts the pipe, and the target/upstream allow-list
checks are identical in both modes.

The two artefacts are the whole compatibility contract with any local executor (including an
existing Dispatcher):

1. the task payload, exactly as exported and re-validated against
   ``contracts/issue-task/v1/task.schema.json``;
2. a hand-off snapshot that validates against
   ``contracts/issue-task/v1/state.schema.json`` (``state: "CLAIMED"``, ``executor: "local"``,
   ``lease_owner``, ``lease_until``, ``base_sha``, ``head_sha: null``, ``revision``,
   ``round: 0``, ``attempt: 1``, ``pr_number: null``, and the ``issue_number`` the trusted
   ledger recorded for the task).

Nothing else crosses the boundary, and nothing here is executed: this program never runs a
model, a shell, a subprocess, ``git`` or upstream code, and it never opens a network connection
itself.  It does read the target's issues once per batch at claim time, but only through the
product's own read-only adapter (``upstream_sync.report.issue_standing`` over the
``GitHubClient`` built by ``upstream_sync.runtime``), so the network call still lives inside
``upstream_sync.github`` and this example imports no network module.  Deciding *how* to
implement a task belongs to the operator's executor; see ``README.md``.

The claim-time re-check (and the race it cannot close)
-----------------------------------------------------
A successful export proves what the *trusted ledger* recorded; it does not prove that the task
is still claimable.  An issue can be closed, deleted, edited, moved, emptied of its envelope, or
its queue's authorization revoked between the export and the claim.  Immediately before the
first claim of a batch this consumer therefore re-reads the configuration file from disk
(``execution_owner`` is evaluated at claim time, so a revocation made while the consumer runs is
honoured), walks the target repository's issues **once** and refuses every task whose recorded
issue is missing, not the canonical ``https://github.com/<target>/issues/<number>`` URL, not
``open``, edited (its current body digest differs from the ledger's verified ``body_digest``) or
no longer an envelope carrying the same task id.  A transport error, an HTTP error, a
missing/unauthorized token or any other failure to *confirm* the state fails closed before any
claim in the batch: nothing is claimed.

The check and the claim are **not one atomic transaction** across GitHub and this claim store,
and this example does not claim otherwise.  An issue closed or an authorization revoked in the
window between the re-check and the claim row is not detected; the snapshot's ``CLAIMED`` state
is not proof that the issue is still open.  That residual window is the executor's responsibility:
the executor re-confirms the authorization before it starts work, and cancelling a task that is
already running (issue closed by hand, queue moved to the cloud executor) is the executor's job.
There is no scheduler and no cancellation system here.

Why claim at all
----------------
``PROTOCOL.md`` §Claim 与证据: one ``execution_owner`` per repository, a lease, and a
monotonic revision.  Two consumers (or the same consumer restarted with a different
``--executor`` name) must never end up with two valid claims for one task id, so the claim is
a single row keyed by ``task_id`` and the store enforces it with ``BEGIN IMMEDIATE`` plus an
OS-level lock on the store file.  A lease that expired may only be taken over when a
liveness check *proves* the previous owner is gone; the default hook proves nothing, and the
operator can assert it explicitly with ``--take-over-expired`` after checking by hand.

A claim never outlives a failed hand-off
----------------------------------------
The hand-off directory is prepared *before* the claim, so an unusable ``--handoff-dir`` (the
path is a regular file, a parent cannot be created, permissions) fails with exit 6 and claims
nothing.  If writing the two artefacts fails *after* the claim, the claim is released again
(state ``RELEASED``, revision bumped) and the command fails with exit 6: a live lease without
the artefacts the executor consumes would block the task until its lease expired for nothing.

Exit codes (the ``upstream_sync.errors`` taxonomy, so a scheduler can branch on them)
------------------------------------------------------------------------------------
===== ==========================================================================
0     every task on stdin was verified (and claimed, unless ``--dry-run``)
2     usage/configuration problem (bad option, bad lease, bad config file)
3     contract violation (bad JSONL line, schema, or task identity)
4     the claim-time re-check could not read the target's issues (network/HTTP
      failure, issue walk not visible): nothing was claimed
5     the claim-time re-check was rejected by GitHub (missing/unauthorized token):
      nothing was claimed
6     state conflict (claim refused, unproven liveness, ledger disagrees, the
      task's issue is no longer claimable, hand-off directory/IO failure — the
      claim is released or never taken)
7     policy refusal (maintainer task, foreign target, upstream not allow-listed,
      a queue this machine may not claim: execution_owner is not "local")
===== ==========================================================================
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from upstream_sync import CONTRACT_VERSION, contracts, report, runtime, taskgen
from upstream_sync.config import Config, load_config
from upstream_sync.errors import (
    EXIT_OK,
    EXIT_STATE,
    ContractError,
    PolicyError,
    StateError,
    UpstreamSyncError,
    UsageError,
)
from upstream_sync.ledger import (
    DEFAULT_LEASE_SECONDS,
    OSFileLock,
    RemoteLedger,
    payload_digest,
    validate_lease_seconds,
)

PROG = "consumer"
#: Directory (next to the configuration file) that holds the claim store by default.
STORE_DIRECTORY = ".local-consumer"
STORE_FILENAME = "claims.sqlite"
#: Where the two hand-off artefacts are written by default.
HANDOFF_DIRECTORY = "handoff"
#: ``state.schema.json`` only accepts ``cloud``/``local``; a local consumer is ``local``.
EXECUTOR = "local"

_CLAIM_COLUMNS = "task_id, state, executor, lease_until, revision, snapshot"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    task_id     TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    executor    TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    snapshot    TEXT NOT NULL
)
"""


# --------------------------------------------------------------------------
# claim store
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Claim:
    """One row of the claim store (the snapshot is the hand-off artefact, kept as JSON text)."""

    task_id: str
    state: str
    executor: str
    lease_until: str
    revision: int
    snapshot: Mapping[str, Any]

    @property
    def lease_instant(self) -> float:
        """``lease_until`` as epoch seconds (the format is the contract's ``date-time``)."""
        return _parse_instant(self.lease_until)


@dataclass(frozen=True, slots=True)
class ClaimOutcome:
    """What a successful claim did (``took_over`` never hides a takeover)."""

    claim: Claim
    took_over: bool = False
    previous: Claim | None = None


class ClaimRefused(StateError):
    """The claim cannot be made safely (live lease, unproven liveness, wrong owner)."""


#: A liveness hook: ``True`` only when the previous owner is *proven* gone.
LivenessCheck = Callable[[Claim], bool]


def owner_liveness_unknown(previous: Claim) -> bool:
    """Default hook: a local example can never prove another process is dead.

    ``PROTOCOL.md`` §Claim 与证据 requires the expired lease's owner to be checked before
    recovery.  Returning ``False`` fails closed: the operator has to prove it (or pass
    ``--take-over-expired`` after checking by hand).
    """
    del previous
    return False


def owner_gone_asserted(previous: Claim) -> bool:
    """Hook for ``--take-over-expired``: the operator confirms the previous owner is gone."""
    del previous
    return True


class ClaimStore:
    """One SQLite file, one row per task id, one OS lock for the whole store.

    ``BEGIN IMMEDIATE`` makes the read-decide-write block atomic against another SQLite
    connection, and :class:`~upstream_sync.ledger.OSFileLock` makes it atomic against another
    *process* (and is released by the OS when a consumer crashes, so a killed run cannot wedge
    the queue).  The row is keyed by ``task_id``, not by executor: switching ``--executor``
    therefore cannot produce a second claim.
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._lock = OSFileLock(self._path.with_name(self._path.name + ".lock"))
        self._clock = clock

    @property
    def path(self) -> Path:
        return self._path

    def now(self) -> float:
        return float(self._clock())

    # -- read-only --------------------------------------------------------
    def peek(self, task_id: str) -> Claim | None:
        """The recorded claim for ``task_id`` or ``None`` (creates nothing)."""
        if not self._path.is_file():
            return None
        connection = sqlite3.connect(f"{self._path.resolve().as_uri()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE task_id = ?", (task_id,)
            ).fetchone()
        except sqlite3.Error as exc:  # a file that is not a claim store is state corruption
            raise StateError("the claim store cannot be read", detail=f"{self._path}: {exc}") from exc
        finally:
            connection.close()
        return None if row is None else _row_to_claim(row)

    # -- mutation ---------------------------------------------------------
    def claim(
        self,
        task_id: str,
        *,
        executor: str,
        lease_seconds: float,
        snapshot_for: Callable[[int, str], Mapping[str, Any]],
        liveness: LivenessCheck = owner_liveness_unknown,
    ) -> ClaimOutcome:
        """Claim ``task_id`` or fail; the snapshot is validated before anything is written.

        The store's parent directory is created *before* the OS lock is taken: the lock is a
        sidecar file next to the store, so a fresh ``--store <dir>/claims.sqlite`` (the
        documented default ``<config dir>/.local-consumer/claims.sqlite`` included) must be able
        to open its lock.  A filesystem failure is reported as a state error (exit 6), never as
        a traceback.
        """
        self._prepare_directory()
        if not self._acquire_lock():
            raise ClaimRefused(
                "another consumer holds the claim store",
                detail=f"{self._path}: the OS lock is held; a second consumer must fail, not wait",
            )
        try:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE task_id = ?", (task_id,)
                ).fetchone()
                previous = None if row is None else _row_to_claim(row)
                now = self.now()
                if previous is None:
                    revision = 1
                    took_over = False
                else:
                    _require_expired(previous, now)
                    # A released claim belongs to nobody: the owner gave it up explicitly, so it
                    # can be claimed again without a liveness proof.  An *expired* claim still
                    # needs one, because nobody proved the previous owner is gone.
                    released = previous.state == "RELEASED"
                    if not released and liveness(previous) is not True:
                        raise ClaimRefused(
                            "the expired claim cannot be taken over: the previous owner's "
                            "liveness is unproven",
                            detail=(
                                f"{task_id} was claimed by {previous.executor!r} until "
                                f"{previous.lease_until}; prove it is gone (or pass "
                                "--take-over-expired after checking by hand)"
                            ),
                        )
                    revision = previous.revision + 1
                    took_over = not released
                lease_until = _format_instant(now + lease_seconds)
                snapshot = dict(snapshot_for(revision, lease_until))
                contracts.validate(snapshot, "state")
                payload = contracts.dumps_canonical(snapshot)
                if previous is None:
                    connection.execute(
                        "INSERT INTO claims (task_id, state, executor, lease_until, revision, snapshot) "
                        "VALUES (?, 'CLAIMED', ?, ?, ?, ?)",
                        (task_id, executor, lease_until, revision, payload),
                    )
                else:
                    connection.execute(
                        "UPDATE claims SET state = 'CLAIMED', executor = ?, lease_until = ?, "
                        "revision = ?, snapshot = ? WHERE task_id = ?",
                        (executor, lease_until, revision, payload, task_id),
                    )
                connection.commit()
                written = connection.execute(
                    f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE task_id = ?", (task_id,)
                ).fetchone()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()
            assert written is not None
            return ClaimOutcome(claim=_row_to_claim(written), took_over=took_over, previous=previous)
        finally:
            self._lock.release()

    def release(self, task_id: str, *, executor: str) -> Claim:
        """Release a live claim (the owner only); the task becomes claimable again."""
        if not self._path.is_file():
            raise ClaimRefused("there is no claim to release", detail=f"{self._path} does not exist")
        if not self._acquire_lock():
            raise ClaimRefused(
                "another consumer holds the claim store",
                detail=f"{self._path}: the OS lock is held; a second consumer must fail, not wait",
            )
        try:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE task_id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise ClaimRefused("there is no claim to release", detail=task_id)
                current = _row_to_claim(row)
                if current.state != "CLAIMED":
                    raise ClaimRefused("the claim is not live", detail=f"{task_id} is {current.state!r}")
                if current.executor != executor:
                    raise ClaimRefused(
                        "the claim belongs to another executor",
                        detail=f"{task_id} is claimed by {current.executor!r}, not {executor!r}",
                    )
                revision = current.revision + 1
                snapshot = _released_snapshot(current.snapshot, revision, _format_instant(self.now()))
                contracts.validate(snapshot, "state")
                connection.execute(
                    "UPDATE claims SET state = 'RELEASED', revision = ?, lease_until = ?, "
                    "snapshot = ? WHERE task_id = ?",
                    (revision, snapshot["lease_until"], contracts.dumps_canonical(snapshot), task_id),
                )
                connection.commit()
                released = connection.execute(
                    f"SELECT {_CLAIM_COLUMNS} FROM claims WHERE task_id = ?", (task_id,)
                ).fetchone()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()
            assert released is not None
            return _row_to_claim(released)
        finally:
            self._lock.release()

    # -- plumbing ---------------------------------------------------------
    def _prepare_directory(self) -> None:
        """Create the store's parent directory before the sidecar lock file is opened.

        ``OSFileLock`` opens ``<store>.lock`` and creates it when missing; on a fresh machine the
        parent does not exist yet, so creating it here is what makes the first claim succeed on
        the documented default path ``<config dir>/.local-consumer/claims.sqlite``.
        """
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StateError(
                "the claim store directory cannot be created",
                detail=f"{self._path.parent}: {exc}",
            ) from exc

    def _acquire_lock(self) -> bool:
        """Take the store's exclusive OS lock, mapping a filesystem failure to a state error."""
        try:
            return bool(self._lock.acquire())
        except OSError as exc:
            raise StateError(
                "the claim store lock cannot be opened",
                detail=f"{self._lock.path}: {exc}",
            ) from exc

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._path), isolation_level=None, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute(_SCHEMA)
        return connection


def _row_to_claim(row: sqlite3.Row) -> Claim:
    try:
        snapshot = json.loads(str(row["snapshot"]))
    except (TypeError, ValueError) as exc:  # pragma: no cover - writer controls the column
        raise StateError("the stored hand-off snapshot is not JSON", detail=str(exc)) from exc
    return Claim(
        task_id=str(row["task_id"]),
        state=str(row["state"]),
        executor=str(row["executor"]),
        lease_until=str(row["lease_until"]),
        revision=int(row["revision"]),
        snapshot=snapshot if isinstance(snapshot, dict) else {},
    )


def _require_expired(claim: Claim, now: float) -> None:
    """Refuse a second claim while the lease is live."""
    if claim.lease_instant > now:
        raise ClaimRefused(
            "the task is already claimed and the lease is live",
            detail=(
                f"{claim.task_id} is claimed by {claim.executor!r} until {claim.lease_until} "
                f"(revision {claim.revision}); a second claim is refused"
            ),
        )


def _parse_instant(value: str) -> float:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError as exc:
        raise StateError("a stored lease timestamp is not an RFC 3339 UTC instant", detail=value) from exc


def _format_instant(epoch_seconds: float) -> str:
    moment = datetime.fromtimestamp(epoch_seconds, UTC).replace(microsecond=0)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# task verification
# --------------------------------------------------------------------------
def parse_tasks(text: str) -> list[dict[str, Any]]:
    """Parse the JSONL export strictly: one validated task payload per line.

    Every line goes through the authorities: :func:`contracts.loads_strict` (duplicate keys,
    NaN, 64 KiB limit), :func:`contracts.validate` (``task.schema.json``) and
    :func:`contracts.verify_task_identity` (the id is recomputed from the payload).  A blank
    line, a duplicate ``task_id`` or any malformed line is an error — never a silent skip.
    """
    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # a single trailing newline terminates the last line
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            raise ContractError("the export contains a blank line", detail=f"line {number}")
        payload = contracts.loads_strict(line)
        if not isinstance(payload, dict):
            raise ContractError("a task line must be a JSON object", detail=f"line {number}")
        source = payload.get("source")
        if source == taskgen.SOURCE_MAINTAINER:
            raise PolicyError(
                "refusing a maintainer task",
                detail=(
                    f"line {number}: a maintainer task id can only be verified with a trusted "
                    "key, which this example does not have"
                ),
            )
        if source != taskgen.SOURCE_UPSTREAM:
            raise ContractError("unknown task source", detail=f"line {number}: {source!r}")
        contracts.validate(payload, "task")
        contracts.verify_task_identity(payload)
        task_id = str(payload["task_id"])
        if task_id in seen:
            raise ContractError("duplicate task_id in the export", detail=f"line {number}: {task_id}")
        seen.add(task_id)
        tasks.append(payload)
    return tasks


def verify_task(
    payload: Mapping[str, Any],
    config: Config,
    ledger: Any | None,
) -> Any:
    """Check the target, the upstream allow-list and the trusted ledger; return its intent.

    The export is only a convenience: a consumer must not trust the pipe.  The ledger is the
    authority on *what was recorded* (payload digest, event, issue number, verification), and
    the configuration is the authority on *what may be consumed* (target and allow-listed
    upstreams).
    """
    task_id = str(payload["task_id"])
    if payload.get("repository") != config.repository:
        raise PolicyError(
            "refusing a task for another repository",
            detail=(
                f"{task_id}: payload targets {payload.get('repository')!r}, "
                f"config targets {config.repository!r}"
            ),
        )
    upstream = payload.get("upstream")
    if not isinstance(upstream, Mapping):
        raise PolicyError("refusing a task without an upstream block", detail=task_id)
    allowlisted = {item.repository for item in config.upstreams}
    if upstream.get("repository") not in allowlisted:
        raise PolicyError(
            "refusing a task whose upstream is not allow-listed",
            detail=f"{task_id}: {upstream.get('repository')!r} not in {sorted(allowlisted)}",
        )
    if ledger is None:
        raise StateError(
            "the trusted ledger is missing, so the task cannot be verified",
            detail=(
                f"{task_id}: this consumer verifies the configured ledger; a fresh machine has no "
                "local ledger file and a remote ledger needs read access to the target"
            ),
        )
    intent = ledger.get_intent(task_id)
    if intent is None:
        raise StateError(
            "the trusted ledger does not know this task",
            detail=f"{task_id}: no intent is recorded, so the export cannot be trusted",
        )
    if intent.state != "verified":
        raise StateError(
            "the trusted ledger has not verified this task's issue",
            detail=f"{task_id}: intent state is {intent.state!r}",
        )
    if ledger.find_task(task_id) is None:
        raise StateError(
            "the trusted ledger has no disposition record for this task",
            detail=f"{task_id}: only a recorded task may be handed off",
        )
    digest = payload_digest(payload)
    if digest != intent.payload_digest:
        raise StateError(
            "the exported payload does not match the trusted ledger",
            detail=f"{task_id}: the payload was modified after it was recorded",
        )
    if (intent.repo, intent.ref) != (upstream.get("repository"), upstream.get("ref")):
        raise StateError(
            "the exported task disagrees with the recorded stream",
            detail=f"{task_id}: the ledger recorded {intent.repo} {intent.ref}",
        )
    if intent.issue_number is None:
        raise StateError(
            "the trusted ledger does not record the task's issue number",
            detail=f"{task_id}: a hand-off snapshot needs it",
        )
    return intent


def build_handoff_snapshot(
    payload: Mapping[str, Any],
    *,
    repository: str,
    issue_number: int,
    executor: str,
    lease_until: str,
    revision: int,
    round_number: int = 0,
    attempt: int = 1,
) -> dict[str, Any]:
    """The ``state.schema.json`` hand-off snapshot for one claimed task.

    ``base_sha`` is the upstream ``to_sha`` (the range head for a commit range; for a release,
    security or history-reset event it is the contract's *derived* anchor, which the executor
    must never fetch or resolve as a real commit).  ``head_sha``/``pr_number`` are ``null``
    because nothing has been implemented yet; ``next_eligible_at`` is the lease expiry.
    """
    upstream = payload.get("upstream")
    if not isinstance(upstream, Mapping):
        raise ContractError("a hand-off snapshot needs an upstream task", detail=str(payload["task_id"]))
    return {
        "schema_version": CONTRACT_VERSION,
        "task_id": payload["task_id"],
        "repository": repository,
        "issue_number": issue_number,
        "state": "CLAIMED",
        "revision": revision,
        "executor": EXECUTOR,
        "lease_owner": executor,
        "lease_until": lease_until,
        "base_sha": upstream["to_sha"],
        "head_sha": None,
        "round": round_number,
        "attempt": attempt,
        "next_eligible_at": lease_until,
        "reason": "",
        "pr_number": None,
    }


def _released_snapshot(previous: Mapping[str, Any], revision: int, now: str) -> dict[str, Any]:
    """The snapshot of a released claim: the task is READY for any executor again."""
    snapshot = dict(previous)
    snapshot["state"] = "READY"
    snapshot["revision"] = revision
    snapshot["lease_until"] = now
    snapshot["next_eligible_at"] = now
    return snapshot


# --------------------------------------------------------------------------
# hand-off
# --------------------------------------------------------------------------
def prepare_handoff_directory(directory: str | Path) -> Path:
    """Create the hand-off directory (and its parents) *before* a claim is taken.

    A hand-off that cannot be written must not leave a live claim behind, so this runs before
    ``ClaimStore.claim``: if the path exists as a regular file, a parent cannot be created or
    the directory is not a directory, the command fails with ``StateError`` (exit 6) naming the
    path and **nothing is claimed**.  The error text carries only the path and the operating
    system's error class (never its localized message): no payload, token or ledger content.
    """
    target = Path(directory)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(
            "the hand-off directory cannot be created",
            detail=f"{target}: {type(exc).__name__}",
        ) from exc
    if not target.is_dir():
        raise StateError("the hand-off directory is not a directory", detail=str(target))
    return target


def write_handoff(
    directory: str | Path, payload: Mapping[str, Any], snapshot: Mapping[str, Any]
) -> tuple[Path, Path]:
    """Write the two public artefacts next to each other and prove the payload round-trips.

    Every filesystem failure becomes a ``StateError`` (exit 6) naming the path, and a partial
    write is cleaned up before raising, so a failed hand-off never leaves half a pair behind.
    The caller (``_consume``) releases the claim it just took, because a claim without its
    artefacts is exactly the broken state this function must not create.
    """
    target = prepare_handoff_directory(directory)
    task_id = str(payload["task_id"])
    task_path = target / f"{task_id}.task.json"
    state_path = target / f"{task_id}.state.json"
    task_text = contracts.dumps_canonical(payload)
    if contracts.loads_strict(task_text) != dict(payload):  # pragma: no cover - canonical JSON
        raise ContractError("the task payload does not round-trip", detail=task_id)
    written: list[Path] = []
    try:
        for path, text in (
            (task_path, task_text),
            (state_path, contracts.dumps_canonical(snapshot)),
        ):
            path.write_text(text + "\n", encoding="utf-8")
            written.append(path)
    except OSError as exc:
        for path in written:
            with contextlib.suppress(OSError):
                path.unlink()
        raise StateError(
            "the hand-off artefacts cannot be written",
            detail=f"{target}: {type(exc).__name__}",
        ) from exc
    return task_path, state_path


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Verify exported upstream-sync tasks, claim them in a local SQLite store and write "
            "the contract task + state snapshot an executor consumes. It never executes a model, "
            "a shell or upstream code."
        ),
        epilog=("Exit codes: 0 ok, 2 usage/config, 3 contract, 6 state/claim refusal, 7 policy refusal."),
    )
    parser.add_argument(
        "--config",
        required=True,
        metavar="PATH",
        help="the upstream-sync TOML configuration (target repository + allow-listed upstreams)",
    )
    parser.add_argument(
        "--store",
        default=None,
        metavar="PATH",
        help=f"claim store file (default: <config dir>/{STORE_DIRECTORY}/{STORE_FILENAME})",
    )
    parser.add_argument(
        "--executor",
        default="local-1",
        metavar="NAME",
        help="lease owner name recorded in the claim and the hand-off snapshot (default: local-1)",
    )
    parser.add_argument(
        "--lease-seconds",
        default=float(DEFAULT_LEASE_SECONDS),
        type=float,
        metavar="SECONDS",
        help=f"claim lease length, 0 < s <= 86400 (default: {DEFAULT_LEASE_SECONDS})",
    )
    parser.add_argument(
        "--handoff-dir",
        default=None,
        metavar="PATH",
        help=f"where the task + snapshot artefacts are written (default: <config dir>/{HANDOFF_DIRECTORY})",
    )
    parser.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="override the local ledger path used to verify the tasks (state_mode = local only)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="verify and report what would be claimed; write no claim, no file",
    )
    parser.add_argument(
        "--release",
        default=None,
        metavar="TASK_ID",
        help="release a live claim of this task id (owner only) instead of consuming stdin",
    )
    parser.add_argument(
        "--take-over-expired",
        action="store_true",
        help=(
            "allow taking over an expired claim; pass it only after you verified the previous "
            "executor is gone (execution_owner is single per repository)"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(_run(args))
    except UpstreamSyncError as exc:
        print(f"{PROG}: {exc.kind}: {exc.message}", file=sys.stderr)
        if exc.detail:
            print(f"  detail: {exc.detail}", file=sys.stderr)
        return int(exc.exit_code)
    except sqlite3.Error as exc:
        # An unreadable/locked claim store is a state failure, never a traceback.
        print(f"{PROG}: state: the claim store failed: {exc}", file=sys.stderr)
        return EXIT_STATE


def _run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    lease_seconds = _lease_seconds(args.lease_seconds)
    executor = _executor_name(args.executor)
    store_path = _store_path(config, args.store)
    store = ClaimStore(store_path)
    _require_local_deployment(config)
    if args.release is not None:
        released = store.release(args.release, executor=executor)
        print(
            f"released  {released.task_id}  state={released.state} revision={released.revision} "
            f"executor={released.executor}"
        )
        return EXIT_OK
    ledger = _open_ledger(config, args.state)
    try:
        tasks = parse_tasks(sys.stdin.read())
        # An empty queue from a ledger that was never initialised is not "nothing left to do";
        # the consumer cannot tell the two apart, so it refuses before verifying anything.
        _require_initialised_ledger(ledger)
        if not tasks:
            print(
                f"{PROG}: no tasks on stdin (pipe `upstream-sync export --format jsonl`)",
                file=sys.stderr,
            )
            return EXIT_OK
        # Verification is one pass over the whole batch: a task that fails it aborts the run
        # before any claim is attempted.
        intents = {str(payload["task_id"]): verify_task(payload, config, ledger) for payload in tasks}
        handoff_dir = _handoff_dir(config, args.handoff_dir)
        dry_run = bool(args.dry_run)
        if dry_run:
            # ``--dry-run`` writes no claim, so it makes no claim-time network call: it is a
            # claim-store preview and says so (see ``_consume``).
            standing: dict[str, report.IssueStanding] = {}
        else:
            config, standing = _recheck_before_claim(config, tasks, ledger, handoff_dir)
        for payload in tasks:
            _consume(
                payload,
                intent=intents[str(payload["task_id"])],
                standing=standing.get(str(payload["task_id"])),
                config=config,
                store=store,
                executor=executor,
                lease_seconds=lease_seconds,
                handoff_dir=handoff_dir,
                dry_run=dry_run,
                liveness=owner_gone_asserted if args.take_over_expired else owner_liveness_unknown,
            )
    finally:
        if ledger is not None:
            ledger.close()
    return EXIT_OK


def _recheck_before_claim(
    config: Config,
    payloads: Sequence[Mapping[str, Any]],
    ledger: Any | None,
    handoff_dir: str,
) -> tuple[Config, dict[str, report.IssueStanding]]:
    """Re-read the authorization and the issues immediately before the batch's first claim.

    Four things happen here, in this order, and nothing is claimed if any of them fails:

    1. the configuration file is **reloaded from disk**, so an ``execution_owner`` change made
       while the consumer was running is honoured (an export is never an authorization);
    2. :func:`_require_local_deployment` is re-run on that reloaded configuration, so a revoked
       queue is refused with the existing policy error (exit ``7``) before GitHub is contacted;
    3. the hand-off directory is proven usable, so a locally broken path (exit ``6``) is
       diagnosed without needing a token or a network call;
    4. one :func:`~upstream_sync.report.issue_standing` call walks the target's issues once for
       the whole batch with the product's own client (``runtime.build_client``).  A transport,
       HTTP, authentication or state failure propagates unchanged (exit ``4``/``5``/``6``) and
       the caller has not claimed anything yet: the failure claims nothing for the whole batch.

    The reloaded configuration is returned so the claims use the same authorization that was just
    evaluated.  The ledger handle opened at startup is **not** reopened (a ``state_mode`` change
    applies to the next run); ``state_mode`` is not an authorization, so it cannot revoke a claim.
    """
    reloaded = _reload_config(config)
    _require_local_deployment(reloaded)
    prepare_handoff_directory(handoff_dir)
    standing = report.issue_standing(
        reloaded,
        [str(payload["task_id"]) for payload in payloads],
        ledger,
        runtime.build_client(),
    )
    return reloaded, standing


def _reload_config(config: Config) -> Config:
    """Read the configuration file again, so the claim-time gates see what is on disk now.

    An unreadable or invalid file is a usage/configuration failure (exit ``2``) and claims
    nothing, which is the fail-closed answer: an authorization that cannot be read is not an
    authorization.
    """
    if config.config_path is None:  # pragma: no cover - ``main`` always loads from --config
        return config
    return load_config(config.config_path)


def _require_initialised_ledger(ledger: Any | None) -> None:
    """Refuse an uninitialised ledger before consuming anything.

    A ledger backend that exposes no ``initialised`` flag is treated as initialised (the flag is
    the ledger layer's own; this example only reads it).
    """
    if getattr(ledger, "initialised", True):
        return
    raise StateError(
        "the ledger is not initialised; an empty export does not mean all tasks were processed",
        detail="initialise or restore the trusted ledger before consuming; nothing was claimed",
    )


def _require_claimable(
    task_id: str,
    *,
    intent: Any,
    standing: report.IssueStanding,
    repository: str,
) -> None:
    """Refuse a task whose recorded issue is not provably claimable *now* (exit ``6``).

    The export proved what the ledger recorded; this proves the tracker has not moved since.
    Every failure is the same user-facing refusal with a specific ``detail`` -- no claim row and
    no hand-off artefact is written for any of them:

    * the record carries no issue number, or it disagrees with the verified intent;
    * the issue is missing from a complete walk (deleted or transferred);
    * the issue is not exactly ``https://github.com/<target>/issues/<number>`` (foreign URL);
    * the issue is not ``open`` (closed -- a closed task is not re-executed);
    * the current body digest differs from the ledger's verified ``body_digest`` (edited);
    * the body no longer parses as an envelope carrying this task id (replaced/maintainer/
      malformed), or the verified intent records no body digest to compare against.
    """
    number = standing.issue_number
    if number is None:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=f"{task_id}: the trusted disposition record carries no issue number",
        )
    if intent.issue_number != number:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: the record points at {repository}#{number} but the verified intent "
                f"recorded #{intent.issue_number}"
            ),
        )
    expected_url = f"https://github.com/{repository}/issues/{number}"
    if not standing.exists:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: {repository}#{number} was not returned by a complete issue walk; "
                "the issue may have been deleted or transferred"
            ),
        )
    if not standing.canonical_url:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: the recorded issue reports {standing.url!r}; expected exactly {expected_url}"
            ),
        )
    if standing.state != "open":
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: {repository}#{number} is {standing.state!r}; only an open issue may "
                "be claimed (a closed task is not re-executed)"
            ),
        )
    recorded_digest = intent.body_digest
    if not isinstance(recorded_digest, str) or not recorded_digest:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: the verified intent records no body digest, so the current issue "
                "body cannot be confirmed"
            ),
        )
    if standing.body_digest != recorded_digest:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: {repository}#{number} body digest "
                f"{str(standing.body_digest)[:12]}… != the ledger's verified "
                f"{recorded_digest[:12]}…; the issue was edited after it was exported"
            ),
        )
    if not standing.carries_task_id:
        raise StateError(
            "the task's issue is no longer claimable",
            detail=(
                f"{task_id}: {repository}#{number} no longer parses as an issue-task envelope "
                "carrying this task id"
            ),
        )


def _consume(
    payload: Mapping[str, Any],
    *,
    intent: Any,
    standing: report.IssueStanding | None,
    config: Config,
    store: ClaimStore,
    executor: str,
    lease_seconds: float,
    handoff_dir: str,
    dry_run: bool,
    liveness: LivenessCheck,
) -> None:
    """(Dry-)claim and hand off one task; print what was done and stop there.

    The caller has already verified the payload against the trusted ledger (one pass over the
    batch) and, unless this is a dry run, has just re-confirmed the issue's standing and the
    execution authorization.  A claim is refused here if that snapshot does not prove the task
    is still claimable.
    """
    task_id = str(payload["task_id"])
    upstream = payload["upstream"]
    print(
        f"task  {task_id}  {config.repository}#{intent.issue_number}  "
        f"{upstream['repository']} {upstream['ref']}  event={upstream['event_id']}"
    )
    print("  verified  contract schema, task identity and the trusted ledger digest match")
    if dry_run:
        print(
            "  standing  not checked: --dry-run takes no claim, so it does not contact GitHub; "
            "a real claim re-reads the issue"
        )
        current = store.peek(task_id)
        if current is None:
            state = "claimable (no claim recorded)"
        elif current.lease_instant > store.now():
            state = f"blocked by a live lease of {current.executor!r} until {current.lease_until}"
        else:
            state = f"expired lease of {current.executor!r} (takeover needs a proven liveness check)"
        print(f"  dry-run   would hand off revision 1: {state}")
        return
    if standing is None:  # pragma: no cover - the batch re-check covers every task id
        raise StateError(
            "the task's issue is no longer claimable",
            detail=f"{task_id}: the claim-time issue check did not cover this task",
        )
    _require_claimable(task_id, intent=intent, standing=standing, repository=config.repository)
    print(
        f"  standing  {config.repository}#{standing.issue_number} is open, canonical and its body "
        "still matches the ledger (checked at claim time)"
    )

    def snapshot_for(revision: int, lease_until: str) -> Mapping[str, Any]:
        return build_handoff_snapshot(
            payload,
            repository=config.repository,
            issue_number=int(intent.issue_number),
            executor=executor,
            lease_until=lease_until,
            revision=revision,
        )

    # The directory is proven usable before the claim is taken: a broken ``--handoff-dir``
    # claims nothing (no lease is left behind and nothing has to be rolled back).
    prepare_handoff_directory(handoff_dir)
    outcome = store.claim(
        task_id,
        executor=executor,
        lease_seconds=lease_seconds,
        snapshot_for=snapshot_for,
        liveness=liveness,
    )
    claim = outcome.claim
    if outcome.took_over and outcome.previous is not None:
        print(
            f"  takeover  expired lease of {outcome.previous.executor!r} "
            f"(previously until {outcome.previous.lease_until}); revision bumped"
        )
    try:
        task_path, state_path = write_handoff(handoff_dir, payload, claim.snapshot)
    except UpstreamSyncError as exc:
        released = _release_failed_handoff(store, claim)
        if released is not None:
            outcome_text = (
                f"the claim was released (state {released.state!r}, revision {released.revision}); "
                "the task is claimable again"
            )
        else:  # pragma: no cover - the store had just accepted the claim
            outcome_text = (
                "the claim could NOT be released; it stays CLAIMED until its lease expires and "
                "must be resolved by hand"
            )
        raise StateError(
            "the claim was not handed off because its hand-off artefacts could not be written",
            detail=f"{task_id}: {exc.message} — {outcome_text}",
        ) from exc
    print(f"  claim     revision {claim.revision} executor {claim.executor} lease until {claim.lease_until}")
    print(f"  hand-off  {task_path}")
    print(f"            {state_path}  (state {claim.snapshot['state']}, base {claim.snapshot['base_sha']})")
    print("  stopped: implementing the task belongs to the operator's executor (not this example)")


def _release_failed_handoff(store: ClaimStore, claim: Claim) -> Claim | None:
    """Roll the claim back when its hand-off artefacts could not be written.

    A claim is only meaningful together with the two artefacts the executor consumes: leaving a
    live lease without them would block the task until the lease expires for no reason.  The
    release is best effort — if the store itself fails, the caller reports that the claim is
    still live instead of claiming a rollback that did not happen.
    """
    try:
        return store.release(claim.task_id, executor=claim.executor)
    except (UpstreamSyncError, OSError, sqlite3.Error):
        return None


def _require_local_deployment(config: Config) -> None:
    """Refuse a queue this machine is not authorized to claim (``PROTOCOL.md`` §Claim 与证据).

    ``scan_owner`` and ``execution_owner`` are **independent roles**: this function is about
    executing only and never consults ``scan_owner``, so a cloud scanner with a local executor
    is a supported topology.  A local consumer may claim **only** when
    ``execution_owner == "local"``:

    * ``execution_owner = "cloud"`` -- the queue belongs to the cloud executor; two executors
      never consume one repository's queue, so this example must not claim from it;
    * ``execution_owner = "disabled"`` -- ``disabled`` is not an authorization to auto-execute:
      nothing may claim the queue until an operator names a local executor.

    The check is made from the configuration this process loads itself, at claim time.  A
    successful ``export`` is never an authorization: ``export`` only proves the task is
    recorded, this gate is what proves the queue may be claimed here.  ``state_mode`` is not an
    authorization either -- local and remote state verify through the same trusted-ledger
    checks (:func:`verify_task`).
    """
    if config.execution_owner == "cloud":
        raise PolicyError(
            "refusing to claim tasks: this queue is owned by the cloud executor",
            detail=(
                f"execution_owner='cloud' (scan_owner={config.scan_owner!r}); two executors never "
                "consume one repository's queue. On this machine only "
                "`upstream-sync status`/`export`/`reconcile` are allowed"
            ),
        )
    if config.execution_owner != "local":
        raise PolicyError(
            "refusing to claim tasks: execution_owner is not 'local' and does not authorize execution",
            detail=(
                f"execution_owner={config.execution_owner!r} (scan_owner={config.scan_owner!r}); "
                "set execution_owner = 'local' to let this machine's consumer claim tasks, "
                "'disabled' means no executor may consume the queue"
            ),
        )


def _open_ledger(config: Config, state_path: str | None) -> Any | None:
    """Open the trusted ledger read-only (``None`` when a local ledger does not exist yet).

    A local ledger is opened read-only, creating nothing.  Remote state is the
    ``upstream-state`` document, opened on the ordinary client: the dedicated
    ``UPSTREAM_SYNC_STATE_TOKEN`` only authorizes *writes* and is deliberately not consulted
    by a read-only consumer.  A missing payload/intent is refused by :func:`verify_task`, so a
    missing document is "the ledger does not know this task", never a silent success.
    """
    if config.state_mode == "remote":
        if state_path is not None:
            raise UsageError(
                "--state is only valid with state_mode = 'local'",
                detail="the remote ledger lives on the upstream-state ref; its location is not configurable",
            )
        return RemoteLedger(runtime.build_client(), config.repository)
    path = Path(state_path) if state_path is not None else runtime.default_local_state_path(config)
    if not path.is_file():
        return None
    return runtime.open_ledger(config, state_path=path, read_only=True)


def _store_path(config: Config, override: str | None) -> Path:
    if override is not None:
        return Path(override)
    base = config.config_path.parent if config.config_path is not None else Path.cwd()
    return Path(base) / STORE_DIRECTORY / STORE_FILENAME


def _handoff_dir(config: Config, override: str | None) -> str:
    """The hand-off directory: next to the configuration unless the operator names one."""
    if override is not None:
        return override
    base = config.config_path.parent if config.config_path is not None else Path.cwd()
    return str(Path(base) / HANDOFF_DIRECTORY)


def _lease_seconds(value: object) -> float:
    """Apply the ledger's own lease rule (``0 < s <= 86400``); a bad value is usage error 2."""
    try:
        return validate_lease_seconds(value)
    except ContractError as exc:
        raise UsageError("--lease-seconds is not a valid lease", detail=exc.message) from exc


def _executor_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise UsageError("--executor must be a non-empty name", detail=repr(value))
    name = value.strip()
    if len(name) > 128:
        raise UsageError("--executor is too long", detail="at most 128 characters")
    return name


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""The storage-agnostic ``Ledger`` protocol and the ordered scan protocol driver (task U05).

This module is the boundary the rest of the system talks to.  It defines

* :class:`Ledger` — the protocol both backends implement (cursor get/put, intent lifecycle,
  disposition records, writer leases, monotonic revision);
* :class:`WriterLeaseHandle` — the eager, fail-fast single-writer lease handle;
* :class:`ScanDriver` — the ordered state machine
  ``begin_scan -> plan -> intent -> create -> verify -> commit_cursor -> record`` with one
  separately callable method per durable step, so a test (or a reviewer) can kill the process
  exactly between two steps and observe the recovery rule.

Recovery table (the one thing this task exists for)
--------------------------------------------------
Ordering invariant from ``docs/architecture.md`` §``ledger/``::

    intent(pending) -> create issue -> verify the body contains the exact task_id -> commit cursor

Each row below is a kill point and the *only* legal action the next run may take.  "Marker"
means an issue (open **or closed**) whose body contains the exact ``task_id``; the ledger is a
cache of what we attempted, the marker search is the authority on what exists.

============================  ==============================================================
durable intent state          next-run behaviour
============================  ==============================================================
absent / ``pending``          no create can have come from this ledger, so search the marker
                              once and otherwise **create**.  This is the safe resume path.
``creating``                  a create *may* have been sent.  Search the marker with bounded
                              eventual-consistency retries.  Found -> adopt.  Not found ->
                              ``abandon_intent`` (durable BLOCKED) and raise
                              :class:`BlockedError`.  Never re-create.
``created``                   we know the issue number: read it back with bounded retries,
                              then fall back to the marker search.  Found -> verify + commit.
                              Not found -> BLOCKED.
``verified``                  the body already matched: re-commit the cursor (idempotent, no
                              revision bump when unchanged) and write the missing record.
                              Never create, never re-verify with a different body digest.
``abandoned``                 terminal BLOCKED: the scan refuses to touch that stream until a
                              human resolves it.  No cursor advance, no retry loop.
============================  ==============================================================

Why ``creating`` is a separate state
    A crash-rerun must find the existing marker instead of blindly resending, and a lost create
    response that cannot be confirmed is BLOCKED rather than retried into a duplicate (see
    ``docs/design.md``).  A single ``pending`` state cannot distinguish
    "died before the POST" from "died after the POST", and guessing wrong duplicates an issue.
    Writing ``creating`` *before* the network call is what makes the two cases distinguishable,
    at the cost of one extra durable write per event.

A create failure is never retried
    When the create callback raises, the driver performs a bounded marker search and then
    either adopts what the remote side actually created or fails closed.  It never calls
    ``create`` twice for the same task id, so "retry" can only ever mean "read back".
    A failure of the *lookup* itself (network flake) propagates instead of blocking: nothing
    was created, the intent stays ``creating``, and the next run re-enters this table.

Re-observed identity with changed content is BLOCKED, never skipped
    ``docs/architecture.md`` (ruling #10) and ``PROTOCOL.md`` §幂等键: an edited release keeps its
    ``release:<id>`` identity, so its task id is unchanged and the ledger must report BLOCKED
    instead of treating the event as handled.  :meth:`ScanDriver.plan` compares the planned
    payload digest with the stored one for *accounted-for* events too — the path
    ``begin_intent`` never reaches — and ``run`` durably abandons the intent with reason
    ``content-changed`` before raising.  That is the only reason allowed to retire a *verified*
    intent (:func:`~upstream_sync.ledger.records.decide_abandon`).  The block records both
    digests, and the only way out is :meth:`Ledger.resolve_block` with ``accept_content=True``:
    it restores ``verified`` (never a create state — the cursor already covers the event, so a
    create state would be skipped and wedge every later advance) and keeps the observed digest
    as the acknowledged content, because the recorded digest is never overwritten.

Executor mode is enforced in two places
    The driver refuses to be constructed against a ledger configured for the other mode
    (:class:`~upstream_sync.ledger.records.ExecutorModeError`), and each backend refuses a
    store that was created for the other mode.  ``local`` and ``cloud`` therefore cannot
    consume the same queue even if a caller wires them up wrongly (one executor mode per
    queue; see ``docs/design.md``).

Everything is injectable
    ``clock``/``sleep`` live on the ledger (``Ledger.now``) and the driver (``sleep`` plus the
    retry bounds), so a test can prove expiry, eventual consistency and retry bounds without
    waiting or flaking.
"""

from __future__ import annotations

import contextlib
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..errors import ContractError
from .records import (
    CONTENT_CHANGED_REASON,
    DEFAULT_LEASE_SECONDS,
    POINT_EVENT_KINDS,
    SCAN_SCOPE,
    BlockedError,
    Claim,
    Cursor,
    ExecutorModeError,
    Intent,
    IntentStateError,
    LeaseFence,
    Record,
    StaleFenceError,
    WriterLease,
    accepts_digest,
    digest_text,
    intent_evidence_problem,
    parse_timestamp,
    payload_digest,
    repo_scope,
    utc_now,
    validate_disposition,
    validate_event_id,
    validate_lease_seconds,
    validate_mode,
    validate_owner,
    validate_ref,
    validate_repo,
    validate_sha,
    validate_stream,
    validate_task_id,
)

#: Default number of read-back attempts used to ride out GitHub's eventual consistency.
DEFAULT_VERIFY_ATTEMPTS = 4
#: Default number of marker-search attempts after an ambiguous create.
DEFAULT_LOOKUP_ATTEMPTS = 4
#: First delay between those attempts, in seconds.  Non-zero on purpose: GitHub's contents API
#: and search are eventually consistent, so four *immediate* reads are not a retry policy at all
#: — they are four chances to see the same stale replica.
DEFAULT_RETRY_DELAY = 0.5
#: Cap for the exponential retry delay (seconds).
DEFAULT_MAX_RETRY_DELAY = 8.0
#: Fraction of the delay that is jittered away, so parallel runners do not sync up.
DEFAULT_RETRY_JITTER = 0.5
#: Default disposition for an event the scan has just opened an issue for.
DEFAULT_DISPOSITION = "deferred"


# --------------------------------------------------------------------------
# lease handle
# --------------------------------------------------------------------------
class WriterLeaseHandle:
    """An already-acquired writer lease (use ``with`` only to guarantee release).

    Acquisition happens eagerly when the ledger's ``acquire_writer`` is called, so a second
    writer fails fast instead of blocking.  Entering the context yields the
    :class:`~upstream_sync.ledger.records.WriterLease` record; exiting releases it.
    """

    __slots__ = ("_ledger", "_lease", "_released")

    def __init__(self, ledger: Ledger, lease: WriterLease) -> None:
        self._ledger = ledger
        self._lease = lease
        self._released = False

    # -- inspection -----------------------------------------------------
    @property
    def lease(self) -> WriterLease:
        """The underlying lease record."""
        return self._lease

    @property
    def scope(self) -> str:
        return self._lease.scope

    @property
    def owner(self) -> str:
        return self._lease.owner

    @property
    def fence(self) -> str:
        return self._lease.fence

    @property
    def epoch(self) -> int:
        return self._lease.epoch

    @property
    def expires_at(self) -> str:
        return self._lease.expires_at

    @property
    def took_over(self) -> bool:
        """Whether this acquisition reclaimed an expired lease (never invisible)."""
        return self._lease.took_over

    @property
    def previous_owner(self) -> str | None:
        return self._lease.previous_owner

    @property
    def released(self) -> bool:
        return self._released

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"WriterLeaseHandle(scope={self.scope!r}, owner={self.owner!r}, "
            f"took_over={self.took_over}, released={self._released})"
        )

    # -- lifecycle ------------------------------------------------------
    def renew(self, lease_seconds: int | float) -> WriterLease:
        """Heartbeat: extend this lease without changing its fence or epoch."""
        self._lease = self._ledger.renew_writer(self, lease_seconds=lease_seconds)
        return self._lease

    def release(self) -> bool:
        """Release the lease.  Idempotent; returns whether this call released it."""
        if self._released:
            return False
        released = self._ledger.release_writer(self)
        self._released = True
        return released

    def __enter__(self) -> WriterLease:
        return self._lease

    def __exit__(self, *exc_info: object) -> None:
        self.release()


# --------------------------------------------------------------------------
# the protocol
# --------------------------------------------------------------------------
class Ledger(ABC):
    """Durable progress state: cursors, intents, dispositions and writer leases.

    Implementations must make every mutating call atomic on its own (one SQLite transaction or
    one CAS write) and must bump :attr:`revision` exactly once per accepted mutation.  An
    idempotent replay must not bump it.  Payloads are opaque JSON objects; the ledger never
    interprets them.
    """

    #: Short implementation name used in error messages and reports.
    name: str = "ledger"

    # -- introspection ---------------------------------------------------
    @property
    @abstractmethod
    def executor_mode(self) -> str:
        """``local`` or ``cloud``; the mode this store was created for."""

    @property
    @abstractmethod
    def revision(self) -> int:
        """Monotone counter of accepted durable mutations."""

    @property
    @abstractmethod
    def initialised(self) -> bool:
        """Whether a persisted ledger exists, as of the latest read.

        ``False`` is "not initialised": there is no local ledger file or no remote
        ``upstream-state`` document.  Both projections read it (``status`` reports
        ``not-initialised``, ``export`` warns on stderr) because an empty projection of a
        ledger that was never created must never be consumed as "every task was processed".

        A remote implementation refreshes the answer on every document read; a local writer
        open that creates the file counts as initialised.  A **read failure** raises (exit
        `4`/`5`/`6`) and is never answered as ``False``: an unreadable ledger is not an
        absence of state.
        """

    @abstractmethod
    def now(self) -> float:
        """Current time from the ledger's injectable clock (epoch seconds)."""

    # -- cursors ---------------------------------------------------------
    @abstractmethod
    def get_cursor(self, repo: str, ref: str, stream: str) -> Cursor | None:
        """Current cursor for ``(repo, ref, stream)`` or ``None``."""

    @abstractmethod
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
        """Advance a cursor; refuses regressions and unconfirmed events."""

    # -- intents ---------------------------------------------------------
    @abstractmethod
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
        """Record ``pending`` for ``task_id`` (idempotent on the task id and its digest)."""

    @abstractmethod
    def get_intent(self, task_id: str) -> Intent | None:
        """Look up one intent."""

    @abstractmethod
    def mark_intent_creating(
        self,
        task_id: str,
        *,
        attempt: int = 1,
        fence: LeaseFence | None = None,
    ) -> Claim:
        """Claim the create step: ``pending -> creating``, before the network call.

        Returns a :class:`~upstream_sync.ledger.records.Claim` whose ``applied`` flag says
        whether *this* call performed the transition.  ``applied=False`` must be read as "a
        create attempt may already exist" (adopt the marker or block), never as success.

        ``fence`` (the caller's writer lease) makes the claim exclusive: a writer whose lease
        was taken over is refused with
        :class:`~upstream_sync.ledger.records.StaleFenceError`.
        """

    @abstractmethod
    def mark_intent_created(self, task_id: str, issue_number: int, issue_url: str | None = None) -> Intent:
        """Record the issue the create call (or the marker search) produced."""

    @abstractmethod
    def mark_intent_verified(self, task_id: str, verified_at: str, body_digest: str) -> Intent:
        """Record that the issue body was read back and contained the exact task id."""

    @abstractmethod
    def abandon_intent(
        self,
        task_id: str,
        reason: str,
        *,
        detail: str | None = None,
        observed_digest: str | None = None,
    ) -> Intent:
        """Mark the intent BLOCKED (terminal; the first reason wins).

        ``reason`` is a :data:`~upstream_sync.ledger.records.BLOCK_REASONS` member and is the
        only thing published; ``detail`` is human-readable and stays in the local store.
        ``observed_digest`` is the digest of the content that triggered a ``content-changed``
        block (mandatory for that reason), so an operator can acknowledge it later.
        """

    @abstractmethod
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
        """Explicitly un-block a BLOCKED intent, restoring the state that matches what is known.

        This is the only way out of BLOCKED.  It requires a named ``operator`` and a short
        ``note``, appends an audit record and restores the intent to:

        * ``created`` with the known issue number (recorded on the intent, or ``evidence`` —
          the number the operator verified by hand).  The next scan re-reads that issue with
          bounded retries before it searches for the marker, so a lagging *search* can no longer
          turn a known issue into a second one.
        * ``creating`` when no number is known: the next scan performs a bounded marker search
          and BLOCKS when the marker never appears.  It does not create.
        * ``pending`` only when the operator explicitly passes ``allow_retry=True`` ("I checked:
          no issue exists, try once more").  Even that path searches with the full retry budget
          (and reads a recorded number back) before it POSTs.

        A ``content-changed`` block is resolved with ``accept_content=True``, meaning *"the
        observed content is acknowledged; resume the normal recovery path of the pre-block
        state"*.  The restored state is the state the block was booked from
        (:attr:`~upstream_sync.ledger.records.Intent.blocked_from_state`):

        ======================  ===========================================================
        block origin            what the next run does
        ======================  ===========================================================
        ``pending``             marker search, create, verify, commit — exactly one issue
        ``creating``            bounded marker search; absent stays durable BLOCKED
        ``created``             read back by number, verify, commit, record
        ``verified``            commit the cursor and write the missing record
        ======================  ===========================================================

        ``verified`` is never fabricated: restoring it is refused unless the block genuinely
        came from ``verified``.  A block that does not record its origin (a document or store
        written before origins were recorded) therefore **cannot be resolved automatically** —
        the ledger refuses rather than guessing, and the caller has to rebuild the state by
        reconciling the task id against the issue tracker, or delete the pre-release ledger
        state and let the next scan re-plan the event.  The recorded payload digest is
        never overwritten; the observed digest is added to the accepted set, so the caller may
        offer either content and a *third* version still conflicts.  Passing ``accept_content``
        for any other block, or omitting it for ``content-changed``, is refused.

        Who may call this is an authorization decision the caller owns: the ledger binds the
        operator name into the audit trail but cannot authenticate it, so the CLI must gate the
        command.  In cloud mode the human ``note`` is validated and then discarded (the state
        ref is public); the local store keeps it.
        """

    @abstractmethod
    def resolutions(self, task_id: str) -> list[dict[str, Any]]:
        """Audit trail of explicit BLOCKED resolutions for one task, oldest first.

        Each entry has ``operator``, ``note`` (``None`` in the remote backend: the note is not
        published), ``evidence`` (issue number or ``None``), ``reason`` (the block reason that
        was resolved) and ``resolved_at``.
        """

    @abstractmethod
    def pending_intents(
        self,
        repo: str | None = None,
        older_than: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        """Intents that still need work (including verified ones with no disposition yet)."""

    @abstractmethod
    def blocked_intents(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        """Abandoned (BLOCKED) intents that a human still has to resolve."""

    # -- dispositions ----------------------------------------------------
    @abstractmethod
    def record_disposition(
        self,
        task_id: str,
        disposition: str,
        *,
        evidence: Mapping[str, Any] | None = None,
        allow_override: bool = False,
    ) -> Record:
        """Record (or idempotently replay) the disposition of one task."""

    @abstractmethod
    def find_task(self, task_id: str) -> Record | None:
        """The disposition record of one task, or ``None``."""

    @abstractmethod
    def list_records(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
        disposition: str | None = None,
        limit: int | None = None,
    ) -> list[Record]:
        """Disposition records, deterministically ordered."""

    # -- writer lease ----------------------------------------------------
    @abstractmethod
    def acquire_writer(self, scope: str, owner: str, *, lease_seconds: int | float) -> WriterLeaseHandle:
        """Take the single-writer lease for ``scope`` or fail fast."""

    @abstractmethod
    def release_writer(self, handle: WriterLeaseHandle) -> bool:
        """Release a lease if (and only if) this handle still owns it."""

    @abstractmethod
    def renew_writer(self, handle: WriterLeaseHandle, *, lease_seconds: int | float) -> WriterLease:
        """Heartbeat: extend a still-held lease without changing its fence or epoch.

        A scan that outlives its TTL must renew, otherwise a slow run looks dead.  A lease that
        was taken over cannot be renewed (:class:`StaleFenceError`).
        """

    # -- lifecycle -------------------------------------------------------
    def close(self) -> None:
        """Release resources.  Safe to call more than once."""
        return None

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# --------------------------------------------------------------------------
# scan inputs and outputs
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class EventPlan:
    """One upstream event the caller wants the ledger to account for.

    The caller owns discovery (``history.py``/``taskgen.py``); the ledger owns accounting.
    ``cursor_sha`` is the upstream commit the cursor advances to once this event is fully
    handled; it may be empty for event-only streams (``releases``, ``security``).
    """

    event_id: str
    task_id: str
    payload: Mapping[str, Any] | None = None
    cursor_sha: str = ""


@dataclass(frozen=True, slots=True)
class PlannedEvent:
    """An event that still needs work, with the ledger-assigned sequence position."""

    repo: str
    ref: str
    stream: str
    event_id: str
    task_id: str
    payload: Mapping[str, Any] | None
    payload_digest: str
    position: int
    cursor_sha: str
    target_cursor: Cursor


@dataclass(frozen=True, slots=True)
class ContentConflict:
    """A re-observed event whose identity is unchanged but whose payload is not.

    ``docs/architecture.md`` (ruling #10) and ``PROTOCOL.md`` §幂等键: the task id stays the
    same, so the ledger must report BLOCKED — never quietly treat the event as already handled
    and never overwrite the recorded digest.
    """

    task_id: str
    event_id: str
    stored_digest: str
    offered_digest: str


@dataclass(frozen=True, slots=True)
class ScanPlan:
    """Result of :meth:`ScanDriver.plan`."""

    repo: str
    ref: str
    stream: str
    events: tuple[PlannedEvent, ...]
    skipped: tuple[str, ...]
    cursor: Cursor | None
    conflicts: tuple[ContentConflict, ...] = ()

    @property
    def pending_task_ids(self) -> tuple[str, ...]:
        return tuple(event.task_id for event in self.events)


@dataclass(frozen=True, slots=True)
class IssueSnapshot:
    """What the driver needs to know about an issue (state matters only for reporting)."""

    number: int
    body: str = ""
    state: str = ""
    url: str | None = None


@dataclass(frozen=True, slots=True)
class CreatedIssue:
    """What the create callback reports back.

    ``body`` is optional: when the caller returns the body it was submitted with, the driver
    cross-checks it immediately instead of waiting for a read-back.  ``None`` means "not
    returned by the API" and the driver reads the issue back instead.
    """

    number: int
    url: str | None = None
    body: str | None = None


class ScanBackend(Protocol):
    """The three remote operations the driver needs (implemented by ``issue_writer``).

    ``find_task_issue`` must search **all** issue states, closed included, and must match the
    exact task id in the body (``PROTOCOL.md`` §幂等键).  Any of these may raise; the driver
    distinguishes "raised" (unknown outcome -> read back / BLOCKED) from "returned None"
    (definitely absent).
    """

    def find_task_issue(self, task_id: str) -> IssueSnapshot | None:
        """Return the issue whose body carries ``task_id``, open or closed, or ``None``."""

    def create_task_issue(self, event: PlannedEvent) -> CreatedIssue:
        """Create the issue for ``event`` (the only side effect in the whole flow)."""

    def read_issue(self, number: int) -> IssueSnapshot | None:
        """Read one issue back by number, or ``None`` when it is not visible yet."""


@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """What one ordered scan did."""

    repo: str
    ref: str
    stream: str
    created: tuple[str, ...]
    adopted: tuple[str, ...]
    verified: tuple[str, ...]
    recorded: tuple[str, ...]
    skipped: tuple[str, ...]
    cursor: Cursor | None
    revision: int
    took_over: bool = False

    @property
    def handled(self) -> tuple[str, ...]:
        """Every task id the scan accounted for."""
        return tuple(dict.fromkeys((*self.created, *self.adopted, *self.verified)))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection for reports and logs."""
        return {
            "repo": self.repo,
            "ref": self.ref,
            "stream": self.stream,
            "created": list(self.created),
            "adopted": list(self.adopted),
            "verified": list(self.verified),
            "recorded": list(self.recorded),
            "skipped": list(self.skipped),
            "cursor": self.cursor.to_dict() if self.cursor else None,
            "revision": self.revision,
            "took_over": self.took_over,
        }


# --------------------------------------------------------------------------
# the driver
# --------------------------------------------------------------------------
class ScanDriver:
    """The ordered, killable scan protocol.

    ``run`` chains the steps; every step is also a public method so a caller (or a test) can
    drive them one at a time and stop exactly where a crash could happen::

        with driver.begin_scan(repo) as _lease:
            plan = driver.plan(repo, ref, stream, events)
            for event in plan.events:
                driver.intent(event)            # durable: pending
                issue = driver.create(event)    # durable: creating -> created (+ network)
                driver.verify(event, issue)     # durable: verified
                driver.commit_cursor(event)     # durable: cursor
                driver.record(event)            # durable: disposition

    The driver is single-use per process: it holds no state between steps other than the
    injected backend, so a "crash" is simply an exception escaping one of those calls.

    ``run`` also attaches the repository lease as a :class:`~upstream_sync.ledger.records.LeaseFence`
    to the create claim, so a writer whose lease was taken over cannot claim a task any more.
    A caller driving the steps by hand (without ``begin_scan``/``run``) writes unfenced claims;
    the claim-applied rule still protects it from creating twice.
    """

    def __init__(
        self,
        ledger: Ledger,
        backend: ScanBackend,
        *,
        executor_mode: str | None = None,
        owner: str,
        lease_seconds: int | float = DEFAULT_LEASE_SECONDS,
        disposition: str = DEFAULT_DISPOSITION,
        verify_attempts: int = DEFAULT_VERIFY_ATTEMPTS,
        lookup_attempts: int = DEFAULT_LOOKUP_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        max_retry_delay: float = DEFAULT_MAX_RETRY_DELAY,
        retry_jitter: float = DEFAULT_RETRY_JITTER,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
    ) -> None:
        validate_owner(owner)
        if executor_mode is None:
            executor_mode = ledger.executor_mode
        self._ledger = ledger
        self._backend = backend
        self._executor_mode = validate_mode(executor_mode)
        self._owner = owner
        self._lease_seconds = _positive_seconds(lease_seconds)
        self._disposition = validate_disposition(disposition)
        self._verify_attempts = _positive_int(verify_attempts, "verify_attempts")
        self._lookup_attempts = _positive_int(lookup_attempts, "lookup_attempts")
        if isinstance(retry_delay, bool) or not isinstance(retry_delay, (int, float)) or retry_delay < 0:
            raise ContractError("retry_delay must be a non-negative number", detail=repr(retry_delay))
        if (
            isinstance(max_retry_delay, bool)
            or not isinstance(max_retry_delay, (int, float))
            or max_retry_delay < retry_delay
        ):
            raise ContractError(
                "max_retry_delay must be a number >= retry_delay", detail=repr(max_retry_delay)
            )
        if (
            isinstance(retry_jitter, bool)
            or not isinstance(retry_jitter, (int, float))
            or not 0 <= retry_jitter <= 1
        ):
            raise ContractError("retry_jitter must be between 0 and 1", detail=repr(retry_jitter))
        self._retry_delay = float(retry_delay)
        self._max_retry_delay = float(max_retry_delay)
        self._retry_jitter = float(retry_jitter)
        self._sleep = sleep
        self._rand = rand
        self._fence: LeaseFence | None = None

    # -- introspection ---------------------------------------------------
    @property
    def ledger(self) -> Ledger:
        return self._ledger

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def executor_mode(self) -> str:
        return self._executor_mode

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"ScanDriver(ledger={self._ledger.name}, owner={self._owner!r}, mode={self._executor_mode})"

    # -- retry backoff ---------------------------------------------------
    def backoff(self, attempt: int) -> float:
        """Exponential, capped and jittered delay for the ``attempt``-th retry (1-based).

        Returned rather than slept so a caller can inspect it, and because ``attempt == 0``
        (the first try) must not wait at all.
        """
        if attempt < 1:
            return 0.0
        raw = self._retry_delay * (2 ** (attempt - 1))
        capped = min(raw, self._max_retry_delay)
        if capped <= 0:
            return 0.0
        # Jitter downwards only, so the delay never *exceeds* the cap.
        return capped * (1.0 - self._retry_jitter * min(max(self._rand(), 0.0), 1.0))

    def _wait(self, attempt: int) -> None:
        delay = self.backoff(attempt)
        if delay > 0:
            self._sleep(delay)

    # -- step 0: writer lease + owner check ------------------------------
    def begin_scan(self, repo: str, *, scan_scope: str = SCAN_SCOPE) -> ScanLease:
        """Take the global scan lease and the per-repository lease, or fail fast.

        Fails with :class:`~upstream_sync.ledger.records.ExecutorModeError` when the ledger
        belongs to the other executor mode, and with
        :class:`~upstream_sync.ledger.records.LeaseConflictError` when another writer holds
        either lease (no waiting: a queueing writer would hide the misconfiguration).
        """
        repo = validate_repo(repo)
        self._assert_executor_mode()
        scan_handle = self._ledger.acquire_writer(scan_scope, self._owner, lease_seconds=self._lease_seconds)
        try:
            repo_handle = self._ledger.acquire_writer(
                repo_scope(repo), self._owner, lease_seconds=self._lease_seconds
            )
        except BaseException:
            scan_handle.release()
            raise
        return ScanLease(scan_handle, repo_handle)

    def _assert_executor_mode(self) -> None:
        configured = self._ledger.executor_mode
        if configured != self._executor_mode:
            raise ExecutorModeError(
                "this ledger is owned by the other executor mode",
                detail=(
                    f"ledger executor_mode={configured!r} but driver executor_mode="
                    f"{self._executor_mode!r}; local and cloud executors must never consume "
                    "the same queue"
                ),
            )

    # -- step 1: plan ----------------------------------------------------
    def plan(
        self,
        repo: str,
        ref: str,
        stream: str,
        events: Sequence[EventPlan],
        *,
        block_conflicts: bool = False,
    ) -> ScanPlan:
        """Compute the events still pending, with ledger-assigned sequence positions.

        Events already accounted for are returned in ``skipped`` instead of being re-handled:
        an event counts as accounted for when the cursor already names it with the same sha,
        or when its intent is ``verified`` *and* its disposition is recorded.  A repeated scan
        over unchanged upstream therefore produces an empty plan: no intent, no issue, no
        cursor write (no upstream change means no issue and no state write; see ``docs/design.md``).

        **A re-observed identity is only "accounted for" if its content did not change.**  The
        planned payload digest is compared with the digest the ledger stored for that task id —
        for skipped events too, which is the path ``begin_intent`` never reaches.  On a mismatch
        the event is reported in :attr:`ScanPlan.conflicts` (never silently skipped); with
        ``block_conflicts=True`` the intent is durably abandoned with reason
        :data:`~upstream_sync.ledger.records.CONTENT_CHANGED_REASON` and
        :class:`BlockedError` is raised.  Booking a block is a write, so ``block_conflicts``
        requires the caller to hold the writer lease (``run`` does).
        """
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
            raise ContractError("events must be a sequence of EventPlan")
        cursor = self._ledger.get_cursor(repo, ref, stream)
        position = cursor.position if cursor is not None else 0
        planned: list[PlannedEvent] = []
        skipped: list[str] = []
        conflicts: list[ContentConflict] = []
        seen: set[str] = set()
        for item in events:
            if not isinstance(item, EventPlan):
                raise ContractError("events must be a sequence of EventPlan", detail=repr(item))
            event_id = validate_event_id(item.event_id)
            task_id = validate_task_id(item.task_id)
            # A multi-fragment catch-up (see docs/design.md: up to 250 commits per fragment) offers several
            # commit-range events whose canonical id is the constant ``commit-range:range``; the
            # *task id* is what identifies a range, so uniqueness is keyed on that and a shared
            # event label is allowed.
            if task_id in seen:
                raise ContractError("duplicate task_id in one scan plan", detail=task_id)
            seen.add(task_id)
            validate_sha(item.cursor_sha, stream=stream)
            if (
                event_id.split(":", 1)[0] in POINT_EVENT_KINDS
                and cursor is not None
                and cursor.event_id == event_id
                and cursor.sha
                and item.cursor_sha
                and cursor.sha != item.cursor_sha
            ):
                # A point event's identity is the event itself and its anchor is *derived*
                # (point_event_anchor), so its cursor sha is stable by construction.  A changing
                # sha means the caller is passing an observed value, which would silently
                # re-plan the event on every scan; refuse instead of churning.
                raise ContractError(
                    "a point event must carry its derived, stable cursor sha",
                    detail=(
                        f"{event_id}: the cursor already recorded {cursor.sha}, offered "
                        f"{item.cursor_sha}; use point_event_anchor(event_kind, event_key)"
                    ),
                )
            payload = dict(item.payload) if item.payload is not None else {}
            offered_digest = payload_digest(payload)
            existing = self._ledger.get_intent(task_id)
            if (
                existing is not None
                and existing.state != "abandoned"
                # The accepted set is the recorded identity plus the observed digest an operator
                # may acknowledge; anything else is a fresh conflict.  The recorded digest is
                # never overwritten.
                and not accepts_digest(existing, offered_digest)
            ):
                conflicts.append(
                    ContentConflict(
                        task_id=task_id,
                        event_id=event_id,
                        stored_digest=existing.payload_digest,
                        offered_digest=offered_digest,
                    )
                )
                continue
            if self._is_accounted_for(task_id, cursor, event_id, item.cursor_sha):
                skipped.append(task_id)
                continue
            position += 1
            payload = dict(item.payload) if item.payload is not None else {}
            planned.append(
                PlannedEvent(
                    repo=repo,
                    ref=ref,
                    stream=stream,
                    event_id=event_id,
                    task_id=task_id,
                    payload=payload,
                    payload_digest=payload_digest(payload),
                    position=position,
                    cursor_sha=item.cursor_sha,
                    target_cursor=Cursor.design(
                        repo,
                        ref,
                        stream,
                        sha=item.cursor_sha,
                        event_id=event_id,
                        position=position,
                    ),
                )
            )
        if conflicts and block_conflicts:
            self._block_content_changes(conflicts)
        return ScanPlan(
            repo=repo,
            ref=ref,
            stream=stream,
            events=tuple(planned),
            skipped=tuple(skipped),
            cursor=cursor,
            conflicts=tuple(conflicts),
        )

    def _block_content_changes(self, conflicts: Sequence[ContentConflict]) -> None:
        """Durably abandon each conflicted intent, then raise BLOCKED (never a silent skip).

        Retiring a *verified* intent is only legal for this exact reason
        (:func:`~upstream_sync.ledger.records.decide_abandon`), which is what lets the ruling be
        enforced without weakening "terminal intents are never rewritten".
        """
        first = conflicts[0]
        for conflict in conflicts:
            detail = (
                f"re-observed {conflict.event_id} with different content "
                f"(stored digest {conflict.stored_digest[:12]}…, offered "
                f"{conflict.offered_digest[:12]}…): the task id is unchanged, so per "
                "PROTOCOL.md §幂等键 the event is BLOCKED instead of silently skipped"
            )
            with contextlib.suppress(IntentStateError):
                # Already blocked by a concurrent run in the same lease-less window; the raise
                # below still refuses the scan, so nothing is silently skipped.
                self._ledger.abandon_intent(
                    conflict.task_id,
                    CONTENT_CHANGED_REASON,
                    detail=detail,
                    observed_digest=conflict.offered_digest,
                )
        raise BlockedError(
            "a re-observed event changed its content while keeping its identity",
            task_id=first.task_id,
            reason=CONTENT_CHANGED_REASON,
            detail=(
                f"{first.event_id}: task {first.task_id} is BLOCKED; realise the change as a new "
                "event or resolve the block explicitly"
            ),
        )

    def _is_accounted_for(self, task_id: str, cursor: Cursor | None, event_id: str, cursor_sha: str) -> bool:
        """Whether this event needs no further work at all.

        The cursor is the authority: an event is only finished when the cursor names it with
        the same sha.  A verified intent whose cursor is still *behind* it must be planned
        again, because the recovery run still has to commit the cursor (and may have to write
        the missing record).  Treating "verified + recorded" as done regardless of the cursor
        would strand the cursor one event behind forever.
        """
        if cursor is None:
            return False
        if cursor.event_id == event_id and cursor.sha == cursor_sha:
            return True
        intent = self._ledger.get_intent(task_id)
        if intent is None or intent.state != "verified":
            return False
        if self._ledger.find_task(task_id) is None:
            return False
        return intent.position is not None and intent.position <= cursor.position

    # -- step 2: intent --------------------------------------------------
    def intent(self, event: PlannedEvent) -> Intent:
        """Write the ``pending`` intent for ``event`` (idempotent)."""
        expires_at = utc_now(lambda: self._ledger.now() + float(self._lease_seconds))
        return self._ledger.begin_intent(
            event.task_id,
            event_id=event.event_id,
            repo=event.repo,
            ref=event.ref,
            stream=event.stream,
            payload_digest=event.payload_digest,
            payload=event.payload,
            expires_at=expires_at,
            position=event.position,
        )

    # -- step 3: lookup --------------------------------------------------
    def lookup(self, event: PlannedEvent, *, attempts: int = 1) -> IssueSnapshot | None:
        """Search for an existing marker (including closed issues), with bounded retries.

        A search that raises propagates: the driver must not read "the API failed" as "the
        issue does not exist".  ``None`` means the backend positively reported absence.
        """
        attempts = _positive_int(attempts, "attempts")
        for attempt in range(1, attempts + 1):
            snapshot = self._backend.find_task_issue(event.task_id)
            if snapshot is not None:
                return snapshot
            if attempt < attempts:
                self._wait(attempt)
        return None

    # -- step 4: create --------------------------------------------------
    def create(self, event: PlannedEvent) -> IssueSnapshot:
        """Create the issue for ``event`` exactly once, or adopt/block.

        The durable ``creating`` write is a *claim* (:class:`~upstream_sync.ledger.records.Claim`),
        and this method only calls the create callback when the claim actually applied.  If it
        did not — another writer claimed first, or an earlier attempt of ours already claimed —
        a create attempt may be in flight or may have created the issue, so the only safe action
        is a bounded marker search, then BLOCKED.  A claim arriving with a stale lease fence is
        refused by the store (:class:`StaleFenceError`) and also ends in BLOCKED without a POST.
        """
        intent = self._require_intent(event)
        if intent.state in ("creating", "created", "verified"):
            raise IntentStateError(
                "refusing to create a second issue for the same task id",
                detail=f"{event.task_id} is already {intent.state}",
            )
        if intent.state == "abandoned":
            raise self._block(event, intent.reason or "caller-blocked")
        try:
            claim = self._ledger.mark_intent_creating(event.task_id, fence=self._fence)
        except StaleFenceError as exc:
            # Our lease was taken over: somebody else owns this repository now, and this writer
            # must leave the ledger *untouched*.  Not a POST, and not a BLOCK either: a spurious
            # durable block would force an operator to clean up after a writer that simply lost a
            # race (U05R6-F3), while the new owner is still making progress.
            raise StaleFenceError(
                "this writer no longer owns the repository; leaving the ledger untouched",
                detail=(
                    f"{event.task_id}: {exc} — the new owner will finish or block the event; "
                    "re-run the scan as the current owner"
                ),
            ) from exc
        if not claim.applied:
            # Somebody else's claim (or our own earlier one): a POST may already exist.
            snapshot = self.lookup(event, attempts=self._lookup_attempts)
            if snapshot is not None:
                self._ledger.mark_intent_created(event.task_id, snapshot.number, snapshot.url)
                return snapshot
            raise self._block(
                event,
                "claim-conflict",
                f"the create claim was not applied (intent is {claim.previous_state}, claimed by "
                f"{claim.intent.claimed_by or 'unknown'}); refusing to create a duplicate",
            )
        try:
            created = self._backend.create_task_issue(event)
        except Exception as exc:  # any failure leaves the remote outcome unknown
            snapshot = self.lookup(event, attempts=self._lookup_attempts)
            if snapshot is not None:
                self._ledger.mark_intent_created(event.task_id, snapshot.number, snapshot.url)
                return snapshot
            raise self._block(
                event,
                "create-failed",
                f"create call raised {type(exc).__name__} and no marker became visible",
            ) from exc
        if created.body is not None and event.task_id not in created.body:
            raise self._block(
                event,
                "create-body-mismatch",
                "the create response body does not contain the exact task_id",
            )
        self._ledger.mark_intent_created(event.task_id, created.number, created.url)
        return IssueSnapshot(
            number=created.number,
            body=created.body if created.body is not None else "",
            state="open",
            url=created.url,
        )

    # -- step 5: verify --------------------------------------------------
    def _require_evidence(self, event: PlannedEvent, intent: Intent) -> Intent:
        """Refuse to act on an intent whose state is not backed by evidence.

        ``created``/``verified`` imply an issue exists (and a verified body was read back); a
        record that claims the state without the evidence is a fabricated state and trusting it
        would mark the event handled with no issue in existence (U05R6-F1).  This is the driver
        half of the guard: the store also refuses such a row/document on load, and both halves
        are tested, because a state can also become inconsistent between two writes.
        """
        problem = intent_evidence_problem(intent)
        if problem is None:
            return intent
        raise BlockedError(
            "the intent's state is not backed by evidence; refusing to act on it",
            task_id=event.task_id,
            reason="issue-number-unknown",
            detail=f"{event.event_id}: {problem}",
        )

    def verify(self, event: PlannedEvent, snapshot: IssueSnapshot | None = None) -> Intent:
        """Prove the issue body carries the exact task id, with bounded read-back retries.

        Eventual consistency: a freshly created issue may not be visible to a read yet, so the
        read is retried ``verify_attempts`` times.  When it still cannot be proved, the intent
        is abandoned (durable BLOCKED) — never re-created, never cursor-advanced.
        """
        intent = self._require_evidence(event, self._require_intent(event))
        if intent.state == "verified":
            # Already proven by an earlier run, and a verification never expires by itself:
            # re-reading would only give a lagging replica a chance to raise.  A body edited
            # after verification is a *different* concern (PROTOCOL.md §状态机: an edit revokes the
            # previous approval)
            # — the approval stage re-reads the body and compares ``body_digest`` via
            # ``mark_intent_verified``, which refuses a changed digest.
            return intent
        number = intent.issue_number
        if snapshot is not None:
            if number is not None and snapshot.number != number:
                raise self._block(
                    event,
                    "marker-number-mismatch",
                    f"marker search returned issue #{snapshot.number} but the intent recorded #{number}",
                )
            if number is None:
                number = snapshot.number
        if number is None:
            raise self._block(event, "issue-number-unknown", "no issue number is known for a created intent")
        seed_body = snapshot.body if snapshot is not None else ""
        probe = IssueSnapshot(number=number, body=seed_body, state="", url=None)
        for attempt in range(1, self._verify_attempts + 1):
            body = probe.body
            if not body:
                read = self._backend.read_issue(number)
                if read is not None:
                    probe = read
                    body = read.body
            if body and event.task_id in body:
                if intent.issue_number is None or intent.issue_url != probe.url:
                    self._ledger.mark_intent_created(event.task_id, number, probe.url or intent.issue_url)
                return self._ledger.mark_intent_verified(
                    event.task_id,
                    verified_at=utc_now(self._ledger.now),
                    body_digest=digest_text(body),
                )
            if attempt < self._verify_attempts:
                self._wait(attempt)
                probe = IssueSnapshot(number=number, body="", state="", url=None)
        raise self._block(
            event,
            "verify-failed",
            f"issue #{number} did not show the exact task_id after "
            f"{self._verify_attempts} read-back attempts",
        )

    # -- step 6: commit the cursor ---------------------------------------
    def commit_cursor(self, event: PlannedEvent) -> Cursor:
        """Advance the cursor to this event, confirmed by its verified intent."""
        return self._ledger.put_cursor(
            event.repo,
            event.ref,
            event.stream,
            event.target_cursor,
            via_intent=event.task_id,
        )

    # -- step 7: record the disposition ----------------------------------
    def record(
        self,
        event: PlannedEvent,
        *,
        disposition: str | None = None,
        evidence: Mapping[str, Any] | None = None,
        intent: Intent | None = None,
    ) -> Record:
        """Write the disposition record (idempotent; append-only for terminal dispositions).

        ``intent`` should be the just-verified intent when the caller has it: passing it avoids
        re-reading state that a lagging replica might not show yet, so the evidence always
        carries the issue URL/number that was actually verified.
        """
        return self._ledger.record_disposition(
            event.task_id,
            disposition if disposition is not None else self._disposition,
            evidence=self._evidence_for(
                event, intent if intent is not None else self._ledger.get_intent(event.task_id), evidence
            ),
        )

    @staticmethod
    def _evidence_for(
        event: PlannedEvent,
        intent: Intent | None,
        extra: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        evidence: dict[str, Any] = {"event_id": event.event_id}
        if event.cursor_sha:
            evidence["commit_sha"] = event.cursor_sha
        if intent is not None:
            if intent.issue_url:
                evidence["issue_url"] = intent.issue_url
            if intent.issue_number is not None:
                evidence["issue_number"] = intent.issue_number
        if extra:
            evidence.update(extra)
        return evidence

    # -- recovery --------------------------------------------------------
    def recover_records(
        self,
        repo: str,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Record]:
        """Finish the ``record`` step of any verified intent that lost it to a crash.

        A crash between ``commit_cursor`` and ``record`` would otherwise leave a verified,
        cursor-committed event with no disposition — invisible to the next scan because the
        cursor already covers it.  Running this at the start of every scan makes the step
        idempotent instead of lossy.

        Only intents whose cursor has *already* advanced past them are recovered here: when the
        cursor is still behind, the normal scan path re-plans the event and commits the cursor
        itself (see :meth:`_is_accounted_for`).  Recovering the record early would make the
        event look finished and strand the cursor.
        """
        recovered: list[Record] = []
        for intent in self.recoverable_intents(repo, ref=ref, stream=stream):
            evidence: dict[str, Any] = {"event_id": intent.event_id, "recovered": True}
            if intent.issue_url:
                evidence["issue_url"] = intent.issue_url
            if intent.issue_number is not None:
                evidence["issue_number"] = intent.issue_number
            recovered.append(
                self._ledger.record_disposition(intent.task_id, self._disposition, evidence=evidence)
            )
        return recovered

    def recoverable_intents(
        self,
        repo: str,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        """The read-only half of :meth:`recover_records`: which records are missing, if any.

        ``run`` needs this *before* taking a lease, so that a scan with nothing to do can return
        without writing anything to the store (an idle remote scan must not commit).
        """
        cursors: dict[tuple[str, str], Cursor | None] = {}
        pending: list[Intent] = []
        for intent in self._ledger.pending_intents(repo, ref=ref, stream=stream):
            if intent.state != "verified":
                continue
            if self._ledger.find_task(intent.task_id) is not None:
                continue
            key = (intent.ref, intent.stream)
            if key not in cursors:
                cursors[key] = self._ledger.get_cursor(repo, intent.ref, intent.stream)
            cursor = cursors[key]
            if cursor is None or intent.position is None or cursor.position < intent.position:
                continue
            pending.append(intent)
        return pending

    # -- full run --------------------------------------------------------
    def run(
        self,
        repo: str,
        ref: str,
        stream: str,
        events: Sequence[EventPlan],
        *,
        scan_scope: str = SCAN_SCOPE,
    ) -> ScanOutcome:
        """Drive one complete, ordered scan under the writer leases.

        Raises :class:`~upstream_sync.ledger.records.BlockedError` (exit code 6) as soon as an
        event becomes genuinely ambiguous; the durable state written before the raise is what
        the next run acts on.  A pre-existing BLOCKED intent stops the scan before any write.
        """
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        self._assert_executor_mode()
        # A scan with no pending event and no lost record has nothing to write, so it must not
        # take a lease either: on the remote store every lease write is a git commit, and
        # "no change means no issue and no meaningless commit" includes the state ref itself.  That early
        # return is *not* a success signal for a stuck stream, though: the blocked check below is
        # read-only and runs before it.
        probe = self.plan(repo, ref, stream, events)
        blocked_probe = self._ledger.blocked_intents(repo, ref=ref, stream=stream)
        if blocked_probe:
            self._raise_blocked(repo, ref, stream, blocked_probe)
        if (
            not probe.events
            and not probe.conflicts
            and not self.recoverable_intents(repo, ref=ref, stream=stream)
        ):
            return ScanOutcome(
                repo=repo,
                ref=ref,
                stream=stream,
                created=(),
                adopted=(),
                verified=(),
                recorded=(),
                skipped=probe.skipped,
                cursor=self._ledger.get_cursor(repo, ref, stream),
                revision=self._ledger.revision,
                took_over=False,
            )
        with self.begin_scan(repo, scan_scope=scan_scope) as lease:
            self._fence = LeaseFence.of(lease.repository)
            try:
                self._refuse_when_blocked(repo, ref, stream)
                self.recover_records(repo, ref=ref, stream=stream)
                plan = self.plan(repo, ref, stream, events, block_conflicts=True)
                return self._execute(plan, lease)
            finally:
                self._fence = None

    def _execute(self, plan: ScanPlan, lease: ScanLease) -> ScanOutcome:
        """Run the per-event loop of :meth:`run` (already under the leases)."""
        repo, ref, stream = plan.repo, plan.ref, plan.stream
        created: list[str] = []
        adopted: list[str] = []
        verified: list[str] = []
        recorded: list[str] = []
        for event in plan.events:
            self._keep_leases(lease)
            intent = self._require_evidence(event, self.intent(event))
            if intent.state == "verified":
                # Recovered after a crash between verify and commit_cursor: the proof is
                # already durable, so only the remaining steps are replayed.
                self.commit_cursor(event)
                self.record(event, intent=intent)
                verified.append(event.task_id)
                adopted.append(event.task_id)
                recorded.append(event.task_id)
                continue
            was_new, snapshot = self._resolve(event, intent)
            proven = self.verify(event, snapshot)
            verified.append(event.task_id)
            if was_new:
                created.append(event.task_id)
            else:
                adopted.append(event.task_id)
            self.commit_cursor(event)
            self.record(event, intent=proven)
            recorded.append(event.task_id)
        cursor = self._ledger.get_cursor(repo, ref, stream)
        return ScanOutcome(
            repo=repo,
            ref=ref,
            stream=stream,
            created=tuple(created),
            adopted=tuple(adopted),
            verified=tuple(verified),
            recorded=tuple(recorded),
            skipped=plan.skipped,
            cursor=cursor,
            revision=self._ledger.revision,
            took_over=lease.took_over,
        )

    def _keep_leases(self, lease: ScanLease) -> None:
        """Renew the writer leases when less than a third of the TTL is left.

        A scan that outlives ``lease_seconds`` looks dead: another runner may take the
        repository over (PROTOCOL.md §Claim 与证据), which is legal but wasteful.  Renewing between
        events keeps a long scan *and* a recovered crash distinguishable; the write cost is one
        lease update per third of the TTL, not per event.
        """
        if lease.remaining(self._ledger.now()) > (self._lease_seconds / 3.0):
            return
        lease.renew(self._lease_seconds)

    def _resolve(self, event: PlannedEvent, intent: Intent | None = None) -> tuple[bool, IssueSnapshot]:
        """Return ``(was_created_now, snapshot)`` for one planned event, following the table.

        Never calls :meth:`create` when the durable intent state says an attempt may already
        have happened; never calls it twice.
        """
        if intent is None:
            intent = self._require_intent(event)
        if intent.state == "pending":
            # ``pending`` is "no create was attempted *by us*", but a marker can still exist:
            # an operator may have created it, an older build may have lost the response, or a
            # resolved block may have left one behind.  One immediate search is not a search, so
            # the full retry budget applies — and a recorded issue number is read back first.
            if intent.issue_number is not None:
                known = self._read_known_issue(event, intent)
                if known is not None:
                    return False, known
            snapshot = self.lookup(event, attempts=self._lookup_attempts)
            if snapshot is not None:
                # An issue carrying this exact id already exists: adopt it, never duplicate it.
                self._ledger.mark_intent_created(event.task_id, snapshot.number, snapshot.url)
                return False, snapshot
            return True, self.create(event)
        if intent.state == "creating":
            snapshot = self.lookup(event, attempts=self._lookup_attempts)
            if snapshot is None:
                raise self._block(
                    event,
                    "create-outcome-unknown",
                    "a create attempt was recorded but no marker is visible; refusing to re-create",
                )
            self._ledger.mark_intent_created(event.task_id, snapshot.number, snapshot.url)
            return False, snapshot
        if intent.state == "created":
            snapshot = self._read_known_issue(event, intent)
            if snapshot is None:
                raise self._block(
                    event,
                    "issue-not-visible",
                    "the recorded issue number is not readable and no marker is visible",
                )
            return False, snapshot
        if intent.state == "verified":
            self._require_evidence(event, intent)
            snapshot = self._read_known_issue(event, intent)
            if snapshot is None:
                return False, IssueSnapshot(number=intent.issue_number or 0, body="")
            return False, snapshot
        if intent.state == "abandoned":
            raise BlockedError(
                "the task is durably BLOCKED and needs an explicit human decision",
                task_id=event.task_id,
                reason=intent.reason,
            )
        raise IntentStateError("unknown intent state", detail=f"{event.task_id}: {intent.state}")

    def _read_known_issue(self, event: PlannedEvent, intent: Intent) -> IssueSnapshot | None:
        if intent.issue_number is not None:
            for attempt in range(1, self._verify_attempts + 1):
                snapshot = self._backend.read_issue(intent.issue_number)
                if snapshot is not None:
                    return snapshot
                if attempt < self._verify_attempts:
                    self._wait(attempt)
        return self.lookup(event, attempts=self._lookup_attempts)

    def _refuse_when_blocked(self, repo: str, ref: str, stream: str) -> None:
        blocked = self._ledger.blocked_intents(repo, ref=ref, stream=stream)
        if blocked:
            self._raise_blocked(repo, ref, stream, blocked)

    @staticmethod
    def _raise_blocked(repo: str, ref: str, stream: str, blocked: Sequence[Intent]) -> None:
        first = blocked[0]
        raise BlockedError(
            "the stream is BLOCKED and will not advance until the task is resolved explicitly",
            task_id=first.task_id,
            reason=first.reason,
            detail=(
                f"{repo} {ref} {stream}: {len(blocked)} blocked task(s); first is "
                f"{first.task_id} ({first.reason or 'no reason recorded'})"
            ),
        )

    # -- helpers ---------------------------------------------------------
    def _require_intent(self, event: PlannedEvent) -> Intent:
        intent = self._ledger.get_intent(event.task_id)
        if intent is None:
            raise IntentStateError("no intent is recorded for this event", detail=f"{event.task_id}")
        return intent

    def _block(self, event: PlannedEvent, reason: str, detail: str | None = None) -> BlockedError:
        """Durably abandon the intent and return the error to raise.

        ``reason`` is a closed machine code (published); ``detail`` is the human sentence and
        stays in the local store / the exception.
        """
        current = self._ledger.get_intent(event.task_id)
        if current is not None and current.state == "abandoned":
            # The first block wins and there is nothing to write: report the recorded reason as a
            # state failure (exit 6), not as a contract error about this call's arguments.
            return BlockedError(
                "scan event is BLOCKED; the recorded block stands",
                task_id=event.task_id,
                reason=current.reason or reason,
                detail=f"{event.event_id}: {current.reason or reason}",
            )
        try:
            abandoned = self._ledger.abandon_intent(event.task_id, reason, detail=detail)
        except IntentStateError:
            abandoned = self._ledger.get_intent(event.task_id)
        recorded_reason = abandoned.reason if abandoned is not None else reason
        return BlockedError(
            "scan event is BLOCKED; it will not be retried automatically",
            task_id=event.task_id,
            reason=recorded_reason,
            detail=f"{event.event_id}: {recorded_reason}",
        )


class ScanLease:
    """The pair of writer leases held for one scan (global ``scan`` + one repository)."""

    __slots__ = ("_handles", "_released")

    def __init__(self, scan_handle: WriterLeaseHandle, repo_handle: WriterLeaseHandle) -> None:
        self._handles = (scan_handle, repo_handle)
        self._released = False

    # -- lifetime --------------------------------------------------------
    def remaining(self, now: float) -> float:
        """Seconds until the *earliest* of the two leases expires (may be negative)."""
        return min(parse_timestamp(handle.expires_at) - now for handle in self._handles)

    def renew(self, lease_seconds: int | float) -> None:
        """Heartbeat both leases, so a scan that outlives the TTL does not look dead."""
        for handle in self._handles:
            handle.renew(lease_seconds)

    @property
    def scan(self) -> WriterLease:
        return self._handles[0].lease

    @property
    def repository(self) -> WriterLease:
        return self._handles[1].lease

    @property
    def took_over(self) -> bool:
        """Whether either lease reclaimed an expired one."""
        return any(handle.took_over for handle in self._handles)

    def release(self) -> None:
        """Release both leases (repository first, then the global scan lease)."""
        if self._released:
            return
        for handle in reversed(self._handles):
            handle.release()
        self._released = True

    def __enter__(self) -> ScanLease:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


# --------------------------------------------------------------------------
# small argument helpers
# --------------------------------------------------------------------------
def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ContractError(f"{label} must be an integer >= 1", detail=repr(value))
    return value


def _positive_seconds(value: Any) -> float:
    """Lease duration in seconds; the bounds live in :func:`validate_lease_seconds`."""
    return validate_lease_seconds(value)


__all__ = [
    "DEFAULT_DISPOSITION",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_LOOKUP_ATTEMPTS",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_VERIFY_ATTEMPTS",
    "CreatedIssue",
    "EventPlan",
    "IssueSnapshot",
    "Ledger",
    "PlannedEvent",
    "ScanBackend",
    "ScanDriver",
    "ScanLease",
    "ScanOutcome",
    "ScanPlan",
    "WriterLeaseHandle",
]

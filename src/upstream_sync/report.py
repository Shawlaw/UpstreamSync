"""Read-only projections of the scan state: ``status``, ``export`` and ``reconcile``.

The three commands this module backs are the whole integration surface of a **local
consumer** (task U08), so they share one rule: they project, they never advance.  Nothing
here writes a cursor, an intent, a record or a lease, nothing creates a file, and nothing
calls anything but a ``GET`` on the GitHub client.  The CLI opens a local ledger with
``read_only=True`` and treats a missing file as "no state", so a projection can never
create the very state it is describing (projections are read-only; see ``docs/design.md`` and
``docs/security.md``).

``status(config, ledger)``
    Per configured upstream and per tracked stream: the recorded cursor (sha / position /
    event id), the intents grouped by lifecycle state (``pending``, ``creating``,
    ``created``, ``verified``, ``abandoned``), the number of disposition records, every
    BLOCKED task with its machine reason and a suggested ``next_action``, the lease state,
    the ledger's ``revision`` and the ledger backend.  ``ledger=None`` is "no state yet" and
    is projected as such instead of being reported as an empty but healthy ledger.  The
    ``ledger`` object also carries a machine-readable ``state``: ``not-initialised`` (no local
    file / no remote document), ``empty`` (initialised, no intents and no records) or
    ``ready`` (at least one intent or record).  Only ``ready`` may be consumed as a complete
    projection; a read failure is a failed command, never a state.

``export_tasks(config, ledger, client=None)`` / ``export_jsonl(config, ledger, client=None)``
    The recorded contract tasks of the target repository, one canonical JSON object per
    line, in ledger order (the order the dispositions were recorded).  "Recorded" is
    deliberately narrow: a disposition record must exist **and** its intent must be
    ``verified`` **and** the payload must still be the payload whose digest the intent
    recorded.  Every emitted payload is re-validated against
    ``contracts/issue-task/v1/task.schema.json`` and re-identified with
    :func:`~upstream_sync.contracts.verify_task_identity`; a payload that fails either check
    is a :class:`~upstream_sync.errors.ContractError`, never a silent skip.  The envelope
    carries ``ledger_state`` with the same vocabulary as ``status`` (``not-initialised`` /
    ``empty`` / ``ready``) and ``ledger_available`` is ``false`` exactly when the state is
    ``not-initialised`` (the two commands agree on that fact): an empty task list from a ledger
    that was never created is not "everything was processed", and the JSONL mode says so on
    stderr.

    The payload source depends on the backend and is *not* a difference in the output
    contract: a local ledger stores the payload, so it is read from the intent; the remote
    ``upstream-state`` document stores payload **digests only**, so the payload is recovered
    from the single issue the trusted remote record points at and every step of the chain is
    re-proven (schema, target repository, issue association, body digest, payload digest,
    identity, ledger revision — see :func:`_export_remote`).  A remote record that cannot be
    proven is an error (exit `6` for a missing/moved issue or a changed ledger, exit `3` for a
    contract/digest/identity mismatch), never a skipped line.

    Four kinds of *record* are reported in ``skipped`` instead of being exported: a
    ``maintainer`` task (this milestone has no trusted key for it, so it cannot be
    identity-verified), a task for another target repository, a record whose intent is not
    ``verified`` any more (for example a ``content-changed`` block), and a record whose issue
    is closed (a closed task is not re-executed).  Skipping is reported, never silent.

``reconcile(config, ledger, client)``
    Compares the target repository's issues (**all** states, complete pagination, PRs
    excluded, envelopes parsed with :func:`~upstream_sync.taskgen.parse_issue_body`) with the
    ledger and reports drift without repairing it (progress only advances through an explicit
    operator action).  Finding kinds:

    ``issue-without-record``
        an issue carries a task id the ledger has no **disposition record** for; a ``warning``
        when an intent exists (the crash window between verify and record, which ``scan
        --apply`` recovers) and an ``error`` when the ledger never saw the task id;
    ``record-issue-missing``
        a record points at an issue number the tracker does not return;
    ``record-envelope-invalid``
        the issue a record points at exists but no longer parses to that task id;
    ``record-without-issue-reference``
        a record carries neither ``issue_number`` nor ``issue_url`` evidence (reported even
        when an issue carries the task id: the record itself is unverifiable);
    ``record-issue-mismatch``
        the task id is carried by a different issue than the recorded one;
    ``task-id-duplicated``
        more than one issue carries the same task id;
    ``cursor-without-record``
        a cursor at position ``>= 1`` points at an event id no disposition record accounts for.
        A position-``0`` cursor is a first-baseline / release-floor marker, never drift.

    Each finding carries ``severity``, a human ``message`` and a ``suggested_action``; the
    result's ``exit_code`` is ``6`` (state) when at least one finding exists, ``0``
    otherwise.

Design decisions worth knowing
------------------------------
* **Streams come from the configuration, refs may come from the ledger.**  The ledger
  protocol has no "list all cursors" call, so a stream is enumerated from
  ``[[upstream]].track`` and the ref from the configuration.  ``ref = "default"`` is only
  resolved by a scan, so when the ledger holds any row for that upstream the ref is learned
  from it; with no rows at all the cursor is reported as ``not-observable`` (never as "no
  progress").
* **The live writer lease is not observable**, and this module says so instead of guessing.
  The ``Ledger`` protocol exposes no lease read, a read-only open must not take the writer
  lock (that would make a concurrent ``scan --apply`` fail), and the lease rows live inside
  ``ledger/**``.  ``status`` therefore reports the coordination facts it can prove
  (``executor_mode``, the configured ``scan_owner``/``execution_owner``) and marks the lease
  as ``not-observable``.  Readers that need a live-lease verdict must ask the writer (a
  ``scan`` run reports its own ``took_over`` state).
* **``export`` verifies; it never trusts the issue body.**  A local export re-checks the
  payload against the ledger's stored digest.  A remote export recovers the payload from the
  target repository issue the trusted record points at and proves the full chain: the record's
  intent is ``verified`` (with ``verified_at`` and ``body_digest``), the recorded issue exists
  (complete pagination, all states, pull requests excluded), its URL is exactly
  ``https://github.com/<config.repository>/issues/<recorded number>``, its body still hashes to
  the recorded ``body_digest`` (so every edit is
  detected), the envelope parses with the authoritative parser, the source/repository filters
  match the local path, the payload hashes to the recorded ``payload_digest`` and the task
  identity verifies.  Any failure is fatal for the export; the remote document is one snapshot,
  so if its revision moves during the run the export restarts (bounded) instead of mixing two
  revisions.  Only the ruled skip categories (``maintainer-source``, ``foreign-repository``,
  ``intent-not-verified``, ``issue-closed``) leave the exit code unchanged.
* **Maintainer tasks are out of scope for this milestone.**  Their identity can only be
  verified against a trusted key this tool does not have yet; ``export`` reports them in
  ``skipped`` and ``reconcile`` ignores their envelopes (they fail identity verification, so
  they are not parsed as task issues).
* **Issue bodies are hostile data.**  Reconcile only ever reads the one fenced envelope
  through the authoritative parser; prose, labels, authors and links are never interpreted
  as identity, instruction or permission.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from . import contracts, taskgen
from .config import TRACK_VALUES, Config
from .errors import (
    EXIT_OK,
    EXIT_STATE,
    ConfigError,
    ContractError,
    StateError,
)
from .github.api import GitHubClient, IssueInfo
from .ledger import (
    INTENT_STATES,
    Intent,
    Ledger,
    Record,
    StoreCorruptionError,
    digest_text,
    payload_digest,
)

#: Report schema version shared by the three projections (the JSON shapes documented above).
REPORT_VERSION = "1.0.0"

#: The intent lifecycle states a projection counts, in the protocol's order.
INTENT_STATE_ORDER: tuple[str, ...] = INTENT_STATES

#: ``cursor_state`` values.
CURSOR_RECORDED = "recorded"
CURSOR_NONE = "none"
CURSOR_NOT_OBSERVABLE = "not-observable"

#: ``lease.state`` value: a read-only projection cannot read writer leases.
LEASE_NOT_OBSERVABLE = "not-observable"

#: ``ledger.state`` / ``export.ledger_state`` values.  Only ``ready`` may be consumed as a
#: complete projection: ``empty`` and ``not-initialised`` are *not* "everything was processed",
#: and a read failure is not a state at all (the command fails with exit `4`/`5`/`6`).
LEDGER_NOT_INITIALISED = "not-initialised"
LEDGER_EMPTY = "empty"
LEDGER_READY = "ready"

#: ``export`` skip reasons.
SKIP_MAINTAINER = "maintainer-source"
SKIP_FOREIGN = "foreign-repository"
SKIP_NOT_VERIFIED = "intent-not-verified"
SKIP_ISSUE_CLOSED = "issue-closed"

#: How many times a remote ``export`` restarts when the ledger revision moves under it.
#: A remote document is one snapshot: mixing two revisions is never allowed, but a reader that
#: raced one CAS write is safe to re-run, so the bound is small and the last failure retryable.
EXPORT_ATTEMPTS = 3

#: The authoritative refusal for a maintainer payload parsed without a trusted key
#: (:func:`~upstream_sync.contracts.verify_task_identity`).  A remote export cannot verify a
#: maintainer task at all, so it reports the ruled ``maintainer-source`` skip instead of
#: downgrading to trusting the envelope.
_MAINTAINER_IDENTITY_REFUSAL = "maintainer task identity cannot be verified from the payload alone"

#: ``reconcile`` finding kinds.
FINDING_ISSUE_WITHOUT_RECORD = "issue-without-record"
FINDING_RECORD_ISSUE_MISSING = "record-issue-missing"
FINDING_RECORD_ENVELOPE_INVALID = "record-envelope-invalid"
FINDING_RECORD_WITHOUT_ISSUE = "record-without-issue-reference"
FINDING_RECORD_ISSUE_MISMATCH = "record-issue-mismatch"
FINDING_TASK_ID_DUPLICATED = "task-id-duplicated"
FINDING_CURSOR_WITHOUT_RECORD = "cursor-without-record"

FINDING_KINDS: tuple[str, ...] = (
    FINDING_ISSUE_WITHOUT_RECORD,
    FINDING_RECORD_ISSUE_MISSING,
    FINDING_RECORD_ENVELOPE_INVALID,
    FINDING_RECORD_WITHOUT_ISSUE,
    FINDING_RECORD_ISSUE_MISMATCH,
    FINDING_TASK_ID_DUPLICATED,
    FINDING_CURSOR_WITHOUT_RECORD,
)

#: What an operator should do about one BLOCKED intent, per machine reason.
_BLOCK_ACTIONS: Mapping[str, str] = {
    "caller-blocked": "fix the condition named in the ledger detail, then resolve the block explicitly",
    "claim-conflict": (
        "inspect the ledger and the issue tracker; resolve the block explicitly once it is clear"
    ),
    "content-changed": (
        "the payload changed after its identity was recorded: inspect the issue and resolve the "
        "block explicitly; never re-create the issue"
    ),
    "create-body-mismatch": "read the issue back by hand; do not re-create it, resolve the block explicitly",
    "create-failed": "the issue creation failed: check the tracker, then resolve the block explicitly",
    "create-outcome-unknown": (
        "a create request may have reached GitHub: search the tracker for the task id before deciding; "
        "never re-run blindly"
    ),
    "issue-not-visible": "wait for the tracker/API to see the issue, then resolve the block explicitly",
    "issue-number-unknown": "find the issue by its task id, then resolve the block with that number",
    "marker-number-mismatch": (
        "two issues may carry this task id: inspect both, then resolve the block explicitly"
    ),
    "verify-failed": "read the issue body by hand, then resolve the block explicitly",
}
#: Fallback for a block written by a store that predates a reason (or a future reason).
_DEFAULT_BLOCK_ACTION = "resolve the BLOCKED intent explicitly (operator decision) before the next --apply"

_ISSUE_URL_NUMBER_RE = re.compile(r"/issues/([0-9]+)$")


# --------------------------------------------------------------------------
# small value objects
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class StreamTarget:
    """One ``(upstream, ref, stream)`` projection target.

    ``ref`` is ``None`` when the configuration says ``ref = "default"`` and the ledger has no
    row for that upstream yet, so the branch cannot be learned without a network call.
    """

    upstream_id: str
    repository: str
    ref: str | None
    stream: str


@dataclass(frozen=True, slots=True)
class _LedgerRows:
    """The read-only slice of a ledger the projections need (one consistent collection pass)."""

    intents: Mapping[str, Intent]
    records: tuple[Record, ...]
    triples: frozenset[tuple[str, str, str]]

    @property
    def record_ids(self) -> frozenset[str]:
        return frozenset(record.task_id for record in self.records)

    @property
    def blocked(self) -> tuple[Intent, ...]:
        return tuple(
            sorted(
                (intent for intent in self.intents.values() if intent.state == "abandoned"),
                key=lambda intent: intent.task_id,
            )
        )


def _collect(ledger: Ledger | None) -> _LedgerRows:
    """Collect every row a projection may show, through the public ledger protocol only.

    ``pending_intents`` covers ``pending``/``creating``/``created`` plus verified intents that
    have no disposition yet; ``blocked_intents`` covers ``abandoned``; the remaining verified
    intents are reached through their disposition records.  The protocol exposes no snapshot or
    transaction read, so this is a handful of independent reads: a writer running *between* them
    can show up as a slightly newer or older view (for example an intent that moved to
    ``verified`` after the pending read and before the record read).  Every individual read is
    consistent and read-only; the aggregate is recent, not atomic.  A caller that needs an
    atomic gate uses ``scan`` or retries the projection.
    """
    if ledger is None:
        return _LedgerRows(intents={}, records=(), triples=frozenset())
    intents: dict[str, Intent] = {}
    for intent in ledger.pending_intents():
        intents[intent.task_id] = intent
    for intent in ledger.blocked_intents():
        intents[intent.task_id] = intent
    records = tuple(ledger.list_records())
    for record in records:
        if record.task_id in intents:
            continue
        intent = ledger.get_intent(record.task_id)
        if intent is not None:
            intents[record.task_id] = intent
    triples = {(intent.repo, intent.ref, intent.stream) for intent in intents.values()}
    triples.update((record.repo, record.ref, record.stream) for record in records)
    return _LedgerRows(intents=intents, records=records, triples=frozenset(triples))


def _targets(
    config: Config, triples: frozenset[tuple[str, str, str]]
) -> tuple[list[StreamTarget], tuple[tuple[str, str, str], ...]]:
    """Enumerate the projection targets and the ledger rows the configuration does not cover."""
    targets: list[StreamTarget] = []
    covered: set[tuple[str, str, str]] = set()
    for upstream in config.upstreams:
        if upstream.ref == "default":
            learned = sorted({ref for (repo, ref, _stream) in triples if repo == upstream.repository})
            refs: list[str | None] = list(learned) or [None]
        else:
            refs = [upstream.ref]
        for ref in refs:
            for stream in upstream.track:
                if stream not in TRACK_VALUES:  # pragma: no cover - validated by config
                    continue
                targets.append(StreamTarget(upstream.id, upstream.repository, ref, stream))
                if ref is not None:
                    covered.add((upstream.repository, ref, stream))
    unconfigured = tuple(sorted(triples - covered))
    return targets, unconfigured


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------
def status(config: Config, ledger: Ledger | None) -> dict[str, Any]:
    """Project the recorded state of every configured upstream/stream (read-only).

    ``ledger=None`` means "no state yet" (no local ledger file, or a dry-run caller with no
    state): the configuration is still projected, every counter is zero, and the ledger
    section says so.  The returned dict is the documented ``status --json`` shape.
    """
    if not isinstance(config, Config):
        raise ConfigError("status requires a validated Config", detail=type(config).__name__)
    rows = _collect(ledger)
    targets, unconfigured = _targets(config, rows.triples)

    intents_by_key: dict[tuple[str, str, str], list[Intent]] = {}
    for intent in rows.intents.values():
        intents_by_key.setdefault((intent.repo, intent.ref, intent.stream), []).append(intent)
    record_ids_by_key: dict[tuple[str, str, str], set[str]] = {}
    for record in rows.records:
        record_ids_by_key.setdefault((record.repo, record.ref, record.stream), set()).add(record.task_id)

    totals_intents = {state: 0 for state in INTENT_STATE_ORDER}
    total_streams = 0
    total_records = 0
    total_blocked = 0
    upstream_views: list[dict[str, Any]] = []
    for upstream in config.upstreams:
        stream_views: list[dict[str, Any]] = []
        for target in targets:
            if target.upstream_id != upstream.id:
                continue
            key = (target.repository, target.ref, target.stream)
            stream_view = _stream_status(
                ledger,
                intents_by_key.get(key, []) if target.ref is not None else [],
                record_ids_by_key.get(key, set()) if target.ref is not None else set(),
                target,
            )
            stream_views.append(stream_view)
            total_streams += 1
            total_records += stream_view["records"]
            total_blocked += len(stream_view["blocked"])
            for state in INTENT_STATE_ORDER:
                totals_intents[state] += stream_view["intents"][state]
        upstream_views.append(
            {
                "id": upstream.id,
                "repository": upstream.repository,
                "ref": upstream.ref,
                "ref_kind": upstream.ref_kind,
                "streams": stream_views,
            }
        )

    notes = _status_notes(config, unconfigured)
    return {
        "report_version": REPORT_VERSION,
        "command": "status",
        "ok": True,
        "repository": config.repository,
        "config_path": None if config.config_path is None else str(config.config_path),
        "state_mode": config.state_mode,
        "scan_owner": config.scan_owner,
        "execution_owner": config.execution_owner,
        "ledger": _ledger_view(config, ledger, rows),
        "lease": _lease_view(config, ledger),
        "upstreams": upstream_views,
        "unconfigured_state": [
            {"repository": repository, "ref": ref, "stream": stream}
            for repository, ref, stream in unconfigured
        ],
        "totals": {
            "upstreams": len(upstream_views),
            "streams": total_streams,
            "intents": totals_intents,
            "records": total_records,
            "blocked": total_blocked,
            "unconfigured_streams": len(unconfigured),
        },
        "notes": notes,
    }


def _stream_status(
    ledger: Ledger | None,
    intents: list[Intent],
    recorded_ids: set[str],
    target: StreamTarget,
) -> dict[str, Any]:
    """One stream's projection: cursor, intent counters, record count, blocks, next action."""
    if ledger is None:
        cursor = None
        cursor_state = CURSOR_NONE
    elif target.ref is None:
        cursor = None
        cursor_state = CURSOR_NOT_OBSERVABLE
    else:
        cursor = ledger.get_cursor(target.repository, target.ref, target.stream)
        cursor_state = CURSOR_RECORDED if cursor is not None else CURSOR_NONE

    counts = {state: 0 for state in INTENT_STATE_ORDER}
    blocked: list[dict[str, Any]] = []
    for intent in sorted(intents, key=lambda item: item.task_id):
        counts[intent.state] = counts.get(intent.state, 0) + 1
        if intent.state == "abandoned":
            blocked.append(
                {
                    "task_id": intent.task_id,
                    "event_id": intent.event_id,
                    "reason": intent.reason or "blocked",
                    "detail": intent.reason_detail,
                    "next_action": _block_action(intent.reason),
                }
            )
    unrecorded_verified = sum(
        1 for intent in intents if intent.state == "verified" and intent.task_id not in recorded_ids
    )
    return {
        "stream": target.stream,
        "ref": target.ref,
        "observed": cursor_state != CURSOR_NOT_OBSERVABLE,
        "cursor": None if cursor is None else cursor.to_dict(),
        "cursor_state": cursor_state,
        "intents": counts,
        "unrecorded_verified": unrecorded_verified,
        "records": len(recorded_ids),
        "blocked": blocked,
        "next_action": _stream_next_action(counts, unrecorded_verified, blocked, cursor_state),
    }


def _block_action(reason: str | None) -> str:
    """The operator action suggested for one BLOCKED reason."""
    if reason is None:
        return _DEFAULT_BLOCK_ACTION
    return _BLOCK_ACTIONS.get(reason, _DEFAULT_BLOCK_ACTION)


def _stream_next_action(
    counts: Mapping[str, int],
    unrecorded_verified: int,
    blocked: list[dict[str, Any]],
    cursor_state: str,
) -> str | None:
    """The single next action a local operator should take for one stream, or ``None``."""
    if blocked:
        return blocked[0]["next_action"]
    outstanding = counts.get("pending", 0) + counts.get("creating", 0) + counts.get("created", 0)
    if outstanding:
        return "run `scan --apply` to finish the outstanding create/verify step(s)"
    if unrecorded_verified:
        return "run `scan --apply` to write the missing disposition record(s)"
    if cursor_state == CURSOR_NOT_OBSERVABLE:
        return "run `scan --dry-run` to observe this stream (the default branch ref is resolved by a scan)"
    return None


def _ledger_view(
    config: Config,
    ledger: Ledger | None,
    rows: _LedgerRows | None = None,
) -> dict[str, Any]:
    """The ledger backend projection (``available`` is ``False`` without a ledger).

    ``state`` makes the three read outcomes distinguishable: ``not-initialised`` (no local
    file / no remote document; ``available`` stays ``False``), ``empty`` (initialised, but no
    intents and no records — cursors may exist) and ``ready`` (at least one intent or record).
    Only ``ready`` may be consumed as a complete projection.  A **read failure** raises before
    anything is returned, so a failed command never carries a state: it is not an empty ledger.

    ``rows`` is the collection pass the caller already performed (``status``); when omitted the
    view reads the rows it needs itself.
    """
    if ledger is None or not ledger.initialised:
        path = "the local ledger file" if config.state_mode == "local" else "the upstream-state ref"
        return {
            "available": False,
            "backend": None,
            "executor_mode": None,
            "revision": None,
            "message": f"no state yet: {path} does not exist; run `scan --apply` to establish it",
            "state": LEDGER_NOT_INITIALISED,
        }
    projected = _collect(ledger) if rows is None else rows
    return {
        "available": True,
        "backend": ledger.name,
        "executor_mode": ledger.executor_mode,
        "revision": ledger.revision,
        "message": None,
        "state": LEDGER_READY if (projected.intents or projected.records) else LEDGER_EMPTY,
    }


def _lease_view(config: Config, ledger: Ledger | None) -> dict[str, Any]:
    """The writer-lease projection: honest about what a read-only view cannot see."""
    return {
        "observable": False,
        "state": LEASE_NOT_OBSERVABLE,
        "held": None,
        "executor_mode": None if ledger is None else ledger.executor_mode,
        "execution_owner": config.execution_owner,
        "scan_owner": config.scan_owner,
        "message": (
            "writer leases are readable only by the writer that holds them (the ledger protocol "
            "has no lease read), and a read-only projection must not take the writer lock; use a "
            "`scan` run to observe live lease state"
        ),
    }


def _status_notes(config: Config, unconfigured: tuple[tuple[str, str, str], ...]) -> list[str]:
    """Operator-facing notes about the configuration/state combination.

    ``scan_owner`` and ``execution_owner`` are independent roles, so they get independent
    notes: an executor note keyed on ``execution_owner`` only, and a scanner note keyed on
    ``scan_owner`` only.  Reporting one owner's consequence as the other's was the
    conflation the role fix removed (a cloud scanner no longer means a cloud executor).
    """
    notes: list[str] = []
    if config.execution_owner == "cloud":
        notes.append(
            "this queue is owned by the cloud executor (execution_owner = 'cloud'): a local "
            "machine may project state (`status`/`export`/`reconcile`) but must not claim tasks"
        )
    elif config.execution_owner == "disabled":
        notes.append(
            "execution_owner = 'disabled': no executor is authorized to claim this queue; set it "
            "to 'local' (or 'cloud') before a consumer runs"
        )
    if config.scan_owner == "cloud":
        notes.append(
            "scan_owner = 'cloud': a local `scan --apply` is refused; the scan runs through the "
            "reusable workflow (the read-only projections and `scan --dry-run` stay available)"
        )
    if config.state_mode == "remote":
        notes.append(
            "state_mode is 'remote': `export` recovers every recorded payload from the target "
            "repository issues and proves its digest against the upstream-state document; the "
            "other projections read the same document"
        )
    if unconfigured:
        notes.append(
            f"{len(unconfigured)} recorded (repository, ref, stream) triple(s) are not covered by "
            "the configuration; see `unconfigured_state`"
        )
    return notes


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ExportResult:
    """The recorded contract tasks plus an explicit account of what was not exported."""

    repository: str
    tasks: tuple[dict[str, Any], ...]
    skipped: tuple[dict[str, Any], ...]
    ledger_available: bool = True
    ledger_state: str = LEDGER_NOT_INITIALISED

    def lines(self) -> Iterator[str]:
        """One canonical JSON object per yielded *line* (each one newline-terminated).

        ``export --format jsonl`` is a line protocol: the newline is part of the projection, so
        a consumer that reads stdin line by line receives exactly one task per line and the
        concatenation of all yields is a valid JSONL document for
        :func:`~upstream_sync.taskgen.parse_jsonl`.
        """
        for task in self.tasks:
            yield contracts.dumps_canonical(task) + "\n"

    def as_dict(self) -> dict[str, Any]:
        """The documented ``export --format json`` shape."""
        return {
            "report_version": REPORT_VERSION,
            "command": "export",
            "ok": True,
            "repository": self.repository,
            "ledger_available": self.ledger_available,
            "ledger_state": self.ledger_state,
            "task_count": len(self.tasks),
            "tasks": [dict(task) for task in self.tasks],
            "skipped_count": len(self.skipped),
            "skipped": [dict(item) for item in self.skipped],
        }


def export_tasks(
    config: Config,
    ledger: Ledger | None,
    client: GitHubClient | None = None,
) -> ExportResult:
    """Every recorded contract task of the target repository, in ledger order.

    ``client`` is only used with ``state_mode = "remote"``: the payload then comes from the
    target repository issue the trusted remote record points at, so the export needs the
    issues of ``config.repository``.  It is an optional argument rather than a second command
    so both backends keep returning the same :class:`ExportResult`.

    The result also carries ``ledger_state``.  An empty task list from a ledger that is
    ``empty`` or ``not-initialised`` must not be consumed as "every task was processed"; the
    CLI prints the not-initialised warning on stderr for a JSONL export.
    """
    if not isinstance(config, Config):
        raise ConfigError("export requires a validated Config", detail=type(config).__name__)
    if ledger is None:
        return ExportResult(config.repository, (), (), ledger_available=False)
    if config.state_mode == "remote":
        result = _export_remote(config, ledger, client)
    else:
        result = _export_local(config, ledger)
    state = _export_ledger_state(ledger, result)
    # ``ledger_available`` and ``ledger_state`` state the same fact, so they never disagree:
    # an absent local file or a missing remote document is "not available" in both commands.
    return replace(result, ledger_available=state != LEDGER_NOT_INITIALISED, ledger_state=state)


def _export_ledger_state(ledger: Ledger, result: ExportResult) -> str:
    """Classify the ledger an export just read, using the reads it already performed.

    A record always surfaces as a task or a reported skip, so an empty result means "no
    records"; the remaining question is whether the initialised ledger holds an intent (a
    pending/in-flight task or a block), which the protocol's two intent readers answer.
    """
    if not ledger.initialised:
        return LEDGER_NOT_INITIALISED
    if result.tasks or result.skipped:
        return LEDGER_READY
    if ledger.pending_intents() or ledger.blocked_intents():
        return LEDGER_READY
    return LEDGER_EMPTY


def _export_local(config: Config, ledger: Ledger) -> ExportResult:
    """The unchanged local path: the payload comes from the trusted local intent."""
    tasks: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in ledger.list_records():
        intent = ledger.get_intent(record.task_id)
        if intent is None:
            raise StoreCorruptionError(
                "a disposition record has no intent",
                detail=f"{record.task_id}: the record cannot be verified, so nothing is exported",
            )
        payload = intent.payload
        if payload is None:
            raise StateError(
                "the recorded task payload is not available in this ledger",
                detail=(
                    f"{record.task_id}: only its digest is stored, so the record cannot be verified "
                    "here (a local ledger always stores the payload, so this is corruption)"
                ),
            )
        materialised = dict(payload)
        source = materialised.get("source")
        if source == taskgen.SOURCE_MAINTAINER:
            skipped.append(
                _skip(
                    record.task_id,
                    SKIP_MAINTAINER,
                    "a maintainer task's id can only be verified with a trusted key this milestone "
                    "does not have",
                )
            )
            continue
        if source != taskgen.SOURCE_UPSTREAM:
            raise ContractError(
                "the recorded task has an unknown source",
                detail=f"{record.task_id}: {source!r} is not a contract source",
            )
        if materialised.get("repository") != config.repository:
            skipped.append(
                _skip(
                    record.task_id,
                    SKIP_FOREIGN,
                    f"the task targets {materialised.get('repository')!r}, not {config.repository!r}",
                )
            )
            continue
        if intent.state != "verified":
            skipped.append(
                _skip(
                    record.task_id,
                    SKIP_NOT_VERIFIED,
                    f"its intent is {intent.state!r}; only a verified intent's issue counts as recorded",
                )
            )
            continue
        stored_digest = payload_digest(materialised)
        if stored_digest != intent.payload_digest:
            raise ContractError(
                "the stored payload no longer matches its recorded digest",
                detail=(
                    f"{record.task_id}: payload digest {stored_digest[:12]}… != recorded "
                    f"{intent.payload_digest[:12]}…"
                ),
            )
        contracts.validate(materialised, "task")
        contracts.verify_task_identity(materialised)
        if materialised["task_id"] != record.task_id:
            raise ContractError(
                "the stored payload identity does not match its record",
                detail=f"{record.task_id}: payload says {materialised['task_id']}",
            )
        if record.task_id in seen:  # pragma: no cover - records are keyed by task id
            raise ContractError("duplicate task_id in the ledger", detail=record.task_id)
        seen.add(record.task_id)
        tasks.append(materialised)
    return ExportResult(config.repository, tuple(tasks), tuple(skipped))


def _export_remote(
    config: Config,
    ledger: Ledger,
    client: GitHubClient | None,
) -> ExportResult:
    """Recover every recorded payload from the target's issues and prove the whole chain.

    The remote document is **one snapshot**: the record list, the intents and the issue walk are
    all bound to one revision, and the revision is read again after the walk.  If it moved, the
    attempt restarted (at most :data:`EXPORT_ATTEMPTS`, with the ledger's bounded backoff)
    instead of mixing two revisions; when it keeps moving the failure is a retryable
    :class:`~upstream_sync.errors.StateError`.

    The snapshot is assembled from independent ``GET``s and bracketed by
    :attr:`~upstream_sync.ledger.Ledger.revision`, which is monotonic for ledger **content**: a
    writer lease taken while the export runs does not move the revision and is explicitly not
    claimed to be observable here (the consumer re-verifies the task at claim time).  A writer
    that bypasses the ledger API to change content without bumping the revision is out of
    contract; changing the payload without changing its digest is impossible.

    Nothing is printed here: the caller receives a complete :class:`ExportResult` or an
    exception, so a failure can never leave a partial task stream on stdout.
    """
    if client is None:
        raise ConfigError(
            "export from remote state requires a GitHub client",
            detail="the payload is recovered from the target repository's issues",
        )
    for attempt in range(1, EXPORT_ATTEMPTS + 1):
        revision = ledger.revision
        records = tuple(ledger.list_records())
        intents = {record.task_id: ledger.get_intent(record.task_id) for record in records}
        issues = _issue_index(client, config.repository)
        if ledger.revision == revision:
            return _verify_remote_records(config, records, intents, issues)
        if attempt < EXPORT_ATTEMPTS:
            _pause(ledger, attempt)
    raise StateError(
        "the ledger changed during export; run again",
        detail=(
            f"the remote document moved under {EXPORT_ATTEMPTS} consecutive reads of "
            f"{config.repository}'s state ref; nothing was exported, so the stream cannot be "
            "mistaken for a complete snapshot"
        ),
    )


def _verify_remote_records(
    config: Config,
    records: tuple[Record, ...],
    intents: Mapping[str, Intent | None],
    issues: Mapping[int, IssueInfo],
) -> ExportResult:
    """Run the verification chain over one coherent snapshot (any failure is fatal).

    The **record** is the carrier: the issue number comes from its evidence
    (:func:`_recorded_issue_number`), never from ``intent.issue_number``.  The intent's issue
    fields are verification bookkeeping written by the scanner at the same time; they are not
    consulted to locate the carrier, so a pair that disagrees cannot redirect the export to
    another issue (the record is the authority for "which issue the ledger recorded").
    """
    tasks: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        task_id = record.task_id
        intent = intents.get(task_id)
        if intent is None:
            raise StoreCorruptionError(
                "a disposition record has no intent",
                detail=f"{task_id}: the record cannot be verified, so nothing is exported",
            )
        if intent.state != "verified":
            skipped.append(
                _skip(
                    task_id,
                    SKIP_NOT_VERIFIED,
                    f"its intent is {intent.state!r}; only a verified intent's issue counts as recorded",
                )
            )
            continue
        if intent.verified_at is None or intent.body_digest is None:
            raise StoreCorruptionError(
                "a verified remote intent records no verification evidence",
                detail=f"{task_id}: a verified intent must carry verified_at and body_digest",
            )
        number = _recorded_issue_number(record)
        if number is None:
            raise StoreCorruptionError(
                "the disposition record carries no issue number or issue URL",
                detail=f"{task_id}: the record cannot be associated with an issue",
            )
        issue = issues.get(number)
        if issue is None:
            raise StateError(
                "the recorded issue is missing from the tracker",
                detail=(
                    f"{task_id}: {config.repository}#{number} is not returned by a complete issue "
                    "walk; nothing was exported"
                ),
            )
        if not _is_canonical_issue_url(issue.html_url, config.repository, number):
            raise StateError(
                "the recorded issue is not the canonical issue of the target repository",
                detail=(
                    f"{task_id}: the record points at {config.repository}#{number} but the issue "
                    f"reports {issue.html_url!r}; expected exactly "
                    f"https://github.com/{config.repository}/issues/{number} (GitHub canonical)"
                ),
            )
        if issue.state == "closed":
            skipped.append(
                _skip(
                    task_id,
                    SKIP_ISSUE_CLOSED,
                    f"the recorded issue {config.repository}#{number} is closed; a closed task is "
                    "not re-executed",
                )
            )
            continue
        if issue.state != "open":
            raise StateError(
                "the recorded issue has an unverifiable state",
                detail=(
                    f"{task_id}: {config.repository}#{number} reports state {issue.state!r}; only "
                    "'open' may be exported and 'closed' is a skip"
                ),
            )
        materialised = _recover_remote_payload(issue, config, intent, task_id)
        if materialised is None:
            skipped.append(
                _skip(
                    task_id,
                    SKIP_MAINTAINER,
                    "a maintainer task's id can only be verified with a trusted key this milestone "
                    "does not have",
                )
            )
            continue
        source = materialised.get("source")
        if source == taskgen.SOURCE_MAINTAINER:
            skipped.append(
                _skip(
                    task_id,
                    SKIP_MAINTAINER,
                    "a maintainer task's id can only be verified with a trusted key this milestone "
                    "does not have",
                )
            )
            continue
        if source != taskgen.SOURCE_UPSTREAM:
            raise ContractError(
                "the recorded task has an unknown source",
                detail=f"{task_id}: {source!r} is not a contract source",
            )
        if materialised.get("repository") != config.repository:
            skipped.append(
                _skip(
                    task_id,
                    SKIP_FOREIGN,
                    f"the task targets {materialised.get('repository')!r}, not {config.repository!r}",
                )
            )
            continue
        recovered_digest = payload_digest(materialised)
        if recovered_digest != intent.payload_digest:
            raise ContractError(
                "the recovered payload no longer matches its recorded digest",
                detail=(
                    f"{task_id}: payload digest {recovered_digest[:12]}… != recorded "
                    f"{intent.payload_digest[:12]}…"
                ),
            )
        _require_remote_identity(record, materialised)
        if record.task_id in seen:  # pragma: no cover - records are keyed by task id
            raise ContractError("duplicate task_id in the ledger", detail=record.task_id)
        seen.add(record.task_id)
        tasks.append(materialised)
    return ExportResult(config.repository, tuple(tasks), tuple(skipped))


def _issue_index(client: GitHubClient, repository: str) -> dict[int, IssueInfo]:
    """Every issue of ``repository`` by number (all states, complete pagination, PRs excluded).

    The walk is complete to exhaustion: a pagination loop raises in the client instead of
    returning a short list, so "the issue is missing" cannot be a truncated page.  Only one
    issue per number exists, and only the number a trusted record points at is a carrier; a
    second issue carrying the same task id is ignored here (``reconcile`` reports it).
    """
    index: dict[int, IssueInfo] = {}
    for issue in client.iter_issues(repository, state="all"):
        if issue.is_pull_request:
            continue
        index[issue.number] = issue
    return index


def _recover_remote_payload(
    issue: IssueInfo,
    config: Config,
    intent: Intent,
    task_id: str,
) -> dict[str, Any] | None:
    """Prove the issue body is still the verified body and parse the envelope.

    ``digest_text`` is the drift anchor the trusted scanner recorded when it verified the issue,
    so an edited body — one character anywhere, inside or outside the envelope — is refused
    before the parser ever sees it.  A body that hashes correctly is then parsed by the
    authoritative parser.  A maintainer envelope (whose id cannot be verified without a trusted
    key) returns ``None``: the caller reports the ruled ``maintainer-source`` skip instead of
    trusting it.

    The parser is called without ``expected_repository`` on purpose: the payload's target is
    checked by the caller so that a body naming another repository is the ruled
    ``foreign-repository`` skip, exactly like the local path, instead of a parser error.
    """
    body = issue.body or ""
    body_digest = digest_text(body)
    if body_digest != intent.body_digest:
        raise ContractError(
            "the recorded issue body no longer matches its verified digest",
            detail=(
                f"{task_id}: {config.repository}#{issue.number} body digest "
                f"{body_digest[:12]}… != recorded {str(intent.body_digest)[:12]}…; the issue was "
                "edited after it was verified"
            ),
        )
    try:
        return taskgen.parse_issue_body(body)
    except ContractError as exc:
        if exc.message == _MAINTAINER_IDENTITY_REFUSAL:
            return None
        raise ContractError(
            "the recorded issue body is not a valid task envelope",
            detail=f"{task_id}: {config.repository}#{issue.number}: {exc.message}",
        ) from exc


def _require_remote_identity(record: Record, materialised: Mapping[str, Any]) -> None:
    """The contract/identity step of the chain: schema, recomputed id, and the record's id."""
    contracts.validate(materialised, "task")
    contracts.verify_task_identity(materialised)
    if materialised["task_id"] != record.task_id:
        raise ContractError(
            "the issue envelope identity does not match its record",
            detail=f"{record.task_id}: the envelope carries {materialised['task_id']}",
        )


def _pause(ledger: Ledger, attempt: int) -> None:
    """Sleep the ledger's bounded CAS backoff before re-reading the changed document."""
    backoff = getattr(ledger, "backoff", None)
    delay = float(backoff(attempt)) if callable(backoff) else 0.0
    if delay > 0:
        time.sleep(delay)


def export_jsonl(
    config: Config,
    ledger: Ledger | None,
    client: GitHubClient | None = None,
) -> Iterator[str]:
    """One contract task per line for every recorded task, in ledger order."""
    return export_tasks(config, ledger, client).lines()


def _skip(task_id: str, reason: str, detail: str) -> dict[str, Any]:
    """One reported (never silent) export skip."""
    return {"task_id": task_id, "reason": reason, "detail": detail}


# --------------------------------------------------------------------------
# reconcile
# --------------------------------------------------------------------------
def reconcile(
    config: Config,
    ledger: Ledger | None,
    client: GitHubClient | None,
) -> dict[str, Any]:
    """Report drift between the ledger and the target repository's issues (never repairs it).

    ``ledger=None`` is "no state yet": there is nothing to compare, so no finding is invented
    and no network call is made.  With a ledger, every issue of the target repository is read
    once (all states, complete pagination) and compared with the disposition records and
    cursors.  The result's ``exit_code`` is ``6`` when at least one finding exists.
    """
    if not isinstance(config, Config):
        raise ConfigError("reconcile requires a validated Config", detail=type(config).__name__)
    checked: dict[str, int] = {
        "issues": 0,
        "task_issues": 0,
        "unparseable_issues": 0,
        "records": 0,
        "cursors": 0,
    }
    ledger_view = _ledger_view(config, ledger)
    if ledger is None:
        return _reconcile_result(
            config,
            ledger_view,
            findings=[],
            checked=checked,
            message="no ledger yet; nothing to reconcile",
        )
    if client is None:
        raise ConfigError(
            "reconcile requires a GitHub client",
            detail="comparison needs the target repository's issues",
        )

    rows = _collect(ledger)
    carriers: dict[str, list[int]] = {}
    unparseable: set[int] = set()
    parsed_numbers: set[int] = set()
    for issue in client.iter_issues(config.repository, state="all"):
        if issue.is_pull_request:
            continue
        checked["issues"] += 1
        try:
            payload = taskgen.parse_issue_body(issue.body or "", expected_repository=config.repository)
        except ContractError:
            # Hostile, edited or non-task body: it has no identity this tool may trust.
            unparseable.add(issue.number)
            continue
        checked["task_issues"] += 1
        parsed_numbers.add(issue.number)
        carriers.setdefault(payload["task_id"], []).append(issue.number)
    checked["unparseable_issues"] = len(unparseable)
    checked["records"] = len(rows.records)
    findings: list[dict[str, Any]] = []

    for record in rows.records:
        findings.extend(
            _record_findings(
                record,
                carriers=carriers,
                unparseable=unparseable,
                known_issue_numbers=parsed_numbers | unparseable,
            )
        )

    recorded_ids = rows.record_ids
    for task_id in sorted(carriers):
        numbers = sorted(carriers[task_id])
        if len(numbers) > 1:
            findings.append(
                _finding(
                    FINDING_TASK_ID_DUPLICATED,
                    f"{len(numbers)} issues carry {task_id}: {numbers}",
                    "keep one issue, close the duplicates by hand and record which one the ledger owns",
                    task_id=task_id,
                    issue_number=numbers[0],
                )
            )
        if task_id in recorded_ids:
            continue
        intent = ledger.get_intent(task_id)
        if intent is not None:
            # The ledger knows the task id but has no disposition record: this is the crash
            # window between ``verify`` and ``record``.  The next ``scan --apply`` recovers the
            # lost record (``ScanDriver.recover_records``), so the issue is reported as a
            # warning instead of an unknown-id error — but it is reported, because a
            # "reconcile is clean" gate must not hide a task whose disposition was lost.
            findings.append(
                _finding(
                    FINDING_ISSUE_WITHOUT_RECORD,
                    f"{config.repository}#{numbers[0]} carries {task_id} but the ledger has no "
                    f"disposition record for it (its intent is {intent.state!r})",
                    "run `scan --apply`; it recovers the lost disposition record",
                    task_id=task_id,
                    issue_number=numbers[0],
                    severity="warning",
                )
            )
            continue
        findings.append(
            _finding(
                FINDING_ISSUE_WITHOUT_RECORD,
                f"{config.repository}#{numbers[0]} carries {task_id} but the ledger has no record of it",
                "inspect the issue: the ledger that filed it is missing, or it came from another "
                "state directory; never delete it automatically",
                task_id=task_id,
                issue_number=numbers[0],
            )
        )

    targets, _unconfigured = _targets(config, rows.triples)
    for repository, ref, stream in sorted({(t.repository, t.ref, t.stream) for t in targets if t.ref}):
        cursor = ledger.get_cursor(repository, ref, stream)
        if cursor is None:
            continue
        checked["cursors"] += 1
        if not cursor.event_id:
            continue
        if cursor.position == 0:
            # A first baseline / release floor pins the cursor at position 0 with the event it
            # stopped at and no disposition record (``scan --apply --pin-head``).  It is a
            # baseline marker, not an event the ledger forgot: real event cursors are >= 1
            # (``ScanDriver.plan`` numbers planned events from ``cursor.position + 1``).
            continue
        accounted = any(
            record.repo == repository
            and record.ref == ref
            and record.stream == stream
            and record.event_id == cursor.event_id
            for record in rows.records
        )
        if accounted:
            continue
        findings.append(
            _finding(
                FINDING_CURSOR_WITHOUT_RECORD,
                (
                    f"the {stream} cursor of {repository} {ref} points at {cursor.event_id} "
                    "but no disposition record accounts for that event"
                ),
                "inspect the ledger: either the disposition write was lost or the cursor was "
                "advanced by hand; re-run `scan --apply` only after the state is understood",
                event_id=cursor.event_id,
            )
        )

    findings.sort(
        key=lambda item: (
            item["kind"],
            item["task_id"] or "",
            item["issue_number"] if item["issue_number"] is not None else 0,
        )
    )
    message = (
        "no drift detected; nothing was written"
        if not findings
        else f"{len(findings)} drift finding(s); reconcile never repairs them"
    )
    return _reconcile_result(config, ledger_view, findings=findings, checked=checked, message=message)


def _record_findings(
    record: Record,
    *,
    carriers: Mapping[str, list[int]],
    unparseable: set[int],
    known_issue_numbers: set[int],
) -> list[dict[str, Any]]:
    """Drift findings for one disposition record.

    A record that points at no issue at all (neither ``issue_number`` nor ``issue_url``
    evidence) is reported on its own, whether or not some issue happens to carry the task id:
    the record is the thing that cannot be verified, and a carrier does not repair it.
    """
    findings: list[dict[str, Any]] = []
    numbers = carriers.get(record.task_id, [])
    recorded_number = _recorded_issue_number(record)
    if recorded_number is None:
        findings.append(
            _finding(
                FINDING_RECORD_WITHOUT_ISSUE,
                f"the record of {record.task_id} carries no issue number or issue URL",
                "recover the issue number from the tracker and resolve it by hand; the record "
                "cannot be verified automatically",
                task_id=record.task_id,
                event_id=record.event_id,
            )
        )
    if not numbers:
        if recorded_number is not None and recorded_number not in known_issue_numbers:
            findings.append(
                _finding(
                    FINDING_RECORD_ISSUE_MISSING,
                    f"the record of {record.task_id} points at issue #{recorded_number}, which the "
                    "tracker does not return",
                    "check whether the issue was deleted or transferred; do not re-create it blindly",
                    task_id=record.task_id,
                    recorded_issue_number=recorded_number,
                    event_id=record.event_id,
                )
            )
        elif recorded_number is not None and recorded_number in unparseable:
            findings.append(
                _finding(
                    FINDING_RECORD_ENVELOPE_INVALID,
                    f"the issue #{recorded_number} recorded for {record.task_id} exists but its "
                    "envelope no longer parses to that task id",
                    "restore the machine envelope from the ledger's payload, or resolve the record "
                    "by hand; nothing was changed",
                    task_id=record.task_id,
                    issue_number=recorded_number,
                    recorded_issue_number=recorded_number,
                    event_id=record.event_id,
                )
            )
        elif recorded_number is not None:
            findings.append(
                _finding(
                    FINDING_RECORD_ENVELOPE_INVALID,
                    f"the issue #{recorded_number} recorded for {record.task_id} does not carry "
                    "that task id any more",
                    "inspect the edit history of the issue; never re-create the task before the "
                    "ledger and the tracker agree",
                    task_id=record.task_id,
                    issue_number=recorded_number,
                    recorded_issue_number=recorded_number,
                    event_id=record.event_id,
                )
            )
    elif recorded_number is not None and recorded_number not in numbers:
        findings.append(
            _finding(
                FINDING_RECORD_ISSUE_MISMATCH,
                f"the record of {record.task_id} says issue #{recorded_number} but the id is "
                f"carried by {sorted(numbers)}",
                "decide which issue owns the task by hand; the ledger and the tracker disagree",
                task_id=record.task_id,
                issue_number=sorted(numbers)[0],
                recorded_issue_number=recorded_number,
                event_id=record.event_id,
            )
        )
    return findings


def _recorded_issue_number(record: Record) -> int | None:
    """The issue number a record points at (``issue_number`` evidence, else the URL's number).

    This is the **carrier** of the task: ``export`` looks the payload up by this number only.  The
    intent's ``issue_number``/``issue_url`` are not consulted here, so a lagging or disagreeing
    copy in the intent cannot redirect the export to another issue (the record is the authority
    for what the ledger recorded).
    """
    value = record.evidence.get("issue_number")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    url = record.evidence.get("issue_url")
    if isinstance(url, str):
        match = _ISSUE_URL_NUMBER_RE.search(url)
        if match is not None:
            return int(match.group(1))
    return None


def _is_canonical_issue_url(value: object, repository: str, number: int) -> bool:
    """Whether ``value`` is exactly ``https://github.com/{repository}/issues/{number}``.

    GitHub's ``html_url`` is the API-canonical form, so the association check is stricter than
    "the owner/repo string matches": the scheme, the fixed host, the ``/issues/`` segment and the
    recorded number are all required, and a query string or fragment is refused.  The repository
    part is compared case-insensitively because GitHub names are case-insensitive while the API
    may return its own canonical casing.  A foreign host or a ``/pull/<n>`` URL is therefore a
    fatal association error, never a silently accepted carrier.
    """
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:  # pragma: no cover - urlsplit rejects only malformed brackets
        return False
    if parts.scheme != "https" or parts.netloc.casefold() != "github.com":
        return False
    if parts.query or parts.fragment:
        return False
    return parts.path.casefold() == f"/{repository}/issues/{number}".casefold()


def _finding(
    kind: str,
    message: str,
    suggested_action: str,
    *,
    task_id: str | None = None,
    issue_number: int | None = None,
    recorded_issue_number: int | None = None,
    event_id: str | None = None,
    severity: str = "error",
) -> dict[str, Any]:
    """One stable finding shape (fixed keys, never a bare string)."""
    return {
        "kind": kind,
        "severity": severity,
        "task_id": task_id,
        "issue_number": issue_number,
        "recorded_issue_number": recorded_issue_number,
        "event_id": event_id,
        "message": message,
        "suggested_action": suggested_action,
    }


def _reconcile_result(
    config: Config,
    ledger_view: Mapping[str, Any],
    *,
    findings: list[dict[str, Any]],
    checked: Mapping[str, int],
    message: str,
) -> dict[str, Any]:
    """The documented ``reconcile --json`` shape."""
    by_kind = Counter(item["kind"] for item in findings)
    by_severity = Counter(item["severity"] for item in findings)
    return {
        "report_version": REPORT_VERSION,
        "command": "reconcile",
        "ok": not findings,
        "exit_code": EXIT_STATE if findings else EXIT_OK,
        "repository": config.repository,
        "config_path": None if config.config_path is None else str(config.config_path),
        "state_mode": config.state_mode,
        "ledger": dict(ledger_view),
        "checked": dict(checked),
        "findings": findings,
        "summary": {
            "findings": len(findings),
            "by_kind": dict(sorted(by_kind.items())),
            "by_severity": dict(sorted(by_severity.items())),
        },
        "message": message,
    }


__all__ = [
    "CURSOR_NONE",
    "CURSOR_NOT_OBSERVABLE",
    "CURSOR_RECORDED",
    "EXPORT_ATTEMPTS",
    "ExportResult",
    "FINDING_CURSOR_WITHOUT_RECORD",
    "FINDING_ISSUE_WITHOUT_RECORD",
    "FINDING_KINDS",
    "FINDING_RECORD_ENVELOPE_INVALID",
    "FINDING_RECORD_ISSUE_MISMATCH",
    "FINDING_RECORD_ISSUE_MISSING",
    "FINDING_RECORD_WITHOUT_ISSUE",
    "FINDING_TASK_ID_DUPLICATED",
    "INTENT_STATE_ORDER",
    "LEASE_NOT_OBSERVABLE",
    "LEDGER_EMPTY",
    "LEDGER_NOT_INITIALISED",
    "LEDGER_READY",
    "REPORT_VERSION",
    "SKIP_FOREIGN",
    "SKIP_ISSUE_CLOSED",
    "SKIP_MAINTAINER",
    "SKIP_NOT_VERIFIED",
    "StreamTarget",
    "export_jsonl",
    "export_tasks",
    "reconcile",
    "status",
]


# --------------------------------------------------------------------------
# claim-time issue standing (the re-check before an execution claim)
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class IssueStanding:
    """The tracker's *current* state of the issue a disposition record points at.

    A claim must be decided from this snapshot, never from the export: the export proves what
    the ledger recorded, not that the issue still exists, is still open, is still the target
    repository's canonical issue, still has the body the scanner verified and still carries this
    task id.  Every field is either a fact read from one complete issue walk or the issue number
    the trusted record carries.

    A missing issue is reported as ``exists=False`` and an unparseable or replaced body as
    ``carries_task_id=False`` — never as an exception.  An issue body is hostile data, so
    "cannot confirm" and "not claimable" are deliberately the same shape here and the caller
    decides, fail-closed, what to do with it.
    """

    task_id: str
    issue_number: int | None
    exists: bool
    state: str | None
    url: str | None
    canonical_url: bool
    body_digest: str | None
    carries_task_id: bool


def issue_standing(
    config: Config,
    task_ids: Iterable[str],
    ledger: Ledger | None,
    client: GitHubClient,
) -> dict[str, IssueStanding]:
    """Read the **current** state of every requested task's issue with one issue walk.

    ``ledger`` is required because the issue that carries a task is the one its *disposition
    record* points at (:func:`_recorded_issue_number`), exactly as the remote export resolves
    it: the intent's copy is verification bookkeeping and must not be able to redirect the
    re-check to a different issue.  The records are read once for the whole batch
    (``list_records``) instead of once per task id, because a remote ledger re-reads its
    document on every lookup.

    The walk is the remote export's own: ``client.iter_issues(config.repository, state="all")``
    to exhaustion with pull requests excluded (:func:`_issue_index`), so "the issue is missing"
    can never mean "a truncated page".  The association check is
    :func:`_is_canonical_issue_url`, the body anchor is :func:`~upstream_sync.ledger.digest_text`
    and the envelope is parsed by the authoritative
    :func:`~upstream_sync.taskgen.parse_issue_body`; no rule is implemented twice here.

    The client is passed in (this module never builds one and never reads a token): every call
    it makes is a ``GET``.  A transport, HTTP, authentication or state failure is raised
    unchanged so the caller can fail closed before it claims anything.

    Raises:
        ConfigError: ``config`` is not a validated :class:`~upstream_sync.config.Config`.
        StateError: no ledger is supplied, so no issue can be associated with any task.
    """
    if not isinstance(config, Config):
        raise ConfigError("issue_standing requires a validated Config", detail=type(config).__name__)
    if ledger is None:
        raise StateError(
            "the trusted ledger is missing, so the tasks' issues cannot be located",
            detail="a claim-time re-check needs the issue number the disposition record carries",
        )
    requested = list(dict.fromkeys(str(task_id) for task_id in task_ids))
    records = {record.task_id: record for record in ledger.list_records()}
    issues = _issue_index(client, config.repository)
    standing: dict[str, IssueStanding] = {}
    for task_id in requested:
        record = records.get(task_id)
        number = None if record is None else _recorded_issue_number(record)
        issue = None if number is None else issues.get(number)
        if issue is None:
            standing[task_id] = IssueStanding(
                task_id=task_id,
                issue_number=number,
                exists=False,
                state=None,
                url=None,
                canonical_url=False,
                body_digest=None,
                carries_task_id=False,
            )
            continue
        body = issue.body or ""
        standing[task_id] = IssueStanding(
            task_id=task_id,
            issue_number=number,
            exists=True,
            state=issue.state,
            url=issue.html_url,
            canonical_url=_is_canonical_issue_url(issue.html_url, config.repository, number),
            body_digest=digest_text(body),
            carries_task_id=_body_carries_task_id(body, task_id),
        )
    return standing


def _body_carries_task_id(body: str, task_id: str) -> bool:
    """Whether a hostile issue body still parses as the envelope of ``task_id`` (never raises).

    The authoritative parser is called without ``expected_repository`` (the caller checks the
    target through the canonical URL) and without ``maintainer_key`` (this milestone cannot
    verify a maintainer identity), so a maintainer envelope, a malformed envelope, an edited
    block and a body over the 64 KiB limit all report ``False`` instead of raising.
    """
    try:
        payload = taskgen.parse_issue_body(body)
    except ContractError:
        return False
    return payload.get("task_id") == task_id

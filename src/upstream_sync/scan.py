"""The scan pipeline: turn upstream changes into contract-checked issues.

This module is the composition layer the CLI calls.  It owns no network primitive,
no issue write and no durable-state write of its own: every read goes through
:class:`~upstream_sync.github.api.GitHubClient`, every issue through
:class:`~upstream_sync.issue_writer.IssueWriter`, and every cursor/intent/record
through :class:`~upstream_sync.ledger.ScanDriver`.

Streams and cursors
-------------------
Every tracked stream has its own ledger cursor keyed by ``(upstream repository, ref,
stream)``:

``commits``
    The cursor sha is the last *processed* head commit.  An unchanged ref is
    ``up-to-date``; a descendant move is split by
    :func:`upstream_sync.history.plan_fragments` into contiguous fragments of at most
    250 commits, and each fragment becomes one ``commit-range`` task.  A rewritten
    history (force push, rewind, tag move) produces exactly **one** ``history-reset``
    task per re-baseline decision: the cursor *sha* is deliberately **not** advanced to
    the new head (the cursor never advances past history it cannot account for), and its event id
    records that the reset task
    exists, so later rewritten heads report the stream BLOCKED with reason
    ``rebaseline-required`` instead of opening another task.  Only an explicit
    re-baseline (``--baseline``/``--pin-head``) clears that state and resumes normal
    fast-forward scanning.

``releases``
    The cursor is anchored on the event id ``release:<floor id>`` with an empty sha.
    GitHub release ids increase monotonically, so a release is new iff ``id > floor``.
    Drafts are skipped; pre-releases are included because they are published upstream
    events.  First baseline pins the floor to the newest existing (non-draft) release,
    or ``release:0`` when the repository has none.

``security``
    There is deliberately **no baseline pin**: a published advisory for a tracked
    upstream is actionable regardless of when it was published.  Every advisory is
    enumerated (complete pagination); an advisory is new iff the ledger holds no
    record and no non-abandoned intent for its task id.  ``taskgen`` derives the id
    from ``security:<GHSA>@<updated_at>``, so an edited advisory is a new event.  An
    inaccessible advisory endpoint is BLOCKED, never reported as "no advisories".

A dry run performs the same read-only API calls (so the plan is real) and reads the
state it needs without writing it.  With ``state_mode = "local"`` an **existing** ledger
is opened read-only (SQLite ``file:…?mode=ro``; the file, its directory and its WAL
sidecars are never created), so the plan is the plan ``--apply`` would execute; when no
local ledger exists yet the streams are planned as first baselines and ``state_source``
is ``"not-opened"``.  A remote ledger is read-only to open (state document GETs only),
so a cloud dry run reports the recorded cursors.  A dry run also reports a durably
BLOCKED ledger intent (read-only ``blocked_intents`` probe) instead of greeting a wedged
stream as up to date, and it never calls ``ScanDriver.run`` (which may write a recovered
record).  Passing an open ``ledger`` explicitly makes a dry run use it for reads; the
scan never writes through it.

First baseline and explicit re-baseline
---------------------------------------
A stream with no cursor needs a recorded starting point, and the scan never guesses
one (a first baseline is an explicit decision, never a full-history scan):

* ``--baseline <upstream id>=<40-hex sha>`` pins the commits cursor at that commit
  (verified with ``get_commit`` first) and the same scan continues from it, so the
  commits since the baseline do become tasks.  On an existing commits cursor the same
  flag is the operator's explicit re-baseline: the cursor is written through the
  ledger's ``allow_rewind=True`` path (never silently), no task is created for the
  skipped history, and the stream is reported as ``rebased``.  Re-baselining to an
  *older* commit re-plans history from that commit, and because task ids bind the range
  boundaries those ranges get new tasks instead of being de-duplicated (documented
  residual, ruling (b)).
* ``--pin-head`` (or ``[[upstream]].baseline = "head"``) pins a stream that has **no**
  cursor (commits at the current head, releases at the newest existing release) and is
  the explicit re-baseline of an existing commits cursor after a rewrite.  It does not
  re-pin an existing releases floor: releases above the floor are processed normally
  (lead ruling (a)).  No history task is created for the skipped part.
* ``[[upstream]].baseline = "explicit"`` with neither flag is a policy refusal (exit 7)
  for a stream that still needs a baseline.  The refusal is decided before the local
  ledger is created, so it writes nothing.
* An explicit re-baseline refuses to run while the stream has an outstanding
  (``pending``/``creating``/``created``) or BLOCKED intent: a human must resolve it
  first, because moving the baseline across an unconfirmed event would skip it.

A rate-limited advisory endpoint (HTTP 403 with rate-limit markers) surfaces as
``NetworkError`` (exit 4), not as ``advisory-api-inaccessible``; a plain 403/404 there is
BLOCKED (exit 6).  Both are fail-closed (ruling (d)).

Report JSON (stable, ``ScanReport.as_dict()``)::

    {
      "report_version": "1.0.0",
      "command": "scan",
      "ok": <exit_code == 0>,
      "exit_code": 0|2|3|4|5|6|7,
      "mode": "dry-run"|"apply",
      "repository": "Owner/Target",
      "state_mode": "local"|"remote",
      "state_source": "ledger"|"not-opened",
      "in_actions": <bool>,
      "upstreams": [
        {
          "id": "...", "repository": "...", "ref": "refs/heads/...",
          "ref_kind": "branch"|"tag", "head_sha": "<40-hex>"|null,
          "status": "ok"|"blocked"|"refused",
          "detail": <str|null>, "next_action": <str|null>,
          "streams": [
            {
              "stream": "commits"|"releases"|"security",
              "status": "up-to-date"|"planned"|"applied"|"first-baseline"|
                        "rebased"|"blocked",
              "anomaly": "none"|"fast-forward"|"force-push"|"history-reset"|
                         "tag-move"|"re-baseline"|"first-baseline"|null,
              "planned": <int>,  # events offered to the driver / would be offered
              "cursor_before": {"sha","event_id","position"}|null,
              "cursor_after": {"sha","event_id","position"}|null,
              "created": ["task-..."], "adopted": [...], "verified": [...],
              "recorded": [...], "skipped": [...],
              "blocked": [{"task_id": <str|null>, "reason": "...",
                           "detail": <str|null>}],
              "detail": <str|null>, "next_action": <str|null>
            }
          ]
        }
      ],
      "summary": {"upstreams": n, "streams": n, "planned": n, "created": n,
                  "adopted": n, "skipped": n, "blocked": n, "refused": n},
      "message": <one safe sentence when ok is false, null when ok>
    }

``message`` explains a non-ok scan to a log reader who never sees the report: it names the
affected stream names and their machine reasons (for example
``the scan is BLOCKED: security (advisory-api-inaccessible); read blocked[].next_action``) and
points at the machine action.  It deliberately contains **no upstream repository name** and no
free-form detail: a non-verbose report is public even when an upstream is private.

Exit codes follow :mod:`upstream_sync.errors`: a BLOCKED stream wins (6) over a
policy refusal (7); a scan that is merely blocked from advancing still exits 6 even
when it created the task that explains why.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import history, runtime, taskgen
from .config import Config, UpstreamConfig
from .errors import (
    EXIT_OK,
    EXIT_POLICY,
    EXIT_STATE,
    AuthError,
    ConfigError,
    ContractError,
    PolicyError,
    StateError,
    UsageError,
)
from .github.api import (
    AdvisoryAccessError,
    GitHubClient,
    NotFoundError,
    RefInfo,
    ReleaseInfo,
    assert_safe_target,
)
from .issue_writer import IssueWriter
from .ledger import (
    OUTSTANDING_INTENT_STATES,
    BlockedError,
    Cursor,
    EventPlan,
    Ledger,
    ScanBackend,
    ScanDriver,
    ScanOutcome,
)
from .ledger.records import validate_sha

#: Report schema version (the JSON shape documented in the module docstring).
REPORT_VERSION = "1.0.0"

#: Tracked stream names (must match ``config.TRACK_VALUES``).
COMMITS_STREAM = "commits"
RELEASES_STREAM = "releases"
SECURITY_STREAM = "security"

#: Upstream-level statuses.
STATUS_OK = "ok"
STATUS_BLOCKED = "blocked"
STATUS_REFUSED = "refused"

#: Stream-level statuses.
STREAM_UP_TO_DATE = "up-to-date"
STREAM_PLANNED = "planned"
STREAM_APPLIED = "applied"
STREAM_FIRST_BASELINE = "first-baseline"
STREAM_REBASED = "rebased"
STREAM_BLOCKED = "blocked"

#: Short machine reasons used in the report's ``blocked`` entries.
REASON_REPOSITORY_RENAMED = "repository-renamed"
REASON_REF_MISSING = "ref-missing"
REASON_REF_UNREADABLE = "ref-unreadable"
REASON_ADVISORY_INACCESSIBLE = "advisory-api-inaccessible"
REASON_UNREACHABLE = "unreachable"
REASON_REF_DELETED = "ref-deleted"
#: A rewritten stream already has its one history-reset task; only a re-baseline clears it.
REASON_REBASELINE_REQUIRED = "rebaseline-required"

#: The canonical event id of a commit range (PROTOCOL.md §幂等键; the shas live in
#: ``from_sha``/``to_sha``, so the key never spells the range out).
_CANONICAL_RANGE_EVENT_ID = f"{taskgen.COMMIT_RANGE_KIND}:{taskgen.COMMIT_RANGE_KEY}"

#: Anomalies that become exactly one ``history-reset`` task (never a range).
_HISTORY_RESET_ANOMALIES = frozenset({"force-push", "history-reset", "tag-move"})

_RELEASE_PREFIX = f"{taskgen.RELEASE_KIND}:"
#: Prefix of the commits cursor's event id once one history-reset task is recorded.
_HISTORY_RESET_EVENT_PREFIX = f"{taskgen.HISTORY_RESET_KIND}:"

#: Display text limits (contract maxima; the values are clipped defensively).
_MAX_TITLE = taskgen.MAX_TITLE_LENGTH
_MAX_TEXT_ITEM = taskgen.MAX_TEXT_ITEM_LENGTH


# --------------------------------------------------------------------------
# report value objects (frozen; only ``as_dict`` is public)
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class BlockedTask:
    """One BLOCKED stream or event, with the ledger reason where one exists."""

    task_id: str | None
    reason: str
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "reason": self.reason, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class StreamResult:
    """What one scan did (or would do) for one ``(upstream, ref, stream)``."""

    stream: str
    status: str
    anomaly: str | None = None
    cursor_before: Cursor | None = None
    cursor_after: Cursor | None = None
    planned: int = 0
    created: tuple[str, ...] = ()
    adopted: tuple[str, ...] = ()
    verified: tuple[str, ...] = ()
    recorded: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    blocked: tuple[BlockedTask, ...] = ()
    detail: str | None = None
    next_action: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "stream": self.stream,
            "status": self.status,
            "anomaly": self.anomaly,
            "planned": self.planned,
            "cursor_before": _cursor_dict(self.cursor_before),
            "cursor_after": _cursor_dict(self.cursor_after),
            "created": list(self.created),
            "adopted": list(self.adopted),
            "verified": list(self.verified),
            "recorded": list(self.recorded),
            "skipped": list(self.skipped),
            "blocked": [item.as_dict() for item in self.blocked],
            "detail": self.detail,
            "next_action": self.next_action,
        }


@dataclass(frozen=True, slots=True)
class UpstreamResult:
    """What one scan did for one configured upstream."""

    upstream_id: str
    repository: str
    ref: str
    ref_kind: str
    head_sha: str | None
    status: str
    streams: tuple[StreamResult, ...] = ()
    detail: str | None = None
    next_action: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.upstream_id,
            "repository": self.repository,
            "ref": self.ref,
            "ref_kind": self.ref_kind,
            "head_sha": self.head_sha,
            "status": self.status,
            "detail": self.detail,
            "next_action": self.next_action,
            "streams": [stream.as_dict() for stream in self.streams],
        }


@dataclass(frozen=True, slots=True)
class ScanReport:
    """The frozen result of :func:`run_scan`; ``as_dict`` is the ``--json`` shape."""

    apply: bool
    repository: str
    state_mode: str
    state_source: str
    in_actions: bool
    upstreams: tuple[UpstreamResult, ...]
    exit_code: int

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_OK

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_version": REPORT_VERSION,
            "command": "scan",
            "ok": self.ok,
            "exit_code": self.exit_code,
            "mode": "apply" if self.apply else "dry-run",
            "repository": self.repository,
            "state_mode": self.state_mode,
            "state_source": self.state_source,
            "in_actions": self.in_actions,
            "upstreams": [upstream.as_dict() for upstream in self.upstreams],
            "summary": _summary(self.upstreams),
            "message": _message(self.upstreams, self.exit_code),
        }


def _cursor_dict(cursor: Cursor | None) -> dict[str, Any] | None:
    if cursor is None:
        return None
    return {
        "sha": cursor.sha,
        "event_id": cursor.event_id,
        "position": cursor.position,
    }


def _summary(upstreams: Sequence[UpstreamResult]) -> dict[str, int]:
    streams = [stream for upstream in upstreams for stream in upstream.streams]
    return {
        "upstreams": len(upstreams),
        "streams": len(streams),
        "planned": sum(stream.planned for stream in streams),
        "created": sum(len(stream.created) for stream in streams),
        "adopted": sum(len(stream.adopted) for stream in streams),
        "skipped": sum(len(stream.skipped) for stream in streams),
        "blocked": sum(len(stream.blocked) for stream in streams),
        "refused": sum(1 for upstream in upstreams if upstream.status == STATUS_REFUSED),
    }


def _message(upstreams: Sequence[UpstreamResult], exit_code: int) -> str | None:
    """One public-safe sentence for a non-ok scan, or ``None`` when the scan succeeded.

    The workflow's quiet summary prints this line, and that log is public even when an upstream
    is private.  The sentence therefore names only stream names and machine reasons - never an
    upstream id, repository, ref or ``detail`` (a detail can embed the repository name) - and it
    points at the structured fields that carry the operator action.
    """
    if exit_code == EXIT_OK:
        return None
    blocked: list[str] = []
    for upstream in upstreams:
        for stream in upstream.streams:
            for entry in stream.blocked:
                label = f"{stream.stream} ({entry.reason})"
                if label not in blocked:
                    blocked.append(label)
    if blocked:
        return f"the scan is BLOCKED: {', '.join(blocked)}; read blocked[].next_action"
    if any(upstream.status == STATUS_BLOCKED for upstream in upstreams):
        # A blocked stream always carries a reason; this is the defensive shape, still safe.
        return "the scan is BLOCKED; read the report's blocked reasons and next_action"
    if any(upstream.status == STATUS_REFUSED for upstream in upstreams):
        refused = sum(1 for upstream in upstreams if upstream.status == STATUS_REFUSED)
        return (
            f"the scan was REFUSED: {refused} upstream(s) need an operator decision; "
            "read upstreams[].next_action"
        )
    return "the scan did not complete; read the report's blocked reasons and next_action"


# --------------------------------------------------------------------------
# internal inputs
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _UpstreamPlan:
    """Read-only facts resolved by the preflight pass, before any state is opened."""

    upstream: UpstreamConfig
    repository: str
    ref: str
    ref_kind: str
    head_sha: str
    baseline_sha: str | None


@dataclass(frozen=True, slots=True)
class _ScanContext:
    config: Config
    client: GitHubClient
    ledger: Ledger | None
    driver: ScanDriver | None
    apply: bool
    pin_head: bool


@dataclass(frozen=True, slots=True)
class _StreamContext:
    scan: _ScanContext
    upstream: UpstreamConfig
    repository: str
    ref: str
    ref_kind: str
    head_sha: str
    baseline_sha: str | None

    @property
    def target(self) -> str:
        return self.scan.config.repository

    @property
    def ledger(self) -> Ledger | None:
        return self.scan.ledger

    @property
    def client(self) -> GitHubClient:
        return self.scan.client

    @property
    def apply(self) -> bool:
        return self.scan.apply

    @property
    def pin_head(self) -> bool:
        return self.scan.pin_head


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------
def run_scan(
    config: Config,
    *,
    apply: bool,
    client: GitHubClient | None = None,
    ledger: Ledger | None = None,
    backend: ScanBackend | None = None,
    baselines: Mapping[str, str] | None = None,
    pin_head: bool = False,
    state_path: str | os.PathLike[str] | None = None,
    in_actions: bool | None = None,
    driver_options: Mapping[str, Any] | None = None,
) -> ScanReport:
    """Run one scan (dry run or apply) and return the frozen :class:`ScanReport`.

    The policy gate runs before any read (the brief's ``Policy gate``): ``--apply`` is
    refused when scanning is disabled, when a cloud-owned repository is scanned outside
    GitHub Actions, and when a cloud scanner has no shared remote state.  ``--pin-head``
    together with ``--baseline`` is a usage error, as are a baseline for an unknown
    upstream id and a baseline that is not a 40-hex lowercase sha.

    A dry run never writes: no issue, no cursor, no state document and no state file.
    An existing local ledger is opened read-only (it is never created); when it does not
    exist the streams are planned as first baselines.  Pass an already-open ``ledger``
    if a caller wants a dry run to read caller-supplied state.
    """
    if not isinstance(config, Config):
        raise ConfigError("scan requires a validated Config", detail=type(config).__name__)
    if not isinstance(apply, bool):
        raise UsageError("apply must be a boolean", detail=repr(apply))
    if not isinstance(pin_head, bool):
        raise UsageError("pin_head must be a boolean", detail=repr(pin_head))
    baseline_map = _validate_baselines(config, baselines)
    if pin_head and baseline_map:
        raise UsageError(
            "--pin-head and --baseline are mutually exclusive",
            detail="pass one explicit re-baseline decision, not two",
        )
    if state_path is not None and config.state_mode == "remote":
        raise UsageError(
            "--state is only valid with state_mode = 'local'",
            detail="the remote ledger lives on the upstream-state ref; its location is not configurable",
        )
    actions = _resolve_in_actions(in_actions)
    _enforce_policy(config, apply=apply, in_actions=actions)

    github = client if client is not None else runtime.build_client()

    # Phase 1: every network read that can raise a policy/usage error happens before
    # any durable state is opened, so a refusal can never follow a state write.
    plans: list[_UpstreamPlan | UpstreamResult] = [
        _preflight_upstream(config, upstream, github, baseline_map.get(upstream.id))
        for upstream in config.upstreams
    ]

    # A first apply with ``baseline = "explicit"`` and no flag is a pure policy refusal.
    # When the local ledger does not exist yet, no cursor can exist either, so the whole
    # scan can be refused without creating the state file (a refusal must write nothing).
    if (
        apply
        and ledger is None
        and config.state_mode == "local"
        and not _local_state_exists(config, state_path)
    ):
        predicted = _predict_refusals(plans, pin_head=pin_head)
        if predicted is not None:
            return ScanReport(
                apply=apply,
                repository=config.repository,
                state_mode=config.state_mode,
                state_source="not-opened",
                in_actions=actions,
                upstreams=tuple(predicted),
                exit_code=_report_exit_code(predicted),
            )

    owned: Ledger | None = None
    active_ledger: Ledger | None = ledger
    # A dry run reads existing state (read-only) so its plan is the plan ``--apply`` would
    # execute; a local store that does not exist yet is simply "no state".
    if active_ledger is None and (
        apply or config.state_mode == "remote" or _local_state_exists(config, state_path)
    ):
        active_ledger = owned = runtime.open_ledger(
            config, state_path=state_path, client=github, read_only=not apply
        )

    driver: ScanDriver | None = None
    if apply:
        if active_ledger is None:  # pragma: no cover - defensive: apply always opens one
            raise StateError("a scan --apply requires a ledger")
        active_backend = backend if backend is not None else IssueWriter(config, github)
        options = dict(driver_options or {})
        owner = options.pop("owner", _default_owner())
        driver = ScanDriver(active_ledger, active_backend, owner=owner, **options)

    scan_context = _ScanContext(
        config=config,
        client=github,
        ledger=active_ledger,
        driver=driver,
        apply=apply,
        pin_head=pin_head,
    )
    try:
        results = [
            item if isinstance(item, UpstreamResult) else _scan_upstream(scan_context, item) for item in plans
        ]
    finally:
        if owned is not None:
            owned.close()

    return ScanReport(
        apply=apply,
        repository=config.repository,
        state_mode=config.state_mode,
        state_source="ledger" if active_ledger is not None else "not-opened",
        in_actions=actions,
        upstreams=tuple(results),
        exit_code=_report_exit_code(results),
    )


# --------------------------------------------------------------------------
# usage / policy gate (no reads)
# --------------------------------------------------------------------------
def _validate_baselines(config: Config, baselines: Mapping[str, str] | None) -> dict[str, str]:
    """Validate ``--baseline ID=SHA`` inputs; a bad one is a usage error (exit 2)."""
    if baselines is None:
        return {}
    if not isinstance(baselines, Mapping):
        raise UsageError(
            "baselines must be a mapping of upstream id to commit sha",
            detail=type(baselines).__name__,
        )
    known = {upstream.id for upstream in config.upstreams}
    validated: dict[str, str] = {}
    for key, value in baselines.items():
        if not isinstance(key, str) or key not in known:
            raise UsageError(
                "--baseline names an unknown upstream id",
                detail=f"got {key!r}; configured ids: {', '.join(sorted(known))}",
            )
        if not isinstance(value, str):
            raise UsageError(
                f"--baseline {key}=... must be a full 40-hex lowercase commit sha",
                detail=f"got {value!r}",
            )
        try:
            # The ledger owns the 40-hex cursor-sha rule; never restate it here.
            validated[key] = validate_sha(value, stream=COMMITS_STREAM)
        except ContractError as exc:
            raise UsageError(
                f"--baseline {key}=... must be a full 40-hex lowercase commit sha",
                detail=f"got {value!r}",
            ) from exc
    return validated


def _resolve_in_actions(in_actions: bool | None) -> bool:
    if in_actions is None:
        return runtime.in_github_actions()
    if not isinstance(in_actions, bool):
        raise UsageError("in_actions must be a boolean", detail=repr(in_actions))
    return in_actions


def _enforce_policy(config: Config, *, apply: bool, in_actions: bool) -> None:
    """The gate that runs before any read."""
    if not apply:
        return
    if config.scan_owner == "disabled":
        raise PolicyError(
            "scanning is disabled by configuration",
            detail="scan_owner = 'disabled'; set scan_owner to 'local' or 'cloud' to enable it",
        )
    if config.scan_owner == "cloud":
        if not in_actions:
            raise PolicyError(
                "a cloud scan must run through the reusable workflow",
                detail=(
                    "scan_owner = 'cloud' but this process is not running inside GitHub Actions; "
                    "locally only `status` and `export` may be used"
                ),
            )
        if config.state_mode != "remote":
            raise ConfigError(
                "a cloud scanner needs shared remote state",
                detail="scan_owner = 'cloud' requires state_mode = 'remote'",
            )


# --------------------------------------------------------------------------
# pre-ledger refusal prediction (no state really needed)
# --------------------------------------------------------------------------
def _local_state_exists(config: Config, state_path: str | os.PathLike[str] | None) -> bool:
    path = Path(state_path) if state_path is not None else runtime.default_local_state_path(config)
    return Path(path).exists()


def _predict_refusals(
    plans: Sequence[_UpstreamPlan | UpstreamResult], *, pin_head: bool
) -> list[UpstreamResult] | None:
    """Predict a whole-scan first-baseline refusal while no state exists.

    Returns the report rows when *every* configured upstream is already blocked by the
    preflight or would be refused for lack of an explicit baseline, and ``None`` when at
    least one upstream still needs a scan (so the state store must be opened).
    """
    predicted: list[UpstreamResult] = []
    for plan in plans:
        if isinstance(plan, UpstreamResult):
            predicted.append(plan)
            continue
        refusal = _first_baseline_refusal(plan, pin_head=pin_head)
        if refusal is None:
            return None
        predicted.append(refusal)
    return predicted


def _first_baseline_refusal(plan: _UpstreamPlan, *, pin_head: bool) -> UpstreamResult | None:
    """The refusal for an upstream whose explicit baseline policy has no flag.

    Only reached for a stream with no cursor.  ``commits``/``releases`` need a decision;
    the ``security`` stream deliberately has no baseline pin, so a security-only upstream
    is never refused.
    """
    upstream = plan.upstream
    if pin_head or plan.baseline_sha is not None or upstream.baseline != "explicit":
        return None
    missing = [stream for stream in (COMMITS_STREAM, RELEASES_STREAM) if stream in upstream.track]
    if not missing:
        return None
    return _refusal_result(plan, missing)


def _refusal_result(plan: _UpstreamPlan, missing: Sequence[str]) -> UpstreamResult:
    upstream = plan.upstream
    detail = (
        "no baseline is recorded for "
        + ", ".join(missing)
        + " and [[upstream]].baseline is 'explicit'; nothing was read from history and "
        "nothing was written (a first baseline is an explicit decision; see docs/design.md)"
    )
    return UpstreamResult(
        upstream_id=upstream.id,
        repository=plan.repository,
        ref=plan.ref,
        ref_kind=plan.ref_kind,
        head_sha=plan.head_sha,
        status=STATUS_REFUSED,
        detail=detail,
        next_action=_refusal_next_action(upstream),
    )


def _refusal_next_action(upstream: UpstreamConfig) -> str:
    return (
        f"--apply --baseline {upstream.id}=<40-hex sha> to start from a known commit, "
        "or --apply --pin-head to accept the current head"
    )


# --------------------------------------------------------------------------
# phase 1: preflight (reads only, no state)
# --------------------------------------------------------------------------
def _preflight_upstream(
    config: Config,
    upstream: UpstreamConfig,
    client: GitHubClient,
    baseline_sha: str | None,
) -> _UpstreamPlan | UpstreamResult:
    """Resolve repository, ref and head; refuse unsafe targets before any write."""
    info = client.get_repo(upstream.repository)
    target = client.get_repo(config.repository)
    ref_kind = "tag" if upstream.ref_kind == "tag" else "branch"
    if target.full_name.casefold() != config.repository.casefold():
        # A renamed/moved target is the same class of problem as a renamed upstream and is
        # detected before any write, so issues can never be addressed to a stale name.
        return _blocked_upstream(
            upstream,
            ref=upstream.ref,
            ref_kind=ref_kind,
            head_sha=None,
            reason=REASON_REPOSITORY_RENAMED,
            detail=(
                f"the target repository was renamed or moved: the API reports "
                f"{target.full_name!r} but the configuration names {config.repository!r}"
            ),
            next_action="update the top-level `repository` to the API's canonical full_name",
        )
    assert_safe_target(upstream=info, target=target)
    if info.full_name.casefold() != upstream.repository.casefold():
        return _blocked_upstream(
            upstream,
            ref=upstream.ref,
            ref_kind=ref_kind,
            head_sha=None,
            reason=REASON_REPOSITORY_RENAMED,
            detail=(
                f"the API reports {info.full_name!r} but the configuration names "
                f"{upstream.repository!r}; the repository was renamed or moved"
            ),
            next_action="update [[upstream]].repository to the API's canonical full_name",
        )
    ref = _resolve_ref(upstream, info.default_branch)
    if baseline_sha is not None:
        try:
            client.get_commit(info.full_name, baseline_sha)
        except NotFoundError as exc:
            raise UsageError(
                f"--baseline {upstream.id}: commit {baseline_sha} does not exist upstream",
                detail=f"{info.full_name} cannot resolve {baseline_sha}",
            ) from exc
    try:
        snapshot = client.get_ref(info.full_name, ref)
    except NotFoundError:
        return _blocked_upstream(
            upstream,
            ref=ref,
            ref_kind=ref_kind,
            head_sha=None,
            reason=REASON_REF_MISSING,
            detail=(
                f"{ref} does not exist in {info.full_name}; nothing can be scanned until it "
                "reappears or the configuration changes"
            ),
            next_action="fix [[upstream]].ref or wait for the ref to reappear",
        )
    head_sha = _commit_sha(snapshot)
    if head_sha is None:
        return _blocked_upstream(
            upstream,
            ref=ref,
            ref_kind=ref_kind,
            head_sha=None,
            reason=REASON_REF_UNREADABLE,
            detail=f"{ref} does not peel to a commit, so it cannot anchor a commit scan",
            next_action="track a branch or a tag that points at a commit",
        )
    return _UpstreamPlan(
        upstream=upstream,
        repository=info.full_name,
        ref=ref,
        ref_kind=ref_kind,
        head_sha=head_sha,
        baseline_sha=baseline_sha,
    )


def _resolve_ref(upstream: UpstreamConfig, default_branch: str) -> str:
    if upstream.ref == "default":
        return f"refs/heads/{default_branch}"
    return upstream.ref


def _commit_sha(snapshot: RefInfo) -> str | None:
    """The commit a ref points at, or ``None`` when it does not peel to one."""
    sha = snapshot.sha if snapshot.object_type == "commit" else snapshot.commit_sha
    if not isinstance(sha, str):
        return None
    try:
        return validate_sha(sha, stream=COMMITS_STREAM)
    except ContractError:
        return None


def _blocked_upstream(
    upstream: UpstreamConfig,
    *,
    ref: str,
    ref_kind: str,
    head_sha: str | None,
    reason: str,
    detail: str,
    next_action: str | None,
) -> UpstreamResult:
    return UpstreamResult(
        upstream_id=upstream.id,
        repository=upstream.repository,
        ref=ref,
        ref_kind=ref_kind,
        head_sha=head_sha,
        status=STATUS_BLOCKED,
        streams=tuple(
            StreamResult(
                stream=stream,
                status=STREAM_BLOCKED,
                blocked=(BlockedTask(task_id=None, reason=reason, detail=detail),),
                detail=detail,
                next_action=next_action,
            )
            for stream in upstream.track
        ),
        detail=detail,
        next_action=next_action,
    )


# --------------------------------------------------------------------------
# phase 2: per upstream
# --------------------------------------------------------------------------
def _scan_upstream(scan: _ScanContext, plan: _UpstreamPlan) -> UpstreamResult:
    upstream = plan.upstream
    if scan.apply and not scan.pin_head and plan.baseline_sha is None and upstream.baseline == "explicit":
        tracked = tuple(stream for stream in (COMMITS_STREAM, RELEASES_STREAM) if stream in upstream.track)
        missing = _streams_without_cursor(scan, plan, tracked) if tracked else []
        if missing:
            return _refusal_result(plan, missing)
    stream_context = _StreamContext(
        scan=scan,
        upstream=upstream,
        repository=plan.repository,
        ref=plan.ref,
        ref_kind=plan.ref_kind,
        head_sha=plan.head_sha,
        baseline_sha=plan.baseline_sha,
    )
    results: list[StreamResult] = []
    for stream in upstream.track:
        if stream == COMMITS_STREAM:
            stream_result = _scan_commits(stream_context)
        elif stream == RELEASES_STREAM:
            stream_result = _scan_releases(stream_context)
        elif stream == SECURITY_STREAM:
            stream_result = _scan_security(stream_context)
        else:  # pragma: no cover - config validates the stream names
            raise ConfigError(f"unknown track stream {stream!r}")
        if not scan.apply:
            # A dry run never drives the stream, so the driver's own blocked probe never
            # runs: do the same read-only probe here (SCAN-R1-F3).
            stream_result = _dry_run_blocked_result(scan, plan, stream, stream_result)
        results.append(stream_result)
    status = STATUS_BLOCKED if any(item.status == STREAM_BLOCKED for item in results) else STATUS_OK
    blocked_detail = next(
        (item.detail for item in results if item.status == STREAM_BLOCKED and item.detail), None
    )
    next_action = next((item.next_action for item in results if item.next_action), None)
    return UpstreamResult(
        upstream_id=upstream.id,
        repository=plan.repository,
        ref=plan.ref,
        ref_kind=plan.ref_kind,
        head_sha=plan.head_sha,
        status=status,
        streams=tuple(results),
        detail=blocked_detail,
        next_action=next_action,
    )


def _streams_without_cursor(scan: _ScanContext, plan: _UpstreamPlan, streams: Iterable[str]) -> list[str]:
    if scan.ledger is None:  # pragma: no cover - apply always has a ledger
        return list(streams)
    return [stream for stream in streams if scan.ledger.get_cursor(plan.repository, plan.ref, stream) is None]


# --------------------------------------------------------------------------
# commits stream
# --------------------------------------------------------------------------
def _scan_commits(ctx: _StreamContext) -> StreamResult:
    repo, ref, head = ctx.repository, ctx.ref, ctx.head_sha
    cursor = _get_cursor(ctx, COMMITS_STREAM)
    if cursor is None:
        return _commits_first_baseline(ctx)
    if ctx.pin_head or ctx.baseline_sha is not None:
        target_sha = ctx.baseline_sha if ctx.baseline_sha is not None else head
        if not ctx.apply:
            return StreamResult(
                stream=COMMITS_STREAM,
                status=STREAM_PLANNED,
                anomaly="re-baseline",
                cursor_before=cursor,
                cursor_after=cursor,
                planned=0,
                detail=(
                    f"would re-baseline the commits cursor from {cursor.sha} to {target_sha}; "
                    "the skipped history would not become tasks"
                ),
                next_action="--apply",
            )
        _refuse_rebaseline_with_outstanding(ctx, COMMITS_STREAM)
        # Run the empty plan first: a crash between commit_cursor and record must be
        # repaired *before* a rewind makes recoverable_intents unable to see it (SCAN-R1-F4).
        settled = _settle_stream(ctx, COMMITS_STREAM, cursor_before=cursor)
        if settled.status == STREAM_BLOCKED:
            return settled
        updated = ctx.ledger.put_cursor(
            repo,
            ref,
            COMMITS_STREAM,
            Cursor.design(repo, ref, COMMITS_STREAM, sha=target_sha, position=0),
            allow_rewind=True,
        )
        return StreamResult(
            stream=COMMITS_STREAM,
            status=STREAM_REBASED,
            anomaly="re-baseline",
            cursor_before=cursor,
            cursor_after=updated,
            planned=0,
            detail=(
                f"the operator re-baselined the commits cursor from {cursor.sha} to {target_sha}; "
                "the skipped history was not turned into tasks"
            ),
        )
    anomaly = _detect_commits_anomaly(ctx, cursor)
    return _run_commits_anomaly(ctx, cursor, anomaly, before=cursor)


def _commits_first_baseline(ctx: _StreamContext) -> StreamResult:
    repo, ref, head = ctx.repository, ctx.ref, ctx.head_sha
    if not ctx.apply:
        if ctx.baseline_sha is not None:
            # Plan exactly what --apply would do from the requested baseline: a divergent
            # or unreachable baseline is reported as blocked, never as a clean first
            # baseline that silently pins the cursor.
            planned_cursor = Cursor.design(repo, ref, COMMITS_STREAM, sha=ctx.baseline_sha, position=0)
            result = _run_commits_anomaly(
                ctx,
                planned_cursor,
                _detect_commits_anomaly(ctx, planned_cursor),
                before=None,
            )
            detail = f"would pin the commits baseline at {ctx.baseline_sha}; " + (
                result.detail or "no commit range to scan"
            )
            if result.status == STREAM_BLOCKED:
                return replace(result, detail=detail)
            if result.anomaly in _HISTORY_RESET_ANOMALIES:
                # --apply records the reset task and exits 6 (blocked pending an explicit
                # re-baseline).  A dry run must print the same status; only the side effect
                # (the created task) differs.
                return replace(
                    result,
                    status=STREAM_BLOCKED,
                    detail=detail,
                    next_action=_history_reset_next_action(ctx),
                )
            return replace(result, status=STREAM_FIRST_BASELINE, detail=detail)
        if _first_baseline_pins_head(ctx):
            return StreamResult(
                stream=COMMITS_STREAM,
                status=STREAM_FIRST_BASELINE,
                anomaly="first-baseline",
                planned=0,
                detail=(
                    f"would pin the commits baseline at the current head {head}; "
                    "no history task would be created"
                ),
                next_action="--apply",
            )
        return StreamResult(
            stream=COMMITS_STREAM,
            status=STREAM_FIRST_BASELINE,
            anomaly="first-baseline",
            planned=0,
            detail=(
                f"no commits baseline is recorded and [[upstream]].baseline is 'explicit'; "
                f"--apply would be refused until an operator picks a baseline (head is {head})"
            ),
            next_action=_baseline_next_action(ctx),
        )

    if ctx.baseline_sha is not None:
        pinned = ctx.ledger.put_cursor(
            repo,
            ref,
            COMMITS_STREAM,
            Cursor.design(repo, ref, COMMITS_STREAM, sha=ctx.baseline_sha, position=0),
        )
        result = _run_commits_anomaly(ctx, pinned, _detect_commits_anomaly(ctx, pinned), before=None)
        detail = f"pinned the commits baseline at {ctx.baseline_sha}; " + (
            result.detail or "no commit range to scan"
        )
        if result.status == STREAM_BLOCKED:
            # Never relabel a blocking result as a successful first baseline (SCAN-R1-F1):
            # the stream stays blocked (exit 6) with its blocked/next_action entries.
            return replace(result, detail=detail)
        return replace(result, status=STREAM_FIRST_BASELINE, detail=detail)
    if _first_baseline_pins_head(ctx):
        pinned = ctx.ledger.put_cursor(
            repo,
            ref,
            COMMITS_STREAM,
            Cursor.design(repo, ref, COMMITS_STREAM, sha=head, position=0),
        )
        settled = _settle_stream(ctx, COMMITS_STREAM, cursor_before=pinned)
        if settled.status == STREAM_BLOCKED:
            return settled
        return StreamResult(
            stream=COMMITS_STREAM,
            status=STREAM_FIRST_BASELINE,
            anomaly="first-baseline",
            cursor_before=None,
            cursor_after=pinned,
            planned=0,
            detail=(f"pinned the commits baseline at the current head {head}; no history task was created"),
        )
    raise StateError(
        "refusing to scan commits without a baseline decision",
        detail=f"{ctx.upstream.id}: baseline is 'explicit' and no --baseline/--pin-head was given",
    )


def _first_baseline_pins_head(ctx: _StreamContext) -> bool:
    return ctx.pin_head or ctx.upstream.baseline == "head"


def _baseline_next_action(ctx: _StreamContext) -> str:
    return (
        f"--apply --baseline {ctx.upstream.id}=<40-hex sha>, or --apply --pin-head to accept the current head"
    )


def _detect_commits_anomaly(ctx: _StreamContext, cursor: Cursor) -> history.Anomaly:
    previous = history.RefSnapshot(cursor.sha, ctx.ref, ctx.ref_kind)
    current = history.RefSnapshot(ctx.head_sha, ctx.ref, ctx.ref_kind)
    return history.detect_anomaly(
        ctx.client,
        repo=ctx.repository,
        ref=ctx.ref,
        previous=previous,
        current=current,
    )


def _run_commits_anomaly(
    ctx: _StreamContext,
    cursor: Cursor,
    anomaly: history.Anomaly,
    *,
    before: Cursor | None,
) -> StreamResult:
    head = cursor.sha
    if anomaly.kind == "none":
        detail = f"no new commits since {head}"
        if not ctx.apply:
            return StreamResult(
                stream=COMMITS_STREAM,
                status=STREAM_UP_TO_DATE,
                anomaly="none",
                cursor_before=before,
                cursor_after=cursor,
                planned=0,
                detail=detail,
            )
        # Drive the empty plan anyway: ScanDriver.run is a no-op without pending work,
        # but it is what surfaces a BLOCKED intent or finishes a lost disposition.
        return _drive_stream(
            ctx,
            COMMITS_STREAM,
            [],
            cursor_before=before,
            anomaly="none",
            planned=0,
            detail=detail,
        )
    if anomaly.kind == "fast-forward":
        fragments = history.plan_fragments(
            ctx.client,
            repo=ctx.repository,
            ref=ctx.ref,
            baseline_sha=head,
            head_sha=ctx.head_sha,
        )
        events = [_commit_range_event(ctx, fragment) for fragment in fragments]
        detail = (
            f"{len(events)} contiguous range fragment(s) covering "
            f"{sum(len(fragment.commits) for fragment in fragments)} commit(s)"
        )
        if not ctx.apply:
            return StreamResult(
                stream=COMMITS_STREAM,
                status=STREAM_PLANNED if events else STREAM_UP_TO_DATE,
                anomaly=anomaly.kind,
                cursor_before=before,
                cursor_after=cursor,
                planned=len(events),
                detail=detail,
                next_action="--apply" if events else None,
            )
        return _drive_stream(
            ctx,
            COMMITS_STREAM,
            events,
            cursor_before=before,
            anomaly=anomaly.kind,
            planned=len(events),
            detail=detail,
        )
    if anomaly.kind in _HISTORY_RESET_ANOMALIES:
        if cursor.event_id.startswith(_HISTORY_RESET_EVENT_PREFIX):
            # One history-reset task per re-baseline decision (lead ruling): the cursor's
            # event id records that a reset task was already opened for this stream, so a
            # busy rewritten branch cannot flood the tracker.  Only an explicit
            # re-baseline clears it.  Still drive the empty plan first so a disposition
            # lost to a crash between commit_cursor and record is recovered (SCAN-R1-F4).
            if ctx.apply:
                settled = _settle_stream(ctx, COMMITS_STREAM, cursor_before=before)
                if settled.status == STREAM_BLOCKED:
                    result = _rebaseline_required_result(ctx, cursor, anomaly, before=before)
                    return replace(
                        result,
                        cursor_after=settled.cursor_after,
                        blocked=(*result.blocked, *settled.blocked),
                    )
            return _rebaseline_required_result(ctx, cursor, anomaly, before=before)
        task = _history_reset_task(ctx, anomaly)
        events = [
            EventPlan(
                event_id=task["upstream"]["event_id"],
                task_id=task["task_id"],
                payload=task,
                # Keep the commits cursor's sha on the last processed head: the
                # rewritten head is never adopted automatically.  The continuation
                # still records the event (and therefore de-duplicates it).
                cursor_sha=head,
            )
        ]
        detail = (
            f"{anomaly.detail}; one history-reset task accounts for the rewrite, and the commits "
            f"cursor stays at {head} until an operator re-baselines explicitly"
        )
        if not ctx.apply:
            return StreamResult(
                stream=COMMITS_STREAM,
                status=STREAM_PLANNED,
                anomaly=anomaly.kind,
                cursor_before=before,
                cursor_after=cursor,
                planned=1,
                detail=detail,
                next_action="--apply",
            )
        driven = _drive_stream(
            ctx,
            COMMITS_STREAM,
            events,
            cursor_before=before,
            anomaly=anomaly.kind,
            planned=1,
            detail=detail,
        )
        return replace(
            driven,
            status=STREAM_BLOCKED,
            next_action=_history_reset_next_action(ctx),
        )
    reason = anomaly.kind if anomaly.kind in {"ref-deleted"} else REASON_UNREACHABLE
    return StreamResult(
        stream=COMMITS_STREAM,
        status=STREAM_BLOCKED,
        anomaly=anomaly.kind,
        cursor_before=before,
        cursor_after=cursor,
        planned=0,
        blocked=(
            BlockedTask(
                task_id=None,
                reason=reason,
                detail=anomaly.detail,
            ),
        ),
        detail=anomaly.detail,
        next_action="repair the upstream ref or the recorded baseline; nothing was written",
    )


def _history_reset_next_action(ctx: _StreamContext) -> str:
    """The exact operator action after a history rewrite (same text in dry run and apply)."""
    return (
        "resolve the history-reset task, then re-baseline explicitly with "
        f"--apply --baseline {ctx.upstream.id}=<new head sha> or --apply --pin-head"
    )


def _rebaseline_required_result(
    ctx: _StreamContext,
    cursor: Cursor,
    anomaly: history.Anomaly,
    *,
    before: Cursor | None,
) -> StreamResult:
    """Report a rewritten stream whose single history-reset task is already recorded."""
    detail = (
        f"{anomaly.detail}; a history-reset task was already recorded for this stream "
        f"({cursor.event_id}), so no second task was created. The commits cursor stays at "
        f"{cursor.sha} until an operator re-baselines explicitly."
    )
    return StreamResult(
        stream=COMMITS_STREAM,
        status=STREAM_BLOCKED,
        anomaly=anomaly.kind,
        cursor_before=before,
        cursor_after=cursor,
        planned=0,
        blocked=(
            BlockedTask(
                task_id=None,
                reason=REASON_REBASELINE_REQUIRED,
                detail=detail,
            ),
        ),
        detail=detail,
        next_action=(
            f"re-baseline explicitly with --apply --baseline {ctx.upstream.id}=<new head sha> "
            "or --apply --pin-head"
        ),
    )


def _commit_range_event(ctx: _StreamContext, fragment: history.RangeFragment) -> EventPlan:
    task = _task_from_fragment(ctx, fragment)
    return EventPlan(
        event_id=_CANONICAL_RANGE_EVENT_ID,
        task_id=task["task_id"],
        payload=task,
        cursor_sha=fragment.head_sha,
    )


# --------------------------------------------------------------------------
# releases stream
# --------------------------------------------------------------------------
def _scan_releases(ctx: _StreamContext) -> StreamResult:
    repo, ref = ctx.repository, ctx.ref
    cursor = _get_cursor(ctx, RELEASES_STREAM)
    releases = _published_releases(ctx.client.iter_releases(repo))
    newest = max((release.id for release in releases), default=0)
    floor_event = f"{_RELEASE_PREFIX}{newest}"

    if cursor is None:
        if not ctx.apply:
            if _first_baseline_pins_head(ctx) or ctx.baseline_sha is not None:
                detail = (
                    f"would pin the release floor at {floor_event} (the newest existing release); "
                    "existing releases would not become tasks"
                )
                next_action = "--apply"
            else:
                detail = (
                    "no release floor is recorded; --apply would be refused until an operator "
                    f"pins it (newest existing release is {floor_event})"
                )
                next_action = _baseline_next_action(ctx)
            return StreamResult(
                stream=RELEASES_STREAM,
                status=STREAM_FIRST_BASELINE,
                anomaly="first-baseline",
                planned=0,
                detail=detail,
                next_action=next_action,
            )
        if _first_baseline_pins_head(ctx) or ctx.baseline_sha is not None:
            pinned = ctx.ledger.put_cursor(
                repo,
                ref,
                RELEASES_STREAM,
                Cursor.design(repo, ref, RELEASES_STREAM, sha="", event_id=floor_event, position=0),
            )
            settled = _settle_stream(ctx, RELEASES_STREAM, cursor_before=pinned)
            if settled.status == STREAM_BLOCKED:
                return settled
            return StreamResult(
                stream=RELEASES_STREAM,
                status=STREAM_FIRST_BASELINE,
                anomaly="first-baseline",
                cursor_before=None,
                cursor_after=pinned,
                planned=0,
                detail=(
                    f"pinned the release floor at {floor_event}; existing releases were not turned into tasks"
                ),
            )
        raise StateError(
            "refusing to scan releases without a baseline decision",
            detail=f"{ctx.upstream.id}: baseline is 'explicit' and no --baseline/--pin-head was given",
        )

    floor = _release_floor(ctx, cursor)
    # ``--pin-head`` deliberately does not re-pin a recorded release floor (lead ruling):
    # it is an explicit decision for the commits cursor only, so releases above the floor
    # are processed normally instead of being skipped.
    fresh = [release for release in releases if release.id > floor]
    fragments = (
        history.plan_events(
            ctx.client,
            repo=repo,
            ref=ref,
            baseline_sha=ctx.head_sha,
            head_sha=ctx.head_sha,
            releases=fresh,
        )
        if fresh
        else []
    )
    events = [
        _release_event(ctx, fragment) for fragment in fragments if fragment.event_kind == taskgen.RELEASE_KIND
    ]
    detail = f"{len(events)} new release(s) after release:{floor}"
    if not ctx.apply:
        return StreamResult(
            stream=RELEASES_STREAM,
            status=STREAM_PLANNED if events else STREAM_UP_TO_DATE,
            anomaly=None,
            cursor_before=cursor,
            cursor_after=cursor,
            planned=len(events),
            detail=detail,
            next_action="--apply" if events else None,
        )
    return _drive_stream(
        ctx,
        RELEASES_STREAM,
        events,
        cursor_before=cursor,
        anomaly=None,
        planned=len(events),
        detail=detail,
    )


def _published_releases(releases: Iterable[ReleaseInfo]) -> list[ReleaseInfo]:
    """Visible releases in ascending id order; drafts are not published events."""
    return sorted((release for release in releases if not release.draft), key=lambda item: item.id)


def _release_floor(ctx: _StreamContext, cursor: Cursor) -> int:
    event_id = cursor.event_id
    if not event_id.startswith(_RELEASE_PREFIX) or not event_id[len(_RELEASE_PREFIX) :].isdigit():
        raise StateError(
            "the recorded releases cursor does not name a release floor",
            detail=f"{ctx.repository} {ctx.ref}: event_id={event_id!r}",
        )
    return int(event_id[len(_RELEASE_PREFIX) :])


def _release_event(ctx: _StreamContext, fragment: history.RangeFragment) -> EventPlan:
    task = _task_from_fragment(ctx, fragment)
    return EventPlan(
        event_id=fragment.event_id,
        task_id=task["task_id"],
        payload=task,
        cursor_sha="",
    )


# --------------------------------------------------------------------------
# security stream
# --------------------------------------------------------------------------
def _scan_security(ctx: _StreamContext) -> StreamResult:
    repo, ref = ctx.repository, ctx.ref
    cursor = _get_cursor(ctx, SECURITY_STREAM)
    try:
        advisories = list(ctx.client.iter_advisories(repo))
    except (AdvisoryAccessError, AuthError) as exc:
        detail = (
            "the security-advisory endpoint is not accessible for this repository; this is "
            "never reported as 'no advisories'"
        )
        return StreamResult(
            stream=SECURITY_STREAM,
            status=STREAM_BLOCKED,
            anomaly=None,
            cursor_before=cursor,
            cursor_after=cursor,
            planned=0,
            blocked=(
                BlockedTask(
                    task_id=None,
                    reason=REASON_ADVISORY_INACCESSIBLE,
                    detail=str(exc),
                ),
            ),
            detail=detail,
            next_action=(
                "grant the token access to the security-advisories API (GHAS) or remove "
                "'security' from [[upstream]].track"
            ),
        )
    if not advisories:
        detail = "no published advisories"
        if not ctx.apply:
            return StreamResult(
                stream=SECURITY_STREAM,
                status=STREAM_UP_TO_DATE,
                anomaly=None,
                cursor_before=cursor,
                cursor_after=cursor,
                planned=0,
                detail=detail,
            )
        # An empty advisory list is still a no-work path for the driver: recover a lost
        # disposition and surface a BLOCKED intent (SCAN-R1-F4).
        return _drive_stream(
            ctx,
            SECURITY_STREAM,
            [],
            cursor_before=cursor,
            anomaly=None,
            planned=0,
            detail=detail,
        )
    fragments = history.plan_events(
        ctx.client,
        repo=repo,
        ref=ref,
        baseline_sha=ctx.head_sha,
        head_sha=ctx.head_sha,
        advisories=advisories,
    )
    severity_by_key = {f"{item.ghsa_id}@{item.updated_at}": item.severity for item in advisories}
    events: list[EventPlan] = []
    skipped: list[str] = []
    for fragment in fragments:
        if fragment.event_kind != taskgen.SECURITY_KIND:
            continue
        task = _task_from_fragment(
            ctx,
            fragment,
            severity=severity_by_key.get(fragment.event_key or ""),
        )
        task_id = task["task_id"]
        if _advisory_accounted_for(ctx.ledger, task_id):
            skipped.append(task_id)
            continue
        events.append(
            EventPlan(
                event_id=fragment.event_id,
                task_id=task_id,
                payload=task,
                cursor_sha="",
            )
        )
    detail = (
        f"{len(advisories)} published advisory(ies); {len(events)} to create, {len(skipped)} already recorded"
    )
    if not ctx.apply:
        return StreamResult(
            stream=SECURITY_STREAM,
            status=STREAM_PLANNED if events else STREAM_UP_TO_DATE,
            anomaly=None,
            cursor_before=cursor,
            cursor_after=cursor,
            planned=len(events),
            skipped=tuple(skipped),
            detail=detail,
            next_action="--apply" if events else None,
        )
    return _drive_stream(
        ctx,
        SECURITY_STREAM,
        events,
        cursor_before=cursor,
        anomaly=None,
        planned=len(events),
        detail=detail,
        skipped_before=tuple(skipped),
    )


def _advisory_accounted_for(ledger: Ledger | None, task_id: str) -> bool:
    """Whether the ledger already accounts for an advisory task.

    An advisory is new iff the ledger holds no record *and* no non-abandoned intent
    for its task id.  An abandoned (BLOCKED) intent is deliberately planned again so
    the driver re-reports the block instead of hiding it.
    """
    if ledger is None:
        return False
    if ledger.find_task(task_id) is not None:
        return True
    intent = ledger.get_intent(task_id)
    return intent is not None and intent.state != "abandoned"


# --------------------------------------------------------------------------
# driving a stream
# --------------------------------------------------------------------------
def _drive_stream(
    ctx: _StreamContext,
    stream: str,
    events: Sequence[EventPlan],
    *,
    cursor_before: Cursor | None,
    anomaly: str | None,
    planned: int,
    detail: str | None,
    skipped_before: tuple[str, ...] = (),
) -> StreamResult:
    if ctx.scan.driver is None:  # pragma: no cover - apply always builds one
        raise StateError("a scan --apply requires a configured ScanDriver")
    try:
        outcome = ctx.scan.driver.run(ctx.repository, ctx.ref, stream, events)
    except BlockedError as exc:
        return _blocked_stream_result(
            ctx,
            stream,
            exc,
            cursor_before=cursor_before,
            anomaly=anomaly,
            planned=planned,
        )
    return _outcome_result(
        outcome,
        cursor_before=cursor_before,
        anomaly=anomaly,
        planned=planned,
        detail=detail,
        skipped_before=skipped_before,
    )


def _outcome_result(
    outcome: ScanOutcome,
    *,
    cursor_before: Cursor | None,
    anomaly: str | None,
    planned: int,
    detail: str | None,
    skipped_before: tuple[str, ...] = (),
) -> StreamResult:
    handled = bool(outcome.created or outcome.adopted or outcome.verified)
    return StreamResult(
        stream=outcome.stream,
        status=STREAM_APPLIED if handled else STREAM_UP_TO_DATE,
        anomaly=anomaly,
        cursor_before=cursor_before,
        cursor_after=outcome.cursor,
        planned=planned,
        created=outcome.created,
        adopted=outcome.adopted,
        verified=outcome.verified,
        recorded=outcome.recorded,
        skipped=tuple(dict.fromkeys((*skipped_before, *outcome.skipped))),
        detail=detail,
    )


def _blocked_stream_result(
    ctx: _StreamContext,
    stream: str,
    exc: BlockedError,
    *,
    cursor_before: Cursor | None,
    anomaly: str | None,
    planned: int,
) -> StreamResult:
    cursor_after = _get_cursor(ctx, stream)
    return StreamResult(
        stream=stream,
        status=STREAM_BLOCKED,
        anomaly=anomaly,
        cursor_before=cursor_before,
        cursor_after=cursor_after,
        planned=planned,
        blocked=(
            BlockedTask(
                task_id=exc.task_id,
                reason=exc.reason or "blocked",
                detail=exc.detail,
            ),
        ),
        detail=f"a BLOCKED ledger intent stops this stream: {exc.message}",
        next_action=(
            "resolve the BLOCKED intent explicitly (ledger status/resolve) before the stream "
            "can advance; other streams were still scanned"
        ),
    )


def _get_cursor(ctx: _StreamContext, stream: str) -> Cursor | None:
    if ctx.ledger is None:
        return None
    return ctx.ledger.get_cursor(ctx.repository, ctx.ref, stream)


def _settle_stream(
    ctx: _StreamContext,
    stream: str,
    *,
    cursor_before: Cursor | None = None,
) -> StreamResult:
    """Drive an empty plan under ``--apply`` so recovery and the blocked probe always run.

    ``ScanDriver.run`` with no events is a cheap no-op unless a verified intent lost its
    disposition to a crash (:meth:`ScanDriver.recover_records`) or the stream is durably
    BLOCKED; both states must not be skipped by a no-work path (SCAN-R1-F4).
    """
    return _drive_stream(
        ctx,
        stream,
        [],
        cursor_before=cursor_before,
        anomaly=None,
        planned=0,
        detail=None,
    )


def _dry_run_blocked_result(
    scan: _ScanContext,
    plan: _UpstreamPlan,
    stream: str,
    result: StreamResult,
) -> StreamResult:
    """Report BLOCKED ledger intents on a dry run without ever driving the stream.

    ``ScanDriver.run`` performs this probe before its first write, so a dry run must show
    the same verdict or it would report green for a wedged stream (SCAN-R1-F3).  This is
    a read (``blocked_intents``) and writes nothing.
    """
    ledger = scan.ledger
    if ledger is None or result.status == STREAM_BLOCKED:
        return result
    blocked = ledger.blocked_intents(plan.repository, ref=plan.ref, stream=stream)
    if not blocked:
        return result
    entries = tuple(
        BlockedTask(
            task_id=intent.task_id,
            reason=intent.reason or "blocked",
            detail=intent.reason_detail,
        )
        for intent in blocked
    )
    detail = (
        f"{len(blocked)} BLOCKED ledger intent(s) stop this stream; a dry run reports the block "
        "read-only and never drives the stream (--apply would refuse it before writing)"
    )
    return replace(
        result,
        status=STREAM_BLOCKED,
        blocked=entries,
        detail=detail,
        next_action=("resolve the BLOCKED intent(s) explicitly; --apply will refuse this stream until then"),
    )


def _refuse_rebaseline_with_outstanding(ctx: _StreamContext, stream: str) -> None:
    """An explicit re-baseline may not skip an unconfirmed event."""
    ledger = ctx.ledger
    if ledger is None:  # pragma: no cover - re-baseline only runs under --apply
        raise StateError("an explicit re-baseline requires a ledger")
    outstanding = [
        intent
        for intent in ledger.pending_intents(ctx.repository, ref=ctx.ref, stream=stream)
        if intent.state in OUTSTANDING_INTENT_STATES
    ]
    if outstanding:
        first = outstanding[0]
        raise StateError(
            f"refusing to re-baseline {stream} while an intent is outstanding",
            detail=(
                f"{first.task_id} is {first.state}; verify it or resolve it explicitly before "
                "moving the baseline"
            ),
        )
    blocked = ledger.blocked_intents(ctx.repository, ref=ctx.ref, stream=stream)
    if blocked:
        first = blocked[0]
        raise StateError(
            f"refusing to re-baseline {stream} while an intent is BLOCKED",
            detail=(
                f"{first.task_id} is BLOCKED ({first.reason or 'unknown reason'}); the ledger "
                "would refuse the rewind, so resolve it first"
            ),
        )


# --------------------------------------------------------------------------
# task construction (display text is deterministic and never uses mutable fields)
# --------------------------------------------------------------------------
def _task_from_fragment(
    ctx: _StreamContext,
    fragment: history.RangeFragment,
    *,
    severity: str | None = None,
) -> dict[str, Any]:
    return taskgen.task_from_fragment(
        fragment,
        target_repo=ctx.target,
        repository=ctx.repository,
        ref=ctx.ref,
        title=_fragment_title(ctx, fragment),
        requirements=_fragment_requirements(ctx, fragment),
        acceptance=_fragment_acceptance(ctx, fragment),
        severity=severity,
    )


def _history_reset_task(ctx: _StreamContext, anomaly: history.Anomaly) -> dict[str, Any]:
    return taskgen.task_from_anomaly(
        anomaly,
        target_repo=ctx.target,
        repository=ctx.repository,
        ref=ctx.ref,
        title=_clip(
            f"Re-baseline {ctx.repository} {ctx.ref} after an upstream history rewrite",
            _MAX_TITLE,
        ),
        requirements=_history_reset_requirements(ctx),
        acceptance=_HISTORY_RESET_ACCEPTANCE,
    )


def _fragment_title(ctx: _StreamContext, fragment: history.RangeFragment) -> str:
    kind = fragment.event_kind
    if kind == taskgen.COMMIT_RANGE_KIND:
        title = (
            f"Port upstream {ctx.repository} {ctx.ref} commits "
            f"{_short(fragment.base_sha)}..{_short(fragment.head_sha)}"
        )
    elif kind == taskgen.RELEASE_KIND:
        title = f"Port upstream release {fragment.event_key} from {ctx.repository}"
    elif kind == taskgen.SECURITY_KIND:
        ghsa = (fragment.event_key or "").split("@", 1)[0]
        title = f"Assess upstream security advisory {ghsa} in {ctx.repository}"
    else:  # pragma: no cover - taskgen rejects other kinds first
        title = f"Upstream event {fragment.event_id} in {ctx.repository}"
    return _clip(title, _MAX_TITLE)


def _fragment_requirements(ctx: _StreamContext, fragment: history.RangeFragment) -> tuple[str, ...]:
    kind = fragment.event_kind
    if kind == taskgen.COMMIT_RANGE_KIND:
        return (
            _clip_item(
                f"Review every upstream commit in {_short(fragment.base_sha)}.."
                f"{fragment.head_sha} and decide what must be ported"
            ),
            _clip_item(f"Keep the ported behaviour compatible with {ctx.target}"),
            "Record each ported or skipped change with a reason and a downstream reference",
        )
    if kind == taskgen.RELEASE_KIND:
        return (
            _clip_item(f"Read the release notes for {fragment.event_key} and decide what to port"),
            _clip_item(f"Keep the ported behaviour compatible with {ctx.target}"),
            "Record each ported or skipped change with a reason and a downstream reference",
        )
    ghsa = (fragment.event_key or "").split("@", 1)[0]
    return (
        _clip_item(f"Assess advisory {ghsa} against {ctx.target}"),
        "Do not publish undisclosed vulnerability details; route them to the private "
        "security process until the advisory is public",
        "Record affected versions, severity and the mitigation decision",
    )


def _fragment_acceptance(ctx: _StreamContext, fragment: history.RangeFragment) -> tuple[str, ...]:
    if fragment.event_kind == taskgen.SECURITY_KIND:
        return _SECURITY_ACCEPTANCE
    return _PORT_ACCEPTANCE


def _history_reset_requirements(ctx: _StreamContext) -> tuple[str, ...]:
    return (
        _clip_item(
            f"The upstream history for {ctx.repository} {ctx.ref} was rewritten; nothing may "
            "be fast-forwarded until an operator re-baselines"
        ),
        "Compare the rewritten history with the recorded baseline and decide what was lost",
        _clip_item(
            f"After this task is resolved, re-baseline explicitly with --apply --baseline "
            f"{ctx.upstream.id}=<sha> or --apply --pin-head (the skipped history is not scanned)"
        ),
    )


_PORT_ACCEPTANCE = (
    "The ported change (or an explicit deferral) is recorded with its downstream reference",
    "Tests cover the ported behaviour",
    "The disposition (ported/equivalent/not-applicable/deferred/blocked) is recorded with evidence",
)
_SECURITY_ACCEPTANCE = (
    "The exposure of the configured target to the advisory is assessed",
    "The mitigation (upgrade, patch or explicit acceptance) is recorded",
    "The disposition is recorded with evidence, without publishing undisclosed details",
)
_HISTORY_RESET_ACCEPTANCE = (
    "The rewrite is understood and the re-baseline decision is recorded",
    "No task is created for the skipped history",
    "The stream advances only after the explicit re-baseline",
)


def _short(sha: str | None) -> str:
    return "baseline" if sha is None else sha[:12]


def _clip(text: str, limit: int) -> str:
    """Clip display text to a contract limit (the value is display-only)."""
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _clip_item(text: str) -> str:
    return _clip(text, _MAX_TEXT_ITEM)


# --------------------------------------------------------------------------
# exit code
# --------------------------------------------------------------------------
def _report_exit_code(upstreams: Sequence[UpstreamResult]) -> int:
    if any(upstream.status == STATUS_BLOCKED for upstream in upstreams):
        return EXIT_STATE
    if any(upstream.status == STATUS_REFUSED for upstream in upstreams):
        return EXIT_POLICY
    return EXIT_OK


def _default_owner() -> str:
    """A unique, ledger-legal lease owner: alphanumerics, dots and hyphens only.

    The ledger's ``validate_owner`` shape is deliberately narrow (no ``/``, ``:``,
    ``@`` or token-shaped text), so the executor identity is built from a host slug
    and the pid instead of a URL or ``user@host`` form.
    """
    host = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "host"
    slug = re.sub(r"[^A-Za-z0-9-]+", "-", host).strip("-")[:32] or "host"
    owner = f"upstream-sync.{slug}.{os.getpid()}"
    return owner if len(owner) <= 64 else owner[:64].rstrip(".-")


__all__ = [
    "COMMITS_STREAM",
    "RELEASES_STREAM",
    "REPORT_VERSION",
    "SECURITY_STREAM",
    "BlockedTask",
    "ScanReport",
    "StreamResult",
    "UpstreamResult",
    "run_scan",
]

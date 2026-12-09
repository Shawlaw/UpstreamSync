"""Issue creation, label projection and the write-side scan record (task U06).

``issue_writer`` is the **only** module in UpstreamSync that creates issues
(``docs/architecture.md`` §``issue_writer.py``, layering rule 2).  A write is not a
single API call: it is a small policy pipeline, and every stage fails closed before
the next one is allowed to run.

The pipeline (``write`` and its driver-facing twin ``create_task_issue``)
-----------------------------------------------------------------------
1. **Explicit target.**  The direct ``write(task, *, target, ...)`` API takes ``target``
   explicitly and refuses unless it equals ``config.repository`` (``PolicyError``,
   exit 7); there is no ambient default and no "current repository" (a missing target
   is a ``TypeError``, an explicit ``None`` a ``ConfigError``).  The driver-facing
   ``create_task_issue(event)`` takes the same target from ``config.repository``:
   ``PlannedEvent.repo`` is the ledger's *scanned upstream* key, never a write
   destination, so no adapter is needed to run a real upstream scan.
2. **Payload re-validation.**  The payload is re-checked against the frozen contract
   with :func:`upstream_sync.contracts.validate` *and*
   :func:`upstream_sync.contracts.verify_task_identity` immediately before writing.
   Callers are untrusted; "the scan validated it" is not evidence.  ``maintainer``
   payloads need their trusted ``maintainer_key`` because the contract cannot carry
   the maintainer identity (see ``contracts.verify_task_identity``).
3. **Upstream allowlist.**  A ``upstream-sync`` payload may only name a repository
   from ``config.upstreams`` (case-insensitively, but the payload itself must use the
   API's canonical ``full_name``).  The check runs before any client call, so a
   hostile payload cannot make the writer fetch or publish data about an
   unconfigured repository (targets come only from the configuration allowlist; see
   ``docs/security.md``).
4. **Display link derivation.**  ``upstream.compare_url`` is never trusted: it is
   recomputed from the allowlisted upstream and the payload's ``from_sha``/``to_sha``
   via :func:`upstream_sync.taskgen.event_url` and any mismatch is refused, so a
   private repository path can never be smuggled into a public issue body.
5. **Identity hygiene.**  ``upstream.event_id`` must be a ledger-valid event id (it
   is published in the scan record, and the ledger refuses whitespace).  The
   payload's own task id is exempt everywhere; a *foreign* ``task-<64 hex>`` token in
   the free-form display text (title/requirements/acceptance) is neutralised before
   rendering so it cannot parse as an identity, rather than being refused (a refusal
   would permanently block the immutable event).  Cross-references by issue URL are
   unaffected.
6. **Visibility gate.**  The upstream and target repositories are resolved with the
   GitHub API and handed to :func:`upstream_sync.github.api.assert_safe_target`, so a
   private/internal upstream can never be published into a public issue.  Unknown
   visibility fails closed.  The API's canonical ``full_name`` for both repositories
   must equal the configured spelling, so a case-confusion or a typo can never select
   a different target than the allowlist entry.
7. **Dedup before create.**  The target repository's issues are searched with
   ``state="all"`` (closed issues count), fully paginated and with pull requests
   excluded, for the *exact* ``task_id`` declared by a ``<!-- issue-task:v1 -->``
   envelope (parsed by :func:`upstream_sync.taskgen.parse_issue_body`).  A marker is
   adopted instead of duplicated; the search is re-read a bounded number of times to
   ride out GitHub's eventual consistency before it may conclude "absent".
8. **Labels, then create.**  Labels are derived from ``task.type`` through the
   documented :data:`LABELS_BY_TYPE` mapping, created idempotently with
   ``GitHubClient.ensure_labels`` (a concurrent ``already_exists`` is a reuse, never a
   failure), and only then attached to the new issue.  A label failure therefore
   cannot leave a half-provisioned issue behind.
9. **No authorization is implied.**  The issue is opened, never closed, never
   assigned and never labelled ``approved``/``ready``.  The body is machine metadata
   plus a display-only summary; nothing in it grants a permission, names a secret or
   selects a target.  The default state is unclaimed (``PROTOCOL.md`` §状态机).

Dedup/adopt algorithm (the part that must never duplicate an issue)
-------------------------------------------------------------------
``find_task_issue`` and every create path call :meth:`IssueWriter._find_marker`::

    for attempt in 1..search_attempts:
        scan every issue of the target (state=all, paginated, PRs skipped)
            body parses as a validated issue-task envelope:
                envelope declares a different task id ....... ignore (not our identity)
                envelope declares our task id but another
                  repository ................................ BLOCKED (same id, different content)
                envelope declares our task id and our
                  repository ................................ adopt
            body does not parse (missing marker / malformed JSON / schema or
            identity violation):
                our exact task-id token appears in the candidate envelope
                  region (first opening marker .. last closing marker,
                  or the whole body when a marker half is missing or the
                  order is inverted) ....................... BLOCKED (ambiguous envelope)
                otherwise .................................... ignore (prose only, no identity)
        if found: adopt it
        sleep(retry_delay)
    conclude "absent" and (only from a create path) create

Identity comes **only from the machine envelope**.  A prose citation of a task id
outside every marker - which is where the renderer puts the display summary - is not
an identity and can never block a stream: cross-referencing issues is an intended
workflow for the projects that consume this contract.  ``BLOCKED`` is reserved for
"same id, different content" inside a valid envelope (``PROTOCOL.md`` §幂等键) and for a
body whose envelope region claims the id but cannot be parsed - including duplicated or
half-truncated marker pairs, which must never be mistaken for "absent" (U06R2-F1).  A
body that carries the exact id in a valid envelope but different display content is
compared with the payload we are about to write and also becomes a durable
``BLOCKED``.

Failure and eventual-consistency behaviour
------------------------------------------
A create that raises is resolved by the U05 recovery table and never by a blind
resend: :class:`~upstream_sync.ledger.base.ScanDriver` writes ``creating`` before the
network call, searches the marker (closed issues included) with bounded retries and
either adopts what exists or fails closed with
:class:`~upstream_sync.ledger.records.BlockedError` (exit 6).  The cursor only moves
after the body was verified to carry the exact task id, so a failed create leaves the
ledger exactly where it was.  This module never retries a ``POST`` itself: it either
returns the created issue, returns the adopted one, or raises.

The scan record
---------------
:class:`WriteRecord` is the verifiable evidence of one write: task id, event id,
target and upstream repository, upstream sha, issue number/url, SHA-256 of the body,
timestamp, labels and both visibilities.  :meth:`WriteRecord.evidence` projects it
onto the ledger's *shaped* evidence vocabulary
(``ledger.records.EVIDENCE_KINDS``: sha, event id, positive integer, https URL,
timestamp, boolean, list of https URLs) so the ``record`` step of
:class:`~upstream_sync.ledger.base.ScanDriver` can persist it - including through the
remote backend, whose public state document refuses free text.  There is deliberately
no free-text key: the body digest travels on this record and durably in the intent
(``Intent.body_digest``, written by ``mark_intent_verified``), never in the evidence.
The projection carries no token, no body text and no file contents.  The event id is
validated before it can reach the record, so ``evidence()`` is always publishable.

Taskgen (the renderer and parser are not reimplemented here)
------------------------------------------------------------
``docs/architecture.md`` §``taskgen.py`` owns ``render_issue_body``, ``parse_issue_body``
and the derived display links.  U04 is merged, so this module imports those
functions directly and only adds the write-side policy around them: there is no
second renderer and no second parser.  Dedup calls ``taskgen.parse_issue_body`` for
every candidate body; the only local body logic is :func:`_envelope_region`, which
locates the candidate region (first opening marker to last closing marker, or the
whole body when the marker pair is incomplete/inverted) so that, for a *malformed*
envelope, the requested task id is still found and blocked instead of being read as
absent.

Everything is injectable
------------------------
``clock``/``sleep`` and the retry bounds are constructor arguments so tests can prove
eventual consistency and the retry bound without waiting or flaking.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .config import Config
from .contracts import dumps_canonical, loads_strict, split_event_id, validate, verify_task_identity
from .errors import ConfigError, ContractError, NetworkError, PolicyError
from .github.api import MAX_ISSUE_TITLE, GitHubClient, RepoInfo, assert_safe_target
from .ledger.base import CreatedIssue, IssueSnapshot, PlannedEvent
from .ledger.records import BlockedError, digest_text, utc_now, validate_event_id
from .taskgen import (
    ENVELOPE_END_MARKER,
    ENVELOPE_MARKER,
    event_url,
    parse_issue_body,
    render_issue_body,
)

# --------------------------------------------------------------------------
# frozen contract values and module limits
# --------------------------------------------------------------------------
SOURCE_UPSTREAM = "upstream-sync"
SOURCE_MAINTAINER = "maintainer"

#: Task ``type`` -> display label.  The contract's ``type`` enum *is* the closed
#: vocabulary, so the mapping is deliberately the identity: a label can only ever
#: name a type the contract already permits, and an unknown type is a
#: :class:`~upstream_sync.errors.ContractError`, never a guessed label.  Labels are a
#: display projection only - they never authorize execution (``PROTOCOL.md`` §Claim 与证据).
LABELS_BY_TYPE: Mapping[str, str] = {
    "upstream.port": "upstream.port",
    "upstream.security": "upstream.security",
    "upstream.history-reset": "upstream.history-reset",
    "feature": "feature",
    "bug": "bug",
    "docs": "docs",
    "test": "test",
    "dependency": "dependency",
}

#: Marker searches performed before "absent" is believed (injectable).
DEFAULT_SEARCH_ATTEMPTS = 3
#: Delay between those searches, in seconds (tests pass ``0.0``).
DEFAULT_RETRY_DELAY = 0.5

_TASK_ID_RE = re.compile(r"^task-[0-9a-f]{64}$")
#: An exact task-id token in text: not a prefix/suffix of a longer identifier.
_TASK_ID_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z_-])task-[0-9a-f]{64}(?![0-9A-Za-z_-])")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# --------------------------------------------------------------------------
# value objects
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class WriteRecord:
    """Verifiable evidence of one issue write (never an authorization).

    Produced by :meth:`IssueWriter.write` / :meth:`IssueWriter.create_task_issue` and
    available from :meth:`IssueWriter.record_for` after a driver-driven create.  The
    body itself is intentionally absent - a body may contain private upstream text and
    must not be copied into a log or ledger.  :attr:`body_digest` is the verifiable
    summary of that body; it is carried here and durably on the resolved intent, never
    in the (free-text-free) ledger evidence.
    """

    task_id: str
    event_id: str
    target_repo: str
    upstream_repo: str
    upstream_sha: str
    issue_number: int
    issue_url: str | None
    body_digest: str
    created: bool
    labels: tuple[str, ...]
    written_at: str
    upstream_visibility: str
    target_visibility: str

    @property
    def adopted(self) -> bool:
        """Whether this write adopted a pre-existing issue instead of creating one."""
        return not self.created

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection for logs and reports (no body, no secrets)."""
        return {
            "task_id": self.task_id,
            "event_id": self.event_id,
            "target_repo": self.target_repo,
            "upstream_repo": self.upstream_repo,
            "upstream_sha": self.upstream_sha,
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "body_digest": self.body_digest,
            "created": self.created,
            "adopted": self.adopted,
            "labels": list(self.labels),
            "written_at": self.written_at,
            "upstream_visibility": self.upstream_visibility,
            "target_visibility": self.target_visibility,
        }

    def evidence(self) -> dict[str, Any]:
        """Project the record onto the ledger's *shaped* evidence vocabulary.

        Every key is a member of ``ledger.records.EVIDENCE_KINDS`` and every value
        matches that key's shape: sha, event id, positive integer, https URL, timestamp,
        boolean or list of https URLs.  U05 review F3 removed the free-text keys
        (``note``/``summary``/``reason``) because the remote state document is public
        metadata, so this projection carries no prose at all.  The body digest is not
        evidence: it stays on :attr:`body_digest` and durably on the intent
        (``Intent.body_digest``).  ``commit_sha`` is only emitted for a commit-range
        event (a point event's ``to_sha`` is a synthetic identity anchor, not a commit).
        """
        evidence: dict[str, Any] = {
            "issue_number": self.issue_number,
            "verified_at": self.written_at,
        }
        if self.issue_url:
            evidence["issue_url"] = self.issue_url
            evidence["references"] = [self.issue_url]
        if self.event_id:
            evidence["event_id"] = self.event_id
            if _FULL_SHA_RE.fullmatch(self.upstream_sha) and self.event_id.startswith("commit-range:"):
                evidence["commit_sha"] = self.upstream_sha
        return evidence


@dataclass(frozen=True, slots=True)
class _Prepared:
    """Everything a write needs, after target/payload/allowlist/visibility validation."""

    payload: dict[str, Any]
    target: str
    task_id: str
    event_id: str
    title: str
    body: str
    labels: tuple[str, ...]
    upstream_repo: str
    upstream_visibility: str
    target_visibility: str
    maintainer_key: str | None = None


# --------------------------------------------------------------------------
# the writer
# --------------------------------------------------------------------------
class IssueWriter:
    """The only code path allowed to create issues.

    ``config`` supplies the single allowed write target (``config.repository``) and
    the upstream allowlist (``config.upstreams``); the client supplies GitHub access.
    The class also implements the three-method
    :class:`~upstream_sync.ledger.base.ScanBackend` protocol so
    :class:`~upstream_sync.ledger.base.ScanDriver` can drive
    ``intent -> create -> verify -> commit_cursor -> record`` against it.
    """

    def __init__(
        self,
        config: Config,
        client: GitHubClient,
        *,
        search_attempts: int = DEFAULT_SEARCH_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not isinstance(config, Config):
            raise ConfigError(
                "IssueWriter requires a validated Config; refusing to write without one",
                detail=f"got {type(config).__name__}",
            )
        if isinstance(search_attempts, bool) or not isinstance(search_attempts, int) or search_attempts < 1:
            raise ConfigError(
                "search_attempts must be an integer >= 1",
                detail=repr(search_attempts),
            )
        if isinstance(retry_delay, bool) or not isinstance(retry_delay, (int, float)) or retry_delay < 0:
            raise ConfigError("retry_delay must be a non-negative number", detail=repr(retry_delay))
        self._config = config
        self._client = client
        self._search_attempts = search_attempts
        self._retry_delay = float(retry_delay)
        self._clock = clock
        self._sleep = sleep
        self._last_records: dict[str, WriteRecord] = {}

    # -- introspection ---------------------------------------------------
    @property
    def config(self) -> Config:
        return self._config

    @property
    def client(self) -> GitHubClient:
        return self._client

    @property
    def target(self) -> str:
        """The one repository this writer may write to (``config.repository``)."""
        return self._config.repository

    @property
    def search_attempts(self) -> int:
        return self._search_attempts

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"IssueWriter(target={self.target!r}, searches={self._search_attempts})"

    # -- public API ------------------------------------------------------
    def write(
        self,
        task: Mapping[str, Any],
        *,
        target: str | None,
        maintainer_key: str | None = None,
        event_id: str | None = None,
        upstream_sha: str | None = None,
    ) -> WriteRecord:
        """Validate, dedup, label and create (or adopt) the issue for ``task``.

        ``target`` is required and must equal ``config.repository``; see the module
        docstring for the full pipeline.  Returns the verifiable
        :class:`WriteRecord`.  Raises :class:`~upstream_sync.errors.PolicyError` for a
        target/allowlist/visibility refusal, ``ContractError`` for a payload violation,
        ``BlockedError`` when the remote state is ambiguous, and the client's
        ``NetworkError``/``AuthError`` when the create call itself fails (the ledger
        is not touched by this module, so a failure cannot advance a cursor).
        """
        prepared = self._prepare(task, target=target, maintainer_key=maintainer_key)
        resolved_event_id = validate_event_id(event_id) if event_id else prepared.event_id
        resolved_sha = _derived_sha(prepared.payload)
        if upstream_sha is not None:
            resolved_sha = _require_sha_or_empty(upstream_sha)
        record, _body = self._write(
            prepared,
            event_id=resolved_event_id,
            upstream_sha=resolved_sha,
        )
        return record

    # -- ScanBackend -----------------------------------------------------
    def find_task_issue(self, task_id: str) -> IssueSnapshot | None:
        """Return the issue whose envelope carries ``task_id`` (open or closed).

        ``None`` means the search positively concluded "absent" after the bounded
        re-reads; a conflict or an ambiguous duplicate raises
        :class:`~upstream_sync.ledger.records.BlockedError` instead of guessing.  A
        maintainer body needs its trusted ``maintainer_key`` to be parsed at all, so
        the scan interface (which only handles upstream events) finds no maintainer
        marker and fails closed rather than duplicating one.
        """
        task_id = _validate_task_id(task_id)
        found = self._find_marker(task_id)
        return None if found is None else found[0]

    def create_task_issue(self, event: PlannedEvent) -> CreatedIssue:
        """Create the issue for one planned event (the only side effect in a scan).

        ``PlannedEvent.repo`` is the **scanned upstream** repository - the ledger keys
        cursors and intents by ``(upstream repo, ref, stream)`` and the driver is
        invoked as ``ScanDriver.run(upstream_repo, ...)`` - so it is never a write
        destination and is deliberately not used as one here.  The write target is
        always ``config.repository``; the payload's own ``repository`` field, which the
        contract identity binds, must agree with it (checked by :meth:`_prepare`), so a
        real upstream scan needs no adapter.

        For an ``upstream-sync`` task the ledger key and the task's upstream must also
        name the same repository: ``event.repo`` must equal the payload's
        ``upstream.repository`` (both the API-canonical ``full_name``), otherwise the
        cursor would be parked under a different upstream than the task describes.  A
        mismatch is a ``PolicyError`` before any client call.  A ``maintainer`` payload
        has no upstream block, so the check does not apply to it.

        The create path re-runs the entire pipeline (target, contract, allowlist,
        identity hygiene, visibility, dedup, labels) rather than trusting that the
        driver validated anything.  The returned ``body`` is the body that was
        submitted (or the adopted issue's body), so the driver can cross-check the
        exact task id immediately.
        """
        if not isinstance(event, PlannedEvent):  # pragma: no cover - defensive typing
            raise ContractError("create_task_issue expects a PlannedEvent", detail=type(event).__name__)
        if event.payload is None:
            raise ContractError(
                "the planned event carries no task payload",
                detail=f"{event.task_id}: a create needs the contract task to render",
            )
        _require_event_repo_matches_payload_upstream(event)
        prepared = self._prepare(event.payload, target=self.target)
        if prepared.task_id != event.task_id:
            raise ContractError(
                "the planned event's task id does not match its payload",
                detail=f"event {event.task_id}, payload {prepared.task_id}",
            )
        record, body = self._write(
            prepared,
            event_id=validate_event_id(event.event_id),
            upstream_sha=_require_sha_or_empty(event.cursor_sha),
        )
        return CreatedIssue(number=record.issue_number, url=record.issue_url, body=body)

    def read_issue(self, number: int) -> IssueSnapshot | None:
        """Read one issue back by number, or ``None`` when it is not visible.

        ``github/api.py`` deliberately exposes no single-issue GET (U02's surface is
        fixed), so this reads the paginated issue list and filters.  It is only used
        by the driver's bounded read-back, not by the dedup path.
        """
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ContractError("issue number must be a positive integer", detail=repr(number))
        for issue in self._client.iter_issues(self.target, state="all"):
            if issue.is_pull_request:
                continue
            if issue.number == number:
                return IssueSnapshot(
                    number=issue.number,
                    body=issue.body or "",
                    state=issue.state,
                    url=issue.html_url,
                )
        return None

    # -- labels ----------------------------------------------------------
    def ensure_labels(
        self,
        task: Mapping[str, Any],
        *,
        target: str | None,
        maintainer_key: str | None = None,
    ) -> tuple[str, ...]:
        """Create the labels implied by ``task.type`` in ``target`` (idempotent).

        Label creation is itself a write, so it goes through the same target,
        payload, allowlist and visibility preflight as an issue write.  Returns the
        labels that were created; reusing an existing label is not a change.
        """
        prepared = self._prepare(task, target=target, maintainer_key=maintainer_key)
        return self._client.ensure_labels(prepared.target, prepared.labels)

    # -- scan record -----------------------------------------------------
    def record_for(self, task_id: str) -> WriteRecord | None:
        """The record of the most recent write this process performed for ``task_id``.

        In-memory convenience for the driver's ``record`` step.  Durability always
        belongs to the ledger: the intent already stores the issue number, url and
        verified body digest, so losing this process loses no state.
        """
        return self._last_records.get(_validate_task_id(task_id))

    # -- pipeline --------------------------------------------------------
    def _prepare(
        self,
        task: Mapping[str, Any],
        *,
        target: str | None,
        maintainer_key: str | None = None,
    ) -> _Prepared:
        """Run the read-only preflight: target, payload, allowlist, labels, visibility."""
        target = self._require_target(target)
        payload = _validated_payload(task, maintainer_key=maintainer_key)
        if payload["repository"] != target:
            raise PolicyError(
                "refusing to write a task that targets a different repository",
                detail=(
                    f"payload repository {payload['repository']!r} != explicit target {target!r}; "
                    "the payload and the write target must agree"
                ),
            )
        payload = _neutralise_display_tokens(payload)
        title = _require_title(payload["title"])
        labels = _labels_for(payload)
        upstream_repo = _upstream_repository(payload, fallback=target)
        event_id = ""
        if payload.get("source") == SOURCE_UPSTREAM:
            # Everything below is pure policy: no client call happens before the
            # allowlist and the display link have been verified.
            self._require_allowlisted_upstream(upstream_repo)
            _require_derived_compare_url(payload)
            upstream = payload.get("upstream")
            assert isinstance(upstream, Mapping)  # schema guarantees it
            event_id = validate_event_id(upstream["event_id"])
        body = render_issue_body(payload, maintainer_key=maintainer_key)
        _assert_single_envelope(body, payload, maintainer_key=maintainer_key)
        upstream_info = self._client.get_repo(upstream_repo)
        target_info = self._client.get_repo(target)
        _require_canonical(upstream_info, upstream_repo, role="upstream")
        _require_canonical(target_info, target, role="target")
        assert_safe_target(upstream_info, target_info)
        return _Prepared(
            payload=payload,
            target=target,
            task_id=str(payload["task_id"]),
            event_id=event_id,
            title=title,
            body=body,
            labels=labels,
            upstream_repo=upstream_repo,
            upstream_visibility=upstream_info.visibility or "unknown",
            target_visibility=target_info.visibility or "unknown",
            maintainer_key=maintainer_key,
        )

    def _require_target(self, target: str | None) -> str:
        """Enforce the explicit-target rule (no ambient default, ever)."""
        if target is None:
            raise ConfigError(
                "an explicit target repository is required for every issue write",
                detail=(
                    "IssueWriter never falls back to a configured or ambient repository; "
                    f"pass target={self._config.repository!r}"
                ),
            )
        if not isinstance(target, str) or not target:
            raise ConfigError(
                "target repository must be a non-empty 'Owner/Name' string",
                detail=repr(target),
            )
        if target != self._config.repository:
            raise PolicyError(
                "refusing to write to a repository that is not the configured target",
                detail=f"requested target {target!r}, configured target {self._config.repository!r}",
            )
        return target

    def _require_allowlisted_upstream(self, upstream_repo: str) -> None:
        """Refuse an upstream that is not in ``config.upstreams`` (before any call).

        The comparison is case-insensitive because GitHub repository names are, but the
        payload itself must still use the API's canonical ``full_name`` (checked later
        by :func:`_require_canonical`).  The message lists the allowlist; it does not
        repeat the untrusted request value.
        """
        configured = tuple(upstream.repository for upstream in self._config.upstreams)
        if upstream_repo.casefold() not in {name.casefold() for name in configured}:
            raise PolicyError(
                "refusing to write about an upstream repository outside the configured allowlist",
                detail=(
                    "the payload names a repository that configuration does not monitor; "
                    f"configured upstreams: {', '.join(sorted(configured))}"
                ),
            )

    def _write(
        self,
        prepared: _Prepared,
        *,
        event_id: str,
        upstream_sha: str,
    ) -> tuple[WriteRecord, str]:
        """Dedup, ensure labels, create if absent, and return the record plus body."""
        # Belt and braces, immediately before the first possible write: re-prove the
        # contract, the identity and the envelope.  ``_prepare`` already did this, and
        # the payload is a private deep copy, so a failure here can only mean a bug -
        # which is exactly why it must stop the write instead of trusting the caller.
        _assert_ready_to_write(prepared)
        found = self._find_marker(prepared.task_id, maintainer_key=prepared.maintainer_key)
        if found is not None:
            snapshot, payload = found
            if payload != prepared.payload:
                raise BlockedError(
                    "the existing issue carries this task id with different content",
                    task_id=prepared.task_id,
                    reason="identical task id with different payload content",
                    detail=(
                        f"{prepared.target}#{snapshot.number}: refusing to adopt or overwrite; "
                        "PROTOCOL.md §幂等键 makes this a human decision"
                    ),
                )
            body = snapshot.body
            record = self._record(
                prepared,
                issue_number=snapshot.number,
                issue_url=snapshot.url,
                body=body,
                created=False,
                event_id=event_id,
                upstream_sha=upstream_sha,
            )
            self._last_records[prepared.task_id] = record
            return record, body

        self._client.ensure_labels(prepared.target, prepared.labels)
        info = self._client.create_issue(
            prepared.target,
            title=prepared.title,
            body=prepared.body,
            labels=prepared.labels,
        )
        if isinstance(info.number, bool) or not isinstance(info.number, int) or info.number < 1:
            raise NetworkError(
                "GitHub returned a created issue without a usable number",
                detail=f"create_issue {prepared.target}: number={info.number!r}",
            )
        if info.body is not None and prepared.task_id not in info.body:
            raise NetworkError(
                "GitHub returned a created issue whose body lost the task id",
                detail=f"create_issue {prepared.target}: issue #{info.number}",
            )
        record = self._record(
            prepared,
            issue_number=info.number,
            issue_url=info.html_url,
            body=prepared.body,
            created=True,
            event_id=event_id,
            upstream_sha=upstream_sha,
        )
        self._last_records[prepared.task_id] = record
        return record, prepared.body

    def _record(
        self,
        prepared: _Prepared,
        *,
        issue_number: int,
        issue_url: str | None,
        body: str,
        created: bool,
        event_id: str,
        upstream_sha: str,
    ) -> WriteRecord:
        return WriteRecord(
            task_id=prepared.task_id,
            event_id=event_id,
            target_repo=prepared.target,
            upstream_repo=prepared.upstream_repo,
            upstream_sha=upstream_sha,
            issue_number=issue_number,
            issue_url=issue_url,
            body_digest=digest_text(body),
            created=created,
            labels=prepared.labels,
            written_at=utc_now(self._clock),
            upstream_visibility=prepared.upstream_visibility,
            target_visibility=prepared.target_visibility,
        )

    # -- dedup -----------------------------------------------------------
    def _find_marker(
        self,
        task_id: str,
        *,
        maintainer_key: str | None = None,
    ) -> tuple[IssueSnapshot, dict[str, Any]] | None:
        """Search for the exact task id, with bounded eventual-consistency re-reads."""
        for attempt in range(1, self._search_attempts + 1):
            found = self._scan_issues(task_id, maintainer_key=maintainer_key)
            if found is not None:
                return found
            if attempt < self._search_attempts:
                self._sleep(self._retry_delay)
        return None

    def _scan_issues(
        self,
        task_id: str,
        *,
        maintainer_key: str | None = None,
    ) -> tuple[IssueSnapshot, dict[str, Any]] | None:
        """One fully paginated pass over every issue state; conflicts fail closed."""
        found: tuple[IssueSnapshot, dict[str, Any]] | None = None
        for issue in self._client.iter_issues(self.target, state="all"):
            if issue.is_pull_request:
                # The REST issues list includes pull requests; a PR is never the
                # tracker issue for a task and must never be adopted as one.
                continue
            verdict, payload = _classify_body(
                issue.body or "",
                task_id=task_id,
                target=self.target,
                maintainer_key=maintainer_key,
            )
            if verdict == "conflict":
                raise BlockedError(
                    "an issue claims this task id but its envelope cannot be the task; refusing to guess",
                    task_id=task_id,
                    reason=f"ambiguous marker in {self.target}#{issue.number}",
                    detail=(
                        f"{self.target}#{issue.number}: the issue-task envelope claims {task_id} "
                        "but is malformed or belongs to another target; a duplicate must not be created"
                    ),
                )
            if verdict == "match":
                assert payload is not None
                if found is not None and found[0].number != issue.number:
                    raise BlockedError(
                        "two different issues carry the same task id",
                        task_id=task_id,
                        reason=f"issues #{found[0].number} and #{issue.number}",
                        detail=(
                            f"{self.target}: {task_id} appears in two valid envelopes; "
                            "choosing one would silently hide a duplicate"
                        ),
                    )
                found = (
                    IssueSnapshot(
                        number=issue.number,
                        body=issue.body or "",
                        state=issue.state,
                        url=issue.html_url,
                    ),
                    payload,
                )
        return found


# --------------------------------------------------------------------------
# payload / body helpers
# --------------------------------------------------------------------------
def _validated_payload(task: Mapping[str, Any], *, maintainer_key: str | None) -> dict[str, Any]:
    """Re-validate a task against the frozen contract immediately before writing.

    The payload is materialised through a strict JSON round-trip first: the writer then
    owns a deep copy of the caller's mapping (a later mutation cannot change what was
    validated) and non-JSON values or NaN/Infinity are rejected before the schema check.
    """
    if not isinstance(task, Mapping):
        raise ContractError("task payload must be a JSON object", detail=type(task).__name__)
    try:
        payload = loads_strict(dumps_canonical(dict(task)))
    except ContractError:
        raise
    except (TypeError, ValueError) as exc:
        raise ContractError(
            "task payload must contain only JSON values",
            detail=type(exc).__name__,
        ) from exc
    if not isinstance(payload, dict):
        raise ContractError("task payload must be a JSON object")
    validate(payload, "task")
    verify_task_identity(payload, maintainer_key=maintainer_key)
    return payload


def _require_title(title: Any) -> str:
    """Check what GitHub itself requires; taskgen owns the content policy."""
    if not isinstance(title, str) or not title.strip():
        raise ContractError("task title must be a non-empty string")
    if len(title) > MAX_ISSUE_TITLE:
        raise ContractError(
            f"task title is {len(title)} characters; GitHub allows at most {MAX_ISSUE_TITLE}",
        )
    return title


def _labels_for(payload: Mapping[str, Any]) -> tuple[str, ...]:
    task_type = payload.get("type")
    if not isinstance(task_type, str):
        raise ContractError("task payload has no 'type'", detail=repr(task_type))
    label = LABELS_BY_TYPE.get(task_type)
    if label is None:
        raise ContractError(
            "no label is defined for this task type",
            detail=f"{task_type!r} is not one of {', '.join(sorted(LABELS_BY_TYPE))}",
        )
    return (label,)


def _upstream_repository(payload: Mapping[str, Any], *, fallback: str) -> str:
    """The repository whose visibility gates this write.

    An ``upstream-sync`` task names it explicitly.  A ``maintainer`` task has no
    upstream at all (it originates in the target repository), so the target is used -
    which makes the visibility check trivially satisfiable and can never widen access.
    """
    if payload.get("source") == SOURCE_UPSTREAM:
        upstream = payload.get("upstream")
        if not isinstance(upstream, Mapping):
            raise ContractError("upstream-sync task has no upstream block")
        repository = upstream.get("repository")
        if not isinstance(repository, str) or not repository:
            raise ContractError("upstream-sync task has no upstream.repository")
        return repository
    return fallback


def _require_event_repo_matches_payload_upstream(event: PlannedEvent) -> None:
    """The ledger's upstream key and the task's upstream must name one repository.

    ``PlannedEvent.repo`` keys the ledger's cursors and intents, while
    ``payload.upstream.repository`` is the contract-bound, allowlisted upstream the
    task describes.  A caller that pairs the wrong key with the task would park
    progress under a different upstream, so the mismatch is refused with
    ``PolicyError`` before any client call.  The comparison is exact (both values are
    the API-canonical ``full_name``); a casing variant is a mismatch.  A
    ``maintainer`` payload has no upstream block and is skipped.
    """
    payload = event.payload
    if not isinstance(payload, Mapping) or payload.get("source") != SOURCE_UPSTREAM:
        return
    upstream = payload.get("upstream")
    if not isinstance(upstream, Mapping):
        # Contract validation reports this precisely (before any client call too).
        return
    repository = upstream.get("repository")
    if not isinstance(repository, str) or not repository:
        return
    if event.repo != repository:
        raise PolicyError(
            "refusing to write: the ledger's upstream key does not match the task's upstream",
            detail=(
                f"planned event repo {event.repo!r} != payload upstream.repository {repository!r}; "
                "the cursor and the task must name the same repository"
            ),
        )


def _require_derived_compare_url(payload: Mapping[str, Any]) -> None:
    """Refuse a caller-supplied display link; the link is derived from the payload.

    ``taskgen.event_url`` is the single authority for the fixed-host display link.  If
    the payload's ``compare_url`` differs in any byte - host, owner, repository, path
    or the SHA pair - the payload is refused before anything is fetched or rendered,
    so a private repository path can never ride along in a public issue body.
    """
    upstream = payload.get("upstream")
    if not isinstance(upstream, Mapping):  # pragma: no cover - schema guarantees it
        raise ContractError("upstream-sync task has no upstream block")
    kind, key = split_event_id(str(upstream["event_id"]))
    expected = event_url(
        str(upstream["repository"]),
        event_kind=kind,
        event_key=key,
        from_sha=upstream.get("from_sha"),
        to_sha=str(upstream["to_sha"]),
    )
    if upstream.get("compare_url") != expected:
        raise ContractError(
            "upstream.compare_url must be the derived GitHub link for the configured upstream",
            detail="the display link is derived from the allowlisted repository and the SHAs, never supplied",
        )


def _neutralise_display_tokens(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Neutralise *foreign* task-id tokens in the free-form display text.

    The renderer copies ``title``/``requirements``/``acceptance`` verbatim into the
    body outside the machine envelope.  The payload's **own** id is its identity and is
    exempt everywhere (repeating it in a title is legitimate).  A token belonging to
    another task is neutralised - a space is inserted after the ``task-`` prefix, so it
    can never parse as an identity again - instead of being refused: the payload is
    immutable, so a refusal would turn untrusted upstream text into a permanent
    ``create-failed`` BLOCK that re-blocks forever.  Neutralising keeps the stream
    moving while the text stays readable; cross-referencing issues by URL is unaffected.
    """
    own = payload.get("task_id")
    colours = dict(payload)
    title = colours.get("title")
    if isinstance(title, str):
        colours["title"] = _neutralise_tokens(title, own)
    for key in ("requirements", "acceptance"):
        values = colours.get(key)
        if isinstance(values, list):
            colours[key] = [
                _neutralise_tokens(item, own) if isinstance(item, str) else item for item in values
            ]
    return colours


def _neutralise_tokens(text: str, own_task_id: Any) -> str:
    """Break foreign ``task-<64hex>`` tokens in one display string (own id untouched).

    The replacement keeps the string length identical (the last hex character is
    dropped and a space added after the ``task-`` prefix), so neutralising can never
    push a title/item over the contract's length limit.
    """
    own = own_task_id if isinstance(own_task_id, str) else ""

    def replacement(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == own:
            return token
        return "task- " + token[len("task-") : -1]

    return _TASK_ID_TOKEN_RE.sub(replacement, text)


def _require_canonical(info: RepoInfo, requested: str, *, role: str) -> None:
    if info.full_name != requested:
        raise PolicyError(
            f"refusing to write: the {role} repository name is not the API's canonical full_name",
            detail=(
                f"requested {requested!r}, GitHub reports {info.full_name!r}; "
                "fix the configuration to the canonical spelling"
            ),
        )


def _derived_sha(payload: Mapping[str, Any]) -> str:
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        to_sha = upstream.get("to_sha")
        if isinstance(to_sha, str):
            return to_sha
    return ""


def _require_sha_or_empty(value: str | None) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or _FULL_SHA_RE.fullmatch(value) is None:
        raise ContractError(
            "upstream_sha must be an empty string or a full lowercase 40-hex commit sha",
            detail=repr(value),
        )
    return value


def _validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or _TASK_ID_RE.fullmatch(task_id) is None:
        raise ContractError(
            "task_id must look like 'task-<64 lowercase hex characters>'",
            detail=repr(task_id),
        )
    return task_id


def _envelope_region(body: str) -> str | None:
    """The text that may declare an identity, or ``None`` when no envelope is attempted.

    Used only when a body failed strict parsing.  A body without any marker carries no
    identity at all (prose is inert).  As soon as one marker appears the body *attempts*
    an envelope, so the region spans the **first opening marker to the last closing
    marker**; a missing half or an inverted order cannot be trusted and makes the whole
    body the region.  A duplicated/malformed envelope that names the requested task id
    anywhere in that region is therefore ambiguous (``conflict``), never "absent":
    returning ``None`` for marker-count mismatches would silently create a second issue
    (U06R2-F1).
    """
    if not isinstance(body, str):
        return None
    text = body.replace("\r\n", "\n")
    starts = [match.start() for match in re.finditer(re.escape(ENVELOPE_MARKER), text)]
    ends = [match.start() for match in re.finditer(re.escape(ENVELOPE_END_MARKER), text)]
    if not starts and not ends:
        return None  # no envelope attempted: prose cannot be an identity
    if not starts or not ends:
        return text  # half an envelope: the whole body is ambiguous
    start = starts[0] + len(ENVELOPE_MARKER)
    end = ends[-1]
    if end < start:
        return text  # inverted markers: the whole body is ambiguous
    return text[start:end]


def _classify_body(
    body: str,
    *,
    task_id: str,
    target: str,
    maintainer_key: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Classify one issue body against ``task_id``: none / match / conflict.

    Identity comes **only** from the machine envelope and is read by the authoritative
    parser (``taskgen.parse_issue_body``).  A body whose envelope declares a different
    task is simply not a match, no matter what its prose says; a prose citation of
    ``task_id`` outside the envelope can never block a stream.  ``BLOCKED`` is reserved
    for an envelope that claims this id but is inconsistent (another target), and for
    a malformed envelope whose marker-delimited region contains this id.
    """
    try:
        payload = parse_issue_body(body, maintainer_key=maintainer_key)
    except ContractError:
        region = _envelope_region(body)
        if region is not None and task_id in set(_TASK_ID_TOKEN_RE.findall(region)):
            return "conflict", None
        return "none", None
    if payload.get("task_id") != task_id:
        return "none", None
    if payload.get("repository") != target:
        return "conflict", None
    return "match", payload


def _assert_single_envelope(
    body: str,
    payload: Mapping[str, Any],
    *,
    maintainer_key: str | None = None,
) -> None:
    """Prove the rendered body parses back to exactly this payload (taskgen's parser)."""
    parsed = parse_issue_body(
        body,
        expected_repository=str(payload["repository"]),
        expected_task_id=str(payload["task_id"]),
        maintainer_key=maintainer_key,
    )
    if parsed != dict(payload):
        raise ContractError(
            "the rendered issue body does not round-trip to the task payload",
            detail="the envelope must carry the exact validated task",
        )


def _assert_ready_to_write(prepared: _Prepared) -> None:
    """Re-prove contract, identity, event id and envelope immediately before a write."""
    validate(prepared.payload, "task")
    verify_task_identity(prepared.payload, maintainer_key=prepared.maintainer_key)
    if prepared.payload.get("task_id") != prepared.task_id:
        raise ContractError(
            "the prepared task id changed after validation",
            detail="the task payload and the prepared identity must agree",
        )
    if prepared.event_id:
        validate_event_id(prepared.event_id)
    _assert_single_envelope(prepared.body, prepared.payload, maintainer_key=prepared.maintainer_key)


__all__ = [
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_SEARCH_ATTEMPTS",
    "ENVELOPE_END_MARKER",
    "ENVELOPE_MARKER",
    "LABELS_BY_TYPE",
    "SOURCE_MAINTAINER",
    "SOURCE_UPSTREAM",
    "IssueWriter",
    "WriteRecord",
]

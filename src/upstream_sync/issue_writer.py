"""Issue creation, label projection and the write-side scan record (task U06).

``issue_writer`` is the **only** module in UpstreamSync that creates issues
(``docs/architecture.md`` §``issue_writer.py``, layering rule 2).  A write is not a
single API call: it is a small policy pipeline, and every stage fails closed before
the next one is allowed to run.

The pipeline (``write`` and its driver-facing twin ``create_task_issue``)
-----------------------------------------------------------------------
1. **Explicit target.**  Every write takes ``target`` and refuses unless it equals
   ``config.repository`` (``PolicyError``, exit 7).  There is no ambient default and
   no "current repository": a missing target is a ``TypeError`` (it is a required
   keyword argument) and an explicit ``None`` is a ``ConfigError`` (exit 2).
2. **Payload re-validation.**  The payload is re-checked against the frozen contract
   with :func:`upstream_sync.contracts.validate` *and*
   :func:`upstream_sync.contracts.verify_task_identity` immediately before writing.
   Callers are untrusted; "the scan validated it" is not evidence.  ``maintainer``
   payloads need their trusted ``maintainer_key`` because the contract cannot carry
   the maintainer identity (see ``contracts.verify_task_identity``).
3. **Visibility gate.**  The upstream and target repositories are resolved with the
   GitHub API and handed to :func:`upstream_sync.github.api.assert_safe_target`, so a
   private/internal upstream can never be published into a public issue.  Unknown
   visibility fails closed.  The API's canonical ``full_name`` for both repositories
   must equal the configured spelling, so a case-confusion or a typo can never select
   a different target than the allowlist entry.
4. **Dedup before create.**  The target repository's issues are searched with
   ``state="all"`` (closed issues count), fully paginated and with pull requests
   excluded, for the *exact* ``task_id`` inside a valid ``<!-- issue-task:v1 -->``
   envelope.  A marker is adopted instead of duplicated; the search is re-read a
   bounded number of times to ride out GitHub's eventual consistency before it may
   conclude "absent".
5. **Labels, then create.**  Labels are derived from ``task.type`` through the
   documented :data:`LABELS_BY_TYPE` mapping, created idempotently with
   ``GitHubClient.ensure_labels`` (a concurrent ``already_exists`` is a reuse, never a
   failure), and only then attached to the new issue.  A label failure therefore
   cannot leave a half-provisioned issue behind.
6. **No authorization is implied.**  The issue is opened, never closed, never
   assigned and never labelled ``approved``/``ready``.  The body is machine metadata
   plus a display-only summary; nothing in it grants a permission, names a secret or
   selects a target.  The default state is unclaimed (``PROTOCOL.md`` §状态机).

Dedup/adopt algorithm (the part that must never duplicate an issue)
-------------------------------------------------------------------
``find_task_issue`` and every create path call :meth:`IssueWriter._find_marker`::

    for attempt in 1..search_attempts:
        scan every issue of the target (state=all, paginated, PRs skipped)
            body has no exact task-id token ................. ignore
            token only as a citation (no envelope markers) .. ignore (not an identity)
            token + a valid envelope whose JSON carries
              task_id == requested and repository == target
              and the payload validates/is verifiable ..... adopt
            token + a broken/mismatched envelope ........... BLOCKED (conflict)
            two different issues both match ................. BLOCKED (ambiguous)
        if found: adopt it
        sleep(retry_delay)
    conclude "absent" and (only from a create path) create

An issue is identified by the marker's JSON, never by a substring: a human quoting a
task id in ordinary prose is not an identity.  A body that carries the exact id but
does not parse back into a matching envelope is *ambiguous*, and ambiguity is a
durable ``BLOCKED`` - never a second issue.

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
The projection carries no token, no body text and no file contents.

The taskgen dependency
----------------------
``docs/architecture.md`` §``taskgen.py`` owns ``render_issue_body``.  U04 lands on a
parallel branch and is not in U06's base commit, so this module imports the function
when it exists and otherwise falls back to :func:`_render_body_fallback`, a thin
adapter that produces the identical envelope
(``marker + fenced canonical json + end marker + display summary``) and whose parser
:func:`extract_envelope` is the strict inverse used for dedup.  When U04 merges, the
adapter is *not* dead code for parsing (the writer keeps using :func:`extract_envelope`
so the dedup rule does not change underneath it), but rendering switches to taskgen's
stricter implementation automatically.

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
from .contracts import (
    MAX_ISSUE_BODY_BYTES,
    dumps_canonical,
    loads_strict,
    validate,
    verify_task_identity,
)
from .errors import ConfigError, ContractError, NetworkError, PolicyError
from .github.api import MAX_ISSUE_TITLE, GitHubClient, RepoInfo, assert_safe_target
from .ledger.base import CreatedIssue, IssueSnapshot, PlannedEvent
from .ledger.records import BlockedError, digest_text, utc_now, validate_event_id

try:  # U04 (taskgen) lands on a parallel branch; see "The taskgen dependency" above.
    from .taskgen import parse_issue_body as _taskgen_parse_issue_body
    from .taskgen import render_issue_body as _taskgen_render_issue_body
except ImportError:  # pragma: no cover - the U06 base commit has no taskgen module
    _taskgen_parse_issue_body = None
    _taskgen_render_issue_body = None


# --------------------------------------------------------------------------
# frozen contract values and module limits
# --------------------------------------------------------------------------
#: The one envelope marker pair (``PROTOCOL.md`` §信封与身份).
ENVELOPE_MARKER = "<!-- issue-task:v1 -->"
ENVELOPE_END_MARKER = "<!-- /issue-task -->"
FENCE_OPEN = "```json"
FENCE_CLOSE = "```"

SOURCE_UPSTREAM = "upstream-sync"
SOURCE_MAINTAINER = "maintainer"

#: Task ``type`` -> display label.  The contract's ``type`` enum *is* the closed
#: vocabulary, so the mapping is deliberately the identity: a label can only ever
#: name a type the contract already permits, and an unknown type is a
#: :class:`~upstream_sync.errors.ContractError`, never a guessed label.  Labels are a
#: display projection only - they never authorize execution (``PROTOCOL.md``
#: §Claim 与证据).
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
#: A task payload never nests deeper than this; a deeper JSON block is hostile.
MAX_JSON_NESTING = 64

#: Canonical top-level and ``upstream`` key order; a fixed order is what makes the
#: envelope bytes deterministic for identical payload content.
_TASK_KEYS = (
    "schema_version",
    "task_id",
    "source",
    "type",
    "repository",
    "priority_hint",
    "title",
    "requirements",
    "acceptance",
    "upstream",
)
_UPSTREAM_KEYS = (
    "repository",
    "ref",
    "from_sha",
    "to_sha",
    "event_id",
    "commits",
    "compare_url",
)

_TASK_ID_RE = re.compile(r"^task-[0-9a-f]{64}$")
#: An exact task-id token in prose: not a prefix/suffix of a longer identifier.
_TASK_ID_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z_-])task-[0-9a-f]{64}(?![0-9A-Za-z_-])")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
#: The only content allowed between the markers: whitespace, one fenced ``json``
#: block, whitespace (mirrors ``taskgen._ENVELOPE_BODY_RE`` exactly).
_ENVELOPE_BODY_RE = re.compile(
    r"\A\s*" + re.escape(FENCE_OPEN) + r"[ \t]*\n(?P<json>.*?)\n" + re.escape(FENCE_CLOSE) + r"\s*\Z",
    re.DOTALL,
)
#: Control characters that may never appear in display text (``\n``/``\t`` included:
#: a task field is a single display line, never a second envelope).
_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(0x20)) | {"\x7f"}

#: Credential shapes that must never reach a public issue body.  The patterns are
#: described, not echoed, by the tests and by error text: logs are a leak surface.
_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("GitHub fine-grained token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("PEM private-key header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Slack token", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("URL userinfo", re.compile(r"://[^/\s:@]+:[^/\s@]+@")),
    (
        "assigned secret",
        re.compile(
            r"(?i)(?:token|secret|passw(?:or)?d|api[_-]?key|authorization)"
            r"\s*[:=]\s*[A-Za-z0-9_\-+/=]{16,}"
        ),
    ),
)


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
    """Everything a write needs, after target/payload/visibility validation."""

    payload: dict[str, Any]
    target: str
    task_id: str
    title: str
    body: str
    labels: tuple[str, ...]
    upstream_repo: str
    upstream_visibility: str
    target_visibility: str
    maintainer_key: str | None = None


# --------------------------------------------------------------------------
# envelope rendering (taskgen adapter) and parsing (strict inverse)
# --------------------------------------------------------------------------
def render_issue_body(task: Mapping[str, Any], *, maintainer_key: str | None = None) -> str:
    """Render the issue envelope plus a display-only human summary.

    Delegates to :func:`upstream_sync.taskgen.render_issue_body` when U04 is present
    (the architecture assigns the renderer to ``taskgen``) and otherwise uses
    :func:`_render_body_fallback`, which produces the same bytes for the same
    payload.  Either way the result contains exactly one ``<!-- issue-task:v1 -->``
    envelope whose JSON is the validated task, followed by inert display text.
    """
    if _taskgen_render_issue_body is not None:
        return _taskgen_render_issue_body(task, maintainer_key=maintainer_key)
    return _render_body_fallback(task, maintainer_key=maintainer_key)


def parse_issue_body(
    text: str | bytes | bytearray,
    *,
    expected_repository: str | None = None,
    maintainer_key: str | None = None,
    expected_task_id: str | None = None,
) -> dict[str, Any]:
    """Parse one issue body and return the validated task, or raise.

    The body is untrusted data.  Only a single fenced ``json`` block inside a single
    envelope is read; everything else is inert.  When U04 is present this is
    ``taskgen.parse_issue_body`` (the authoritative strict parser); otherwise it is a
    thin fallback with the same envelope rules, schema and identity checks.
    """
    if _taskgen_parse_issue_body is not None:
        return _taskgen_parse_issue_body(
            text,
            expected_repository=expected_repository,
            maintainer_key=maintainer_key,
            expected_task_id=expected_task_id,
        )
    payload = extract_envelope(text)
    validate(payload, "task")
    if expected_task_id is not None and payload.get("task_id") != expected_task_id:
        raise ContractError(
            "task_id does not match the expected value",
            detail=f"expected {expected_task_id}, found {payload.get('task_id')}",
        )
    if payload.get("source") == SOURCE_MAINTAINER:
        if expected_task_id is None:
            verify_task_identity(payload, maintainer_key=maintainer_key)
    else:
        verify_task_identity(payload)
    if expected_repository is not None and payload.get("repository") != expected_repository:
        raise ContractError(
            "the task targets a different repository",
            detail=f"expected {expected_repository!r}, found {payload.get('repository')!r}",
        )
    return payload


def extract_envelope(text: str | bytes | bytearray) -> dict[str, Any]:
    """Return the JSON object carried by the single issue-task envelope.

    Raises :class:`~upstream_sync.errors.ContractError` for an absent/duplicated
    marker, anything other than one fenced ``json`` block between the markers,
    oversized bodies, invalid UTF-8, duplicate JSON keys, NaN/Infinity, over-deep
    nesting and non-object payloads.  Nothing outside the envelope is read.
    """
    raw = _body_bytes(text)
    if len(raw) > MAX_ISSUE_BODY_BYTES:
        raise ContractError(
            "issue body exceeds the 64 KiB parser limit",
            detail=f"{len(raw)} bytes > {MAX_ISSUE_BODY_BYTES} bytes",
        )
    try:
        body = raw.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ContractError("issue body is not valid UTF-8", detail=str(exc)) from exc

    starts = body.count(ENVELOPE_MARKER)
    ends = body.count(ENVELOPE_END_MARKER)
    if starts != 1 or ends != 1:
        raise ContractError(
            "issue body must contain exactly one issue-task envelope",
            detail=f"found {starts} start marker(s) and {ends} end marker(s)",
        )
    start = body.index(ENVELOPE_MARKER) + len(ENVELOPE_MARKER)
    end = body.index(ENVELOPE_END_MARKER)
    if end < start:
        raise ContractError("issue-task envelope end marker precedes its start marker")
    match = _ENVELOPE_BODY_RE.match(body[start:end])
    if match is None:
        raise ContractError(
            "malformed issue-task envelope",
            detail="expected exactly one fenced json block between the markers",
        )
    json_text = match.group("json")
    if not json_text.strip():
        raise ContractError("issue-task envelope carries an empty JSON block")
    _check_json_nesting(json_text)
    try:
        payload = loads_strict(json_text, max_bytes=MAX_ISSUE_BODY_BYTES)
    except (RecursionError, MemoryError) as exc:  # pragma: no cover - depth scan guard
        raise ContractError(
            "issue-task envelope JSON could not be decoded safely",
            detail=f"the JSON decoder raised {type(exc).__name__}",
        ) from exc
    if not isinstance(payload, dict):
        raise ContractError("issue-task envelope must contain a JSON object")
    return payload


def _render_body_fallback(task: Mapping[str, Any], *, maintainer_key: str | None = None) -> str:
    """Render the envelope without ``taskgen`` (identical bytes for identical tasks).

    This is the adapter used until U04 merges.  It is deliberately small: it
    re-validates the payload through the contract authority, refuses content that
    would corrupt the envelope or publish a credential, writes the canonical JSON in
    a fixed key order, appends a display-only summary and proves the result parses
    back to the same payload before returning it.
    """
    payload = dict(task)
    validate(payload, "task")
    verify_task_identity(payload, maintainer_key=maintainer_key)
    _check_payload_text(payload)
    ordered = _ordered_payload(payload)
    canonical = dumps_canonical(ordered)
    if "\n" in canonical or "\r" in canonical:  # pragma: no cover - ensure_ascii escapes them
        raise ContractError(
            "canonical task JSON must stay on one line",
            detail="a task field contained a raw line break",
        )
    body = (
        f"{ENVELOPE_MARKER}\n{FENCE_OPEN}\n{canonical}\n{FENCE_CLOSE}\n"
        f"{ENVELOPE_END_MARKER}\n\n{_render_summary(ordered)}"
    )
    try:
        size = len(body.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ContractError(
            "rendered issue body cannot be encoded as UTF-8",
            detail="a task field contains an unpaired surrogate code point",
        ) from exc
    if size > MAX_ISSUE_BODY_BYTES:
        raise ContractError(
            "rendered issue body exceeds the 64 KiB parser limit",
            detail=f"{size} bytes, over the {MAX_ISSUE_BODY_BYTES}-byte limit",
        )
    return body


def _ordered_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild a validated payload in the canonical key order (stable bytes)."""
    ordered: dict[str, Any] = {key: payload[key] for key in _TASK_KEYS if key in payload}
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        ordered["upstream"] = {key: upstream[key] for key in _UPSTREAM_KEYS if key in upstream}
    return ordered


def _render_summary(payload: Mapping[str, Any]) -> str:
    """The display-only, redacted human summary (never machine input)."""
    lines = [
        "## Summary (display only)",
        "",
        f"- **Task ID**: `{payload['task_id']}`",
        f"- **Title**: {payload['title']}",
        f"- **Source**: {payload['source']}",
        f"- **Type**: {payload['type']}",
        f"- **Priority hint**: {payload['priority_hint']}",
        f"- **Target repository**: {payload['repository']}",
    ]
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        lines += [
            f"- **Upstream repository**: {upstream['repository']}",
            f"- **Ref**: {upstream['ref']}",
            f"- **Event**: `{upstream['event_id']}`",
        ]
        if upstream["commits"]:
            lines += [
                f"- **Range**: {_render_range(upstream)}",
                f"- **Commits in range**: {len(upstream['commits'])}",
            ]
        else:
            lines.append(
                f"- **Identity anchor**: `{upstream['to_sha']}` (derived from the event id; not a commit)"
            )
        lines.append(f"- **Event link**: {upstream['compare_url']} (display only)")
    lines += ["", "### Requirements", ""]
    requirements = [f"{index}. {text}" for index, text in enumerate(payload["requirements"], start=1)]
    lines += requirements or ["- (none)"]
    lines += ["", "### Acceptance", ""]
    acceptance = [f"{index}. {text}" for index, text in enumerate(payload["acceptance"], start=1)]
    lines += acceptance or ["- (none)"]
    lines += [
        "",
        "This summary is display only. The fenced JSON envelope above is the only machine-readable",
        "content; nothing here grants authorization, selects a target, names a secret, or accepts a",
        "merge.",
    ]
    return "\n".join(lines) + "\n"


def _render_range(upstream: Mapping[str, Any]) -> str:
    from_sha = upstream.get("from_sha")
    to_sha = str(upstream["to_sha"])
    if isinstance(from_sha, str) and from_sha:
        return f"{from_sha[:12]}..{to_sha[:12]}"
    return to_sha[:12]


# --------------------------------------------------------------------------
# the writer
# --------------------------------------------------------------------------
class IssueWriter:
    """The only code path allowed to create issues.

    ``config`` supplies the single allowed write target (``config.repository``); the
    client supplies GitHub access.  The class also implements the three-method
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
        target/visibility refusal, ``ContractError`` for a payload violation,
        ``BlockedError`` when the remote state is ambiguous, and the client's
        ``NetworkError``/``AuthError`` when the create call itself fails (the ledger
        is not touched by this module, so a failure cannot advance a cursor).
        """
        prepared = self._prepare(task, target=target, maintainer_key=maintainer_key)
        resolved_event_id = validate_event_id(event_id) if event_id else _derived_event_id(prepared.payload)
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
        :class:`~upstream_sync.ledger.records.BlockedError` instead of guessing.
        """
        task_id = _validate_task_id(task_id)
        found = self._find_marker(task_id)
        return None if found is None else found[0]

    def create_task_issue(self, event: PlannedEvent) -> CreatedIssue:
        """Create the issue for one planned event (the only side effect in a scan).

        The create path re-runs the entire pipeline (target, contract, visibility,
        dedup, labels) rather than trusting that the driver validated anything.  The
        returned ``body`` is the body that was submitted (or the adopted issue's
        body), so the driver can cross-check the exact task id immediately.
        """
        if not isinstance(event, PlannedEvent):  # pragma: no cover - defensive typing
            raise ContractError("create_task_issue expects a PlannedEvent", detail=type(event).__name__)
        if event.payload is None:
            raise ContractError(
                "the planned event carries no task payload",
                detail=f"{event.task_id}: a create needs the contract task to render",
            )
        prepared = self._prepare(event.payload, target=event.repo)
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
        payload and visibility preflight as an issue write.  Returns the labels that
        were created; reusing an existing label is not a change.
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
        """Run the read-only preflight: target, payload, labels, visibility."""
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
        title = _require_title(payload["title"])
        labels = _labels_for(payload)
        body = render_issue_body(payload, maintainer_key=maintainer_key)
        _assert_single_envelope(body, payload)
        _assert_publishable(body)
        upstream_repo = _upstream_repository(payload, fallback=target)
        upstream_info = self._client.get_repo(upstream_repo)
        target_info = self._client.get_repo(target)
        _require_canonical(upstream_info, upstream_repo, role="upstream")
        _require_canonical(target_info, target, role="target")
        assert_safe_target(upstream_info, target_info)
        return _Prepared(
            payload=payload,
            target=target,
            task_id=str(payload["task_id"]),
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
        found = self._find_marker(prepared.task_id)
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
    def _find_marker(self, task_id: str) -> tuple[IssueSnapshot, dict[str, Any]] | None:
        """Search for the exact task id, with bounded eventual-consistency re-reads."""
        for attempt in range(1, self._search_attempts + 1):
            found = self._scan_issues(task_id)
            if found is not None:
                return found
            if attempt < self._search_attempts:
                self._sleep(self._retry_delay)
        return None

    def _scan_issues(self, task_id: str) -> tuple[IssueSnapshot, dict[str, Any]] | None:
        """One fully paginated pass over every issue state; conflicts fail closed."""
        found: tuple[IssueSnapshot, dict[str, Any]] | None = None
        for issue in self._client.iter_issues(self.target, state="all"):
            if issue.is_pull_request:
                # The REST issues list includes pull requests; a PR is never the
                # tracker issue for a task and must never be adopted as one.
                continue
            verdict, payload = _classify_body(issue.body or "", task_id=task_id, target=self.target)
            if verdict == "conflict":
                raise BlockedError(
                    "an issue body claims this task id but cannot be the task; refusing to guess",
                    task_id=task_id,
                    reason=f"ambiguous marker in {self.target}#{issue.number}",
                    detail=(
                        f"{self.target}#{issue.number} mentions {task_id} without a valid, "
                        "matching issue-task envelope; a duplicate must not be created"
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
        payload = loads_strict(dumps_canonical(dict(task)), max_bytes=MAX_ISSUE_BODY_BYTES)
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
    if not isinstance(title, str) or not title.strip():
        raise ContractError("task title must be a non-empty string")
    if len(title) > MAX_ISSUE_TITLE:
        raise ContractError(
            f"task title is {len(title)} characters; GitHub allows at most {MAX_ISSUE_TITLE}",
        )
    _check_display_text(title, "title")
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


def _require_canonical(info: RepoInfo, requested: str, *, role: str) -> None:
    if info.full_name != requested:
        raise PolicyError(
            f"refusing to write: the {role} repository name is not the API's canonical full_name",
            detail=(
                f"requested {requested!r}, GitHub reports {info.full_name!r}; "
                "fix the configuration to the canonical spelling"
            ),
        )


def _derived_event_id(payload: Mapping[str, Any]) -> str:
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        event_id = upstream.get("event_id")
        if isinstance(event_id, str) and event_id:
            return event_id
    return ""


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


def _body_bytes(text: str | bytes | bytearray) -> bytes:
    if isinstance(text, str):
        try:
            return text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ContractError("issue body is not encodable as UTF-8", detail=str(exc)) from exc
    if isinstance(text, (bytes, bytearray)):
        return bytes(text)
    raise ContractError("issue body must be text or bytes", detail=type(text).__name__)


def _check_json_nesting(text: str) -> None:
    """Reject JSON nested deeper than a task payload can ever be.

    A tiny scanner rather than a second parser: it only tracks brackets outside
    strings, keeping hostile deep nesting inside the ``ContractError`` taxonomy
    instead of letting the decoder raise ``RecursionError``.
    """
    depth = 0
    in_string = False
    escaped = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character in "{[":
            depth += 1
            if depth > MAX_JSON_NESTING:
                raise ContractError(
                    "issue-task JSON block nests too deeply",
                    detail=f"more than {MAX_JSON_NESTING} levels is not a task payload",
                )
        elif character in "}]":
            depth -= 1


def _check_payload_text(payload: Mapping[str, Any]) -> None:
    """Refuse payload text that would corrupt the envelope or publish a credential."""
    _walk_payload_text(payload, path="task")


def _walk_payload_text(value: Any, *, path: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                _check_display_text(key, f"{path} key")
            _walk_payload_text(item, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk_payload_text(item, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        _check_display_text(value, path)


def _check_display_text(text: str, field: str) -> None:
    if any(character in _CONTROL_CHARACTERS for character in text):
        raise ContractError(
            "task text must be a single display line without control characters",
            detail=field,
        )
    if (
        ENVELOPE_MARKER in text
        or ENVELOPE_END_MARKER in text
        or FENCE_OPEN in text
        or FENCE_CLOSE in text
        or "<!--" in text
    ):
        raise ContractError(
            "task text would corrupt the issue-task envelope",
            detail=f"{field}: markup markers and code fences are not allowed in display text",
        )
    for label, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(text):
            # Never echo the offending value: the error text is a leak surface too.
            raise PolicyError(
                "refusing to publish a credential-shaped string in an issue",
                detail=f"{field}: matches the {label} shape; the scan pipeline must be fixed, "
                "not the payload sanitised",
            )


def _assert_publishable(body: str) -> None:
    """Defence in depth: a rendered body may never carry a credential shape."""
    for label, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(body):
            raise PolicyError(
                "refusing to publish an issue body that contains a credential-shaped string",
                detail=f"rendered body matches the {label} shape; nothing was written",
            )


def _assert_single_envelope(body: str, payload: Mapping[str, Any]) -> None:
    """Prove the rendered body carries exactly one envelope with this payload."""
    starts = body.count(ENVELOPE_MARKER)
    ends = body.count(ENVELOPE_END_MARKER)
    if starts != 1 or ends != 1:
        raise ContractError(
            "a rendered issue body must contain exactly one issue-task envelope",
            detail=f"found {starts} start marker(s) and {ends} end marker(s)",
        )
    parsed = extract_envelope(body)
    if parsed != dict(payload):
        raise ContractError(
            "the rendered issue body does not round-trip to the task payload",
            detail="the envelope must carry the exact validated task",
        )


def _assert_ready_to_write(prepared: _Prepared) -> None:
    """Re-prove contract, identity and envelope immediately before any write."""
    validate(prepared.payload, "task")
    verify_task_identity(prepared.payload, maintainer_key=prepared.maintainer_key)
    if prepared.payload.get("task_id") != prepared.task_id:
        raise ContractError(
            "the prepared task id changed after validation",
            detail="the task payload and the prepared identity must agree",
        )
    _assert_single_envelope(prepared.body, prepared.payload)


def _classify_body(body: str, *, task_id: str, target: str) -> tuple[str, dict[str, Any] | None]:
    """Classify one issue body against ``task_id``: none / match / conflict.

    Identity comes from the machine envelope, never from a substring.  A prose
    citation of the task id (no envelope markers) is not an identity and is ignored;
    a body that *has* an envelope but does not carry the exact requested id, the
    target repository and a valid task payload is ambiguous and must block.
    """
    if task_id not in set(_TASK_ID_TOKEN_RE.findall(body)):
        return "none", None
    if ENVELOPE_MARKER not in body and ENVELOPE_END_MARKER not in body:
        return "none", None
    try:
        payload = extract_envelope(body)
    except ContractError:
        return "conflict", None
    if payload.get("task_id") != task_id:
        return "conflict", None
    if payload.get("repository") != target:
        return "conflict", None
    try:
        validate(payload, "task")
        if payload.get("source") == SOURCE_UPSTREAM:
            # An upstream-sync identity is recomputable from the payload alone.  A
            # maintainer identity is not (see contracts.verify_task_identity), so the
            # exact id match plus schema validation is the dedup key there.
            verify_task_identity(payload)
    except ContractError:
        return "conflict", None
    return "match", payload


__all__ = [
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_SEARCH_ATTEMPTS",
    "ENVELOPE_END_MARKER",
    "ENVELOPE_MARKER",
    "FENCE_CLOSE",
    "FENCE_OPEN",
    "LABELS_BY_TYPE",
    "MAX_JSON_NESTING",
    "IssueWriter",
    "WriteRecord",
    "extract_envelope",
    "parse_issue_body",
    "render_issue_body",
]

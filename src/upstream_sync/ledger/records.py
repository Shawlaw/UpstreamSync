"""Ledger vocabulary: value objects, digests, validation and shared policies (U05).

Everything in this module is storage-agnostic.  :class:`~upstream_sync.ledger.local.LocalLedger`
(SQLite) and :class:`~upstream_sync.ledger.remote.RemoteLedger` (CAS JSON document on the
``upstream-state`` ref) speak *exactly* the same vocabulary: the same records, the same
digests and the same policy decisions.  Keeping the policy here instead of duplicating it in
both backends is what makes "local mode" and "cloud mode" interchangeable per
``docs/design.md``.

Decisions recorded here
-----------------------
Opaque payloads, digests as identity
    A task payload is an opaque JSON object; the ledger never interprets it and never
    imports ``taskgen``.  Identity of a payload is :func:`payload_digest`, a SHA-256 over a
    key-sorted canonical JSON encoding — so two dicts with the same content but a different
    insertion order are the same payload, while a changed value is a different one.  A task
    id that reappears with a different digest is *not* an update: it is
    :class:`IntentConflictError` (BLOCKED), because overwriting it would silently replace
    what a human may already be reviewing (``PROTOCOL.md`` §幂等键: the same id with different
    content is BLOCKED).

The store owns ``updated_at`` and ``digest``
    Callers build a *design* cursor (sha/event_id/position) with :meth:`Cursor.design`; the
    backend stamps ``updated_at`` from its injected clock and computes ``digest`` over the
    sealed identity.  On read the digest is recomputed and compared, so a hand-edited or
    half-written row/document is detected (:class:`StoreCorruptionError`) instead of being
    trusted.  This is the cheapest possible answer to "no silent corruption".

Positions are sequence numbers, not upstream indices
    ``position`` is a per ``(repo, ref, stream)`` counter assigned by the scan driver when it
    plans an event, not a release id or commit index.  A cursor may only move to a strictly
    larger position, which makes "older than what we already committed" a total order that
    does not depend on the forgeability of upstream timestamps or on commit-graph shape.

Unconfirmed work blocks the cursor
    :func:`decide_cursor_advance` refuses to advance a cursor while any *outstanding* intent
    in the same stream sits at or before the target position.  An intent is outstanding
    until it is verified **and** its disposition is recorded.  That single rule is what makes
    "no silent skip" a property of the store rather than a promise of the driver.

Evidence is a closed vocabulary of *shaped* values, not free text
    ``record_disposition`` accepts only the keys in :data:`EVIDENCE_KINDS`, and every key has a
    shape (commit sha, canonical event id, issue number, https URL, timestamp, boolean).  There
    is no free-text key at all.  An earlier version allowed ``note``/``summary`` strings, and
    that let arbitrary private text — including prompt text — reach the public ``upstream-state``
    ref, so the claim "a closed vocabulary cannot carry a prompt" was simply false.

    Three layers now, and the promise is stated exactly as narrowly as it is enforced:
    :func:`validate_event_id` only accepts the four *canonical* contract shapes (so a base64
    blob is not an event id), :func:`assert_public_document` refuses string values longer than
    :data:`MAX_PUBLIC_STRING_LENGTH` or containing control characters, and the remote backend
    only allows URLs that point at an allow-listed repository (by default the repository that
    owns the state ref).  What remains possible is a *structured identifier of a private
    resource* chosen from that allow-list; the ledger cannot judge whether the caller's own
    repository name is sensitive, and it does not pretend to.

A claim is fenced, and a lost claim is BLOCKED
    :meth:`~upstream_sync.ledger.base.Ledger.mark_intent_creating` is a *claim*, not a flag: it
    reports whether this call performed ``pending -> creating``, and it is validated against
    the caller's :class:`LeaseFence`.  A caller whose claim did not apply (another writer
    claimed first, or the store already moved on) must not create an issue: it searches for the
    marker and otherwise fails BLOCKED.  Without that, a ``creating -> creating`` no-op looked
    like success and two live writers could each POST the same task id.

Exception types live here
    ``base.py`` imports this module, so the exceptions both the policy functions and the two
    backends raise must live below it.  Every one of them subclasses
    :class:`~upstream_sync.errors.StateError` (exit code 6, "ledger state conflict") except the
    document-policy failures, which are :class:`~upstream_sync.errors.PolicyError` (exit 7).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from ..errors import ContractError, PolicyError, StateError

# --------------------------------------------------------------------------
# vocabulary
# --------------------------------------------------------------------------
#: Dispositions from ``contracts/issue-task/v1/PROTOCOL.md`` §处置与关闭.
DISPOSITIONS: tuple[str, ...] = (
    "ported",
    "equivalent",
    "not-applicable",
    "deferred",
    "blocked",
)
#: A disposition that claims the event is finished.  It may not be silently replaced.
TERMINAL_DISPOSITIONS: frozenset[str] = frozenset({"ported", "equivalent", "not-applicable"})
#: Intent lifecycle.  ``creating`` is written *before* the create call, so a crash during the
#: call is distinguishable from "never attempted" — see the recovery table in ``base.py``.
INTENT_STATES: tuple[str, ...] = ("pending", "creating", "created", "verified", "abandoned")
#: States that still require work (and therefore hold the cursor back).
OUTSTANDING_INTENT_STATES: frozenset[str] = frozenset({"pending", "creating", "created"})
#: States that block a cursor advance: anything not proven and handled, plus BLOCKED (skipping a
#: blocked event silently would be exactly the failure mode this ledger exists to prevent).
BLOCKING_CURSOR_INTENT_STATES: frozenset[str] = OUTSTANDING_INTENT_STATES | {"abandoned"}
#: Executor modes.  ``local`` and ``cloud`` never consume the same queue (see ``docs/design.md``).
EXECUTOR_MODES: tuple[str, ...] = ("local", "cloud")
#: Scope name of the global "one scan at a time" lease.
SCAN_SCOPE = "scan"
#: Default writer lease in seconds (a scan budget, not a lock TTL).
DEFAULT_LEASE_SECONDS = 900
#: Upper bound for one opaque task payload (canonical JSON bytes).
MAX_PAYLOAD_BYTES = 256 * 1024
#: Upper bound for one disposition evidence object (canonical JSON bytes).
MAX_EVIDENCE_BYTES = 16 * 1024
#: Upper bound for one remote ledger document; a larger document is a bug, not state.
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
#: Longest string *value* a public ledger document may contain.  Every legitimate value
#: (sha, digest, url, timestamp, owner, event id) is far shorter; free text is not allowed.
MAX_PUBLIC_STRING_LENGTH = 300
#: Longest string *key* a public ledger document may contain (``repo|ref|stream`` keys are long).
MAX_PUBLIC_KEY_LENGTH = 512
#: Longest human-readable BLOCKED detail kept in the *local* store (never published).
MAX_REASON_DETAIL = 1024
#: Longest canonical ``event_id`` (mirrors ``taskgen.MAX_EVENT_ID_LENGTH``).
MAX_EVENT_ID_LENGTH = 256
#: Longest writer lease the ledger accepts, in seconds (one day).  A lease is a *liveness*
#: signal, not a durable setting: anything longer cannot be distinguished from a dead writer,
#: and values that are not finite numbers (``NaN``, ``inf``, ``1e308``) have no meaningful
#: expiry at all, so they are refused instead of reaching the platform clock.
MAX_LEASE_SECONDS = 86_400
#: Largest integer the ledger stores (SQLite's signed 64-bit INTEGER).  Positions, issue
#: numbers and attempt counters beyond it would raise a raw ``OverflowError`` from the driver
#: instead of the documented contract error, so they are refused at the boundary.
MAX_COUNT = 2**63 - 1

#: Shape of every disposition-evidence key.  There is deliberately no free-text shape.
EVIDENCE_KINDS: dict[str, str] = {
    "commit_sha": "sha",
    "cursor_sha": "sha",
    "event_id": "event_id",
    "issue_number": "count",
    "issue_url": "issue_url",
    "pr_number": "count",
    "pr_url": "pr_url",
    "recovered": "bool",
    "references": "pr_urls",
    "verified_at": "timestamp",
}
#: The closed key set of the evidence vocabulary (kept as a frozenset for callers/reports).
ALLOWED_EVIDENCE_KEYS: frozenset[str] = frozenset(EVIDENCE_KINDS)

#: Closed set of machine reasons an intent may be BLOCKED for.  The reason is published in the
#: remote document, so it is an enum and never free text; the human detail stays local.
BLOCK_REASONS: tuple[str, ...] = (
    "caller-blocked",
    "claim-conflict",
    "content-changed",
    "create-body-mismatch",
    "create-failed",
    "create-outcome-unknown",
    "issue-not-visible",
    "issue-number-unknown",
    "marker-number-mismatch",
    "verify-failed",
)
#: Event kinds whose anchor is derived from the event (``point_event_anchor``) rather than from a
#: commit range, so their cursor sha is stable by construction.
POINT_EVENT_KINDS: frozenset[str] = frozenset({"release", "security", "history-reset"})
#: The only reason allowed to retire an already-*verified* intent.  ``docs/architecture.md``
#: (§ ledger, ruling #10) makes a re-observed event with changed content the same identity, so
#: the intent must become BLOCKED even though it was verified; nothing else may rewrite a
#: terminal intent.
CONTENT_CHANGED_REASON = "content-changed"

_STREAM_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REF_RE = re.compile(r"^refs/(?:heads|tags)/[A-Za-z0-9._/-]+$")
#: Storage-key shape.  The *contract* id is ``task-<64 hex>`` (``contracts.compute_task_id``);
#: the ledger stores whatever id the contract derived verbatim and never re-derives it, so it
#: only enforces "a safe opaque key" here instead of duplicating the id rule.
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
#: A lease owner / resolution operator is an executor identity: no URL, no ``@``, no path.
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_FENCE_RE = re.compile(r"^[0-9a-f]{32}$")
_ISSUE_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[0-9]+$")
#: A pull-request URL is the same shape with ``pull``: no arbitrary path text may be published.
_PR_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:pull|issues)/[0-9]+$")
#: ``https://<host>/<owner>/<repo>/...`` — used to confine URL evidence to allowed repositories.
_REPO_URL_PARTS_RE = re.compile(r"^https://([A-Za-z0-9.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:[/?#].*)?$")
#: Canonical event ids (PROTOCOL.md §幂等键, mirrored from ``taskgen``/``contracts``; the ledger
#: does not import them and re-implements only the frozen *shapes*, never the id derivation).
_EVENT_KINDS: frozenset[str] = frozenset({"commit-range", "release", "security", "history-reset"})
_COMMIT_RANGE_EVENT_ID = "commit-range:range"
#: ``commit-range:<from>..<to>`` — the *descriptive* label ``history.RangeFragment.event_id``
#: carries (``docs/architecture.md``: the range is spelled into the key for logs and the ledger).
#: Accepted in addition to the canonical ``commit-range:range`` so a multi-fragment catch-up can
#: hand each fragment a distinct, bounded id; it is still two 40-hex shas, never free text.
_DESCRIPTIVE_RANGE_EVENT_ID_RE = re.compile(r"^commit-range:[0-9a-f]{40}\.\.[0-9a-f]{40}$")
_RELEASE_EVENT_ID_RE = re.compile(r"^release:[0-9]{1,20}$")
_SECURITY_INSTANT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_SECURITY_EVENT_ID_RE = re.compile(
    r"^security:GHSA-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}@" + _SECURITY_INSTANT + r"$"
)
_HISTORY_RESET_EVENT_ID_RE = re.compile(r"^history-reset:[0-9a-f]{40}$")
_HTTPS_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9._~%+/-]{0,240}$")
_CONTROL_CHARACTERS = frozenset(chr(code) for code in [*range(0x00, 0x20), 0x7F])

#: Prefixes of GitHub credential shapes (used as a *denylist* for the remote document).
#: Written as data, not as a regular expression, so this module is never itself a
#: credential-shaped string for the repository secret audit.
_CREDENTIAL_PREFIXES: tuple[str, ...] = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "xoxb-",
)
#: Key names that may never appear in a remote ledger document.
FORBIDDEN_DOCUMENT_KEYS: frozenset[str] = frozenset(
    {
        "access_token",
        "authorization",
        "body",
        "client_secret",
        "content",
        "cookie",
        "credentials",
        "diff",
        "file_content",
        "file_contents",
        "password",
        "patch",
        "private_key",
        "prompt",
        "prompts",
        "refresh_token",
        "secret",
        "session",
        "token",
    }
)


# --------------------------------------------------------------------------
# exceptions (all exit code 6 unless documented otherwise)
# --------------------------------------------------------------------------
class LedgerError(StateError):
    """Base class for a durable-state conflict (exit code 6)."""

    kind = "state"


class LeaseConflictError(LedgerError):
    """Another owner holds a live writer lease; the caller must not queue behind it."""

    kind = "lease"


class StaleFenceError(LeaseConflictError):
    """The caller's lease fence is not the current holder's: it lost the lease by takeover.

    Raised for a claim or a lease release that arrives with the fence of a lease that has since
    been taken over.  Inheriting :class:`LeaseConflictError` keeps "the lease moved" one error
    family (exit code 6).
    """

    kind = "stale-fence"


class CursorRegressionError(LedgerError):
    """A cursor was asked to move backwards."""

    kind = "cursor-regression"


class CursorConflictError(LedgerError):
    """Two different cursors claim the same position."""

    kind = "cursor-conflict"


class IntentConflictError(LedgerError):
    """A task id reappeared with different content; identical id + different content = BLOCKED."""

    kind = "intent-conflict"


class IntentStateError(LedgerError):
    """An intent transition was refused (illegal order, or a terminal intent was rewritten)."""

    kind = "intent-state"


class RecordConflictError(LedgerError):
    """A terminal disposition would have been silently replaced."""

    kind = "record-conflict"


class StoreCorruptionError(LedgerError):
    """Persisted state failed its own digest/consistency check."""

    kind = "corruption"


class ExecutorModeError(LedgerError):
    """A ledger owned by one executor mode was driven by the other."""

    kind = "executor-mode"


class AmbiguousStateError(LedgerError):
    """The store cannot prove whether a side effect happened; the answer is BLOCKED."""

    kind = "ambiguous"

    def __init__(
        self,
        message: str,
        *,
        task_id: str | None = None,
        reason: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message, detail=detail)
        self.task_id = task_id
        self.reason = reason


class BlockedError(AmbiguousStateError):
    """A scan event is durably BLOCKED and needs an explicit human decision (exit code 6)."""

    kind = "blocked"


# --------------------------------------------------------------------------
# time
# --------------------------------------------------------------------------
def utc_now(clock: Callable[[], float]) -> str:
    """ISO-8601 UTC timestamp with microseconds, from an injectable clock."""
    moment = datetime.fromtimestamp(float(clock()), tz=UTC)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> float:
    """Parse :func:`utc_now` output (or any ISO-8601 value) into epoch seconds."""
    if not isinstance(value, str) or not value:
        raise ContractError("timestamp must be a non-empty ISO-8601 string", detail=repr(value))
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("malformed ISO-8601 timestamp", detail=f"{value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


# --------------------------------------------------------------------------
# digests
# --------------------------------------------------------------------------
def canonical_json(value: Any) -> str:
    """Key-sorted, compact, ASCII-only JSON used for every digest in the ledger."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def digest_value(value: Any) -> str:
    """SHA-256 over :func:`canonical_json`."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def digest_text(text: str) -> str:
    """SHA-256 over raw UTF-8 text (used for issue bodies)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_lease_token() -> str:
    """Unpredictable fencing token for one writer lease."""
    return secrets.token_hex(16)


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------
def validate_repo(repo: str) -> str:
    """Validate a ``owner/name`` storage key (stored verbatim: task ids are case sensitive)."""
    if not isinstance(repo, str) or _REPO_RE.fullmatch(repo) is None:
        raise ContractError("ledger repo must be 'owner/name'", detail=repr(repo))
    return repo


def validate_ref(ref: str) -> str:
    """Validate a fully qualified ref (``refs/heads/...`` or ``refs/tags/...``)."""
    if not isinstance(ref, str) or _REF_RE.fullmatch(ref) is None:
        raise ContractError(
            "ledger ref must be fully qualified: refs/heads/<branch> or refs/tags/<tag>",
            detail=repr(ref),
        )
    return ref


def validate_stream(stream: str) -> str:
    """Validate an event stream name (``commits``, ``releases``, ``security``, ...)."""
    if not isinstance(stream, str) or _STREAM_RE.fullmatch(stream) is None:
        raise ContractError("ledger stream must match ^[a-z][a-z0-9-]{0,31}$", detail=repr(stream))
    return stream


def validate_task_id(task_id: str) -> str:
    """Validate a task id as a safe opaque storage key."""
    if not isinstance(task_id, str) or _TASK_ID_RE.fullmatch(task_id) is None:
        raise ContractError(
            "task_id must be 1-128 characters of [A-Za-z0-9._:-] and start with an alphanumeric",
            detail=repr(task_id),
        )
    return task_id


def validate_owner(owner: str) -> str:
    """Validate a lease owner / resolution operator string (an executor identity).

    Deliberately narrow: ``[A-Za-z0-9._-]``, starting with an alphanumeric, at most 64
    characters.  An owner is never a URL (``http://ghe.corp.local/private/project``), never an
    scp-style remote (``git@ghe.corp.local:private/project.git``) and never a token — those are
    the shapes that leaked private material into the public document (U05R6-F4), so they are
    refused at the boundary rather than filtered later.
    """
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None:
        raise ContractError(
            "lease owner must be 1-64 characters of [A-Za-z0-9._-], starting with an alphanumeric",
            detail="a URL, an scp-style remote or a token is never an owner",
        )
    if looks_like_token(owner):
        raise ContractError("lease owner looks like a credential", detail="owners are identities")
    return owner


def validate_scope(scope: str) -> str:
    """Validate a writer-lease scope: ``scan`` or ``repo:<owner>/<name>``."""
    if scope == SCAN_SCOPE:
        return scope
    if isinstance(scope, str) and scope.startswith("repo:") and _REPO_RE.fullmatch(scope[5:]):
        return scope
    raise ContractError("lease scope must be 'scan' or 'repo:<owner>/<name>'", detail=repr(scope))


def validate_mode(mode: str) -> str:
    """Validate an executor mode (``local`` or ``cloud``)."""
    if mode not in EXECUTOR_MODES:
        raise ContractError(f"executor mode must be one of {', '.join(EXECUTOR_MODES)}", detail=repr(mode))
    return mode


def validate_disposition(disposition: str) -> str:
    """Validate a disposition against ``PROTOCOL.md`` §处置与关闭."""
    if disposition not in DISPOSITIONS:
        raise ContractError(f"disposition must be one of {', '.join(DISPOSITIONS)}", detail=repr(disposition))
    return disposition


def validate_sha(sha: str, *, stream: str) -> str:
    """Validate a cursor sha.

    The ``commits`` stream always points at a commit, so it must be a full 40-hex sha.  Other
    streams (``releases``, ``security``) may be anchored on an event id instead and then carry
    an empty sha; a non-empty sha is still required to be a full commit sha.
    """
    if sha == "" and stream != "commits":
        return sha
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise ContractError(
            "cursor sha must be a full lowercase 40-hex commit sha"
            + ("" if stream == "commits" else " (or empty for non-commit streams)"),
            detail=repr(sha),
        )
    return sha


def validate_digest(digest: str, *, label: str = "digest") -> str:
    """Validate a lowercase hex SHA-256 digest string."""
    if not isinstance(digest, str) or _DIGEST_RE.fullmatch(digest) is None:
        raise ContractError(f"{label} must be 64 lowercase hex characters", detail=repr(digest))
    return digest


def validate_timestamp(value: str, label: str = "timestamp") -> str:
    """Validate a non-empty ISO-8601 timestamp string (the format :func:`utc_now` produces)."""
    if not isinstance(value, str) or not value:
        raise ContractError(f"{label} must be a non-empty ISO-8601 string", detail=repr(value))
    parse_timestamp(value)
    return value


def validate_reason(reason: str) -> str:
    """Validate the reason attached to a BLOCKED intent (short, single line)."""
    if not isinstance(reason, str) or not reason.strip():
        raise ContractError("a BLOCKED intent needs a non-empty reason")
    if len(reason) > 1024:
        raise ContractError("the BLOCKED reason is too long (max 1024 characters)")
    if "\n" in reason:
        raise ContractError("the BLOCKED reason must be a single line")
    return reason


def validate_event_id(event_id: str) -> str:
    """Validate an event id against the four canonical contract shapes.

    ``commit-range:range``, ``release:<id>``, ``security:<GHSA>@<instant>`` and
    ``history-reset:<40-hex sha>`` are the only shapes ``PROTOCOL.md`` §幂等键 defines, and the
    remote document is public, so anything else (a base64 blob, a free-form note, a path) is
    refused rather than published.  The shapes mirror ``taskgen``/``contracts``; the ledger does
    not import them and never re-derives an id.
    """
    if not isinstance(event_id, str) or not event_id:
        raise ContractError("event_id must be a non-empty string", detail=repr(event_id))
    if len(event_id) > MAX_EVENT_ID_LENGTH:
        raise ContractError(
            f"event_id must be at most {MAX_EVENT_ID_LENGTH} characters",
            detail=f"{len(event_id)} characters",
        )
    if any(character in _CONTROL_CHARACTERS or character.isspace() for character in event_id):
        raise ContractError("event_id must not contain whitespace or control characters")
    if event_id == _COMMIT_RANGE_EVENT_ID:
        return event_id
    if _DESCRIPTIVE_RANGE_EVENT_ID_RE.fullmatch(event_id) is not None:
        return event_id
    if _RELEASE_EVENT_ID_RE.fullmatch(event_id) is not None:
        return event_id
    if _SECURITY_EVENT_ID_RE.fullmatch(event_id) is not None:
        return event_id
    if _HISTORY_RESET_EVENT_ID_RE.fullmatch(event_id) is not None:
        return event_id
    kind = event_id.split(":", 1)[0]
    raise ContractError(
        "event_id is not a canonical event identity",
        detail=(
            f"kind {kind!r} must be one of {sorted(_EVENT_KINDS)} with its frozen key shape "
            "(commit-range:range, commit-range:<from>..<to>, release:<id>, "
            "security:<GHSA>@<instant>, history-reset:<40-hex sha>)"
        ),
    )


def _validate_json_value(value: Any, *, depth: int = 0) -> None:
    if depth > 8:
        raise ContractError("payload evidence is nested too deeply (max 8 levels)")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ContractError("payload must not contain NaN or Infinity")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise ContractError("payload object keys must be non-empty strings")
            _validate_json_value(item, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_json_value(item, depth=depth + 1)
        return
    raise ContractError(
        "payload must contain only JSON values (null/bool/number/string/list/object)",
        detail=type(value).__name__,
    )


def validate_payload(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate an opaque task payload and return a plain ``dict`` copy.

    ``None`` is allowed (a :class:`~upstream_sync.ledger.remote.RemoteLedger` never stores
    payloads, so it reports ``None`` back).  A payload is size bounded so a mistake cannot
    turn into an unbounded write.
    """
    if payload is None:
        return None
    if not isinstance(payload, Mapping):
        raise ContractError("payload must be a JSON object", detail=type(payload).__name__)
    materialised = dict(payload)
    _validate_json_value(materialised)
    size = len(canonical_json(materialised).encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise ContractError(
            "payload exceeds the ledger size limit",
            detail=f"{size} bytes > {MAX_PAYLOAD_BYTES}",
        )
    return materialised


def payload_digest(payload: Mapping[str, Any] | None) -> str:
    """Digest of an opaque payload; ``None`` has a well-known digest (the digest of ``null``)."""
    return digest_value(validate_payload(payload))


def _validate_evidence_value(key: str, kind: str, value: Any) -> Any:
    """Validate one evidence value against the shape its key declares."""
    if value is None:
        raise ContractError(f"evidence {key} must not be null; omit the key instead when there is no value")
    if kind == "sha":
        return _require_full_sha(key, value)
    if kind == "event_id":
        return validate_event_id(value)
    if kind == "count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ContractError(f"evidence {key} must be a positive integer", detail=repr(value))
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ContractError(f"evidence {key} must be a boolean", detail=repr(value))
        return value
    if kind == "issue_url":
        return validate_issue_url(value)
    if kind == "pr_url":
        return validate_pr_url(value)
    if kind == "https_url":
        if not isinstance(value, str) or _HTTPS_URL_RE.fullmatch(value) is None:
            raise ContractError(f"evidence {key} must be an https URL", detail=repr(value)[:80])
        return value
    if kind == "timestamp":
        if not isinstance(value, str):
            raise ContractError(f"evidence {key} must be an ISO-8601 string", detail=repr(value))
        return validate_timestamp(value, key)
    if kind == "pr_urls":
        if isinstance(value, str) or not isinstance(value, (list, tuple)):
            raise ContractError(f"evidence {key} must be a list of https URLs")
        if len(value) > 16:
            raise ContractError(f"evidence {key} may hold at most 16 entries")
        return [_validate_evidence_value(key, "pr_url", item) for item in value]
    raise ContractError(f"unknown evidence shape {kind!r}", detail=key)


def validate_pr_url(url: str) -> str:
    """Validate an issue/pull-request URL: no arbitrary path text may be published."""
    if not isinstance(url, str) or _PR_URL_RE.fullmatch(url) is None:
        raise ContractError(
            "a pull-request URL must look like https://<host>/<owner>/<repo>/(pull|issues)/<number>",
            detail=repr(url)[:80],
        )
    return url


def _require_full_sha(key: str, value: Any) -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise ContractError(
            f"evidence {key} must be a full 40-character lowercase commit sha",
            detail=repr(value)[:80],
        )
    return value


def validate_evidence(evidence: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate disposition evidence against the shaped vocabulary of :data:`EVIDENCE_KINDS`.

    Values are never free text: each key has a shape (sha, event id, count, https URL,
    timestamp, boolean, list of URLs).  Anything else — a note, a summary, a prompt, a diff —
    is refused rather than published, because the remote ledger document lives on a public ref.
    """
    if evidence is None:
        return {}
    if not isinstance(evidence, Mapping):
        raise ContractError("evidence must be a JSON object", detail=type(evidence).__name__)
    materialised: dict[str, Any] = {}
    for key, value in evidence.items():
        if key not in EVIDENCE_KINDS:
            raise ContractError(
                "evidence key is not part of the ledger vocabulary",
                detail=f"{key!r} not in {sorted(EVIDENCE_KINDS)}; there are no free-text keys",
            )
        materialised[key] = _validate_evidence_value(key, EVIDENCE_KINDS[key], value)
    size = len(canonical_json(materialised).encode("utf-8"))
    if size > MAX_EVIDENCE_BYTES:
        raise ContractError(
            "evidence exceeds the ledger size limit",
            detail=f"{size} bytes > {MAX_EVIDENCE_BYTES}",
        )
    return materialised


def validate_block_reason(reason: str) -> str:
    """Validate the machine reason of a BLOCKED intent against :data:`BLOCK_REASONS`."""
    if reason not in BLOCK_REASONS:
        raise ContractError(
            f"BLOCKED reason must be one of {', '.join(BLOCK_REASONS)}",
            detail=repr(reason),
        )
    return reason


def validate_reason_detail(detail: str | None) -> str | None:
    """Validate the human-readable BLOCKED detail.  It is stored **locally only**."""
    if detail is None:
        return None
    if not isinstance(detail, str) or not detail.strip():
        raise ContractError("reason detail must be a non-empty string", detail=repr(detail))
    if len(detail) > MAX_REASON_DETAIL:
        raise ContractError("reason detail is too long", detail=f"max {MAX_REASON_DETAIL} chars")
    if "\n" in detail or "\r" in detail:
        raise ContractError("reason detail must be a single line")
    return detail


def validate_operator_note(note: str) -> str:
    """Validate the note of an explicit BLOCKED resolution (local audit trail only)."""
    if not isinstance(note, str) or not note.strip():
        raise ContractError("a resolution needs a non-empty note")
    if len(note) > 500:
        raise ContractError("the resolution note is too long (max 500 characters)")
    if "\n" in note or "\r" in note:
        raise ContractError("the resolution note must be a single line")
    return note


def validate_lease_fence(fence: LeaseFence | None) -> LeaseFence | None:
    """Validate a caller-supplied lease fence before it is compared with the store."""
    if fence is None:
        return None
    if not isinstance(fence, LeaseFence):
        raise ContractError("fence must be a LeaseFence", detail=type(fence).__name__)
    validate_scope(fence.scope)
    validate_owner(fence.owner)
    if not isinstance(fence.fence, str) or _FENCE_RE.fullmatch(fence.fence) is None:
        raise ContractError("fence must be 32 lowercase hex characters", detail=repr(fence.fence))
    if isinstance(fence.epoch, bool) or not isinstance(fence.epoch, int) or fence.epoch < 1:
        raise ContractError("fence epoch must be a positive integer", detail=repr(fence.epoch))
    return fence


def check_fence(fence: LeaseFence | None, current: WriterLease | None) -> None:
    """Refuse a write whose fence is not the current lease holder's (taken-over lease).

    ``fence=None`` means "unfenced caller" and is accepted: the step-by-step API must stay
    usable without a lease, and the claim-applied rule still protects it.  A *fenced* caller
    whose lease was taken over is refused, which is what stops a frozen writer from waking up
    and creating an issue after someone else took the repository.
    """
    validated = validate_lease_fence(fence)
    if validated is None:
        return
    if current is None:
        raise StaleFenceError(
            "the lease this fence belongs to no longer exists",
            detail=f"{validated.scope}: no current holder",
        )
    if current.fence != validated.fence:
        raise StaleFenceError(
            "this writer lost its lease (taken over by another owner); refusing the write",
            detail=(
                f"{validated.scope}: fence {validated.fence[:8]}… is not the current holder's "
                f"(epoch {current.epoch}, owner {current.owner!r})"
            ),
        )


def validate_issue_url(url: str | None) -> str | None:
    """Validate an issue URL as the canonical public ``https://host/owner/repo/issues/N`` shape."""
    if url is None:
        return None
    if not isinstance(url, str) or _ISSUE_URL_RE.fullmatch(url) is None:
        raise ContractError(
            "issue_url must look like https://<host>/<owner>/<repo>/issues/<number>",
            detail=repr(url),
        )
    return url


def repo_scope(repo: str) -> str:
    """Lease scope of one repository (case-folded: GitHub repo names are case insensitive)."""
    return f"repo:{validate_repo(repo).casefold()}"


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Cursor:
    """Progress marker for one ``(repo, ref, stream)`` triple.

    ``sha`` is the last fully accounted-for upstream commit (empty for streams anchored on an
    event id).  ``event_id`` names the event that produced this position.  ``position`` is the
    ledger's own monotone sequence number.  ``updated_at`` and ``digest`` are written by the
    store: a caller passes :meth:`design` and receives a *sealed* cursor back.
    """

    repo: str
    ref: str
    stream: str
    sha: str = ""
    event_id: str = ""
    position: int = 0
    updated_at: str = ""
    digest: str = ""

    @classmethod
    def design(
        cls,
        repo: str,
        ref: str,
        stream: str,
        *,
        sha: str = "",
        event_id: str = "",
        position: int = 0,
    ) -> Cursor:
        """Build a cursor before the store stamps ``updated_at``/``digest``."""
        return cls(
            repo=validate_repo(repo),
            ref=validate_ref(ref),
            stream=validate_stream(stream),
            sha=validate_sha(sha, stream=validate_stream(stream)),
            event_id=validate_event_id(event_id) if event_id else "",
            position=_validate_position(position),
        )

    @property
    def sealed(self) -> bool:
        """Whether the store stamped this cursor."""
        return bool(self.digest) and bool(self.updated_at)

    def identity(self) -> dict[str, Any]:
        """The part of the cursor the digest covers and the ordering rules compare."""
        return {
            "repo": self.repo,
            "ref": self.ref,
            "stream": self.stream,
            "sha": self.sha,
            "event_id": self.event_id,
            "position": self.position,
        }

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection."""
        return {**self.identity(), "updated_at": self.updated_at, "digest": self.digest}


def _validate_position(position: int) -> int:
    if isinstance(position, bool) or not isinstance(position, int) or position < 0:
        raise ContractError("cursor position must be a non-negative integer", detail=repr(position))
    if position > MAX_COUNT:
        raise ContractError(f"cursor position must be at most {MAX_COUNT}", detail=repr(position))
    return position


def validate_count(value: Any, *, label: str, minimum: int = 1) -> int:
    """Validate a stored counter (position, issue number, attempt) against the store's range.

    The range is the SQLite signed 64-bit INTEGER: a larger value would surface as a raw
    ``OverflowError`` from the driver, which is outside the documented error taxonomy.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContractError(f"{label} must be an integer", detail=repr(value))
    if value < minimum:
        raise ContractError(f"{label} must be an integer >= {minimum}", detail=repr(value))
    if value > MAX_COUNT:
        raise ContractError(f"{label} must be at most {MAX_COUNT}", detail=repr(value))
    return value


def validate_lease_seconds(value: Any) -> float:
    """Validate a lease duration: a finite number of seconds in ``(0, MAX_LEASE_SECONDS]``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError("lease_seconds must be a number", detail=repr(value))
    if isinstance(value, int):
        # Compare the integer exactly: ``math.isfinite(10**400)`` raises OverflowError while
        # converting to float, so an enormous int must be bounded before the float path.
        if not 0 < value <= MAX_LEASE_SECONDS:
            raise ContractError(
                f"lease_seconds must be at most {MAX_LEASE_SECONDS} (one day) and positive",
                detail=repr(value),
            )
        return float(value)
    if not math.isfinite(value):
        raise ContractError(
            "lease_seconds must be finite",
            detail=f"{value!r} has no meaningful expiry; use seconds",
        )
    if not value > 0:
        raise ContractError("lease_seconds must be a positive number", detail=repr(value))
    if value > MAX_LEASE_SECONDS:
        raise ContractError(
            f"lease_seconds must be at most {MAX_LEASE_SECONDS} (one day)",
            detail=repr(value),
        )
    return float(value)


def cursor_digest(cursor: Cursor) -> str:
    """Digest over a cursor's sealed identity."""
    return digest_value(cursor.identity())


@dataclass(frozen=True, slots=True)
class Intent:
    """Durable record of "a task id is about to exist".

    ``payload`` is ``None`` for :class:`~upstream_sync.ledger.remote.RemoteLedger`: the remote
    document stores only :attr:`payload_digest`, never the payload itself (public metadata
    only).  Recovery therefore relies on the digest: a re-planned payload that hashes
    differently is :class:`IntentConflictError`, never an overwrite.
    """

    task_id: str
    event_id: str
    repo: str
    ref: str
    stream: str
    payload_digest: str
    state: str
    created_at: str
    updated_at: str
    payload: Mapping[str, Any] | None = None
    position: int | None = None
    expires_at: str | None = None
    issue_number: int | None = None
    issue_url: str | None = None
    verified_at: str | None = None
    body_digest: str | None = None
    attempts: int = 0
    #: Machine reason (a :data:`BLOCK_REASONS` member), always persisted, published.
    #: ``content-changed`` is the only reason a previously *verified* intent may be retired
    #: (``docs/architecture.md``: a re-observed event with changed content keeps its identity).
    reason: str | None = None
    #: Human-readable detail.  Stored in the *local* store only, never in the remote document.
    reason_detail: str | None = None
    #: Owner that claimed the create step (structured: :func:`validate_owner` shape).
    claimed_by: str | None = None
    #: State the intent was in when it went BLOCKED (``pending``/``creating``/``created``/
    #: ``verified``), or ``None`` for a block that predates this field.  It is what makes
    #: ``accept_content`` restore the *origin* state instead of fabricating ``verified``.
    blocked_from_state: str | None = None
    #: Digest of the *observed* payload that raised a ``content-changed`` block.  It is recorded
    #: when the block is booked and, once an operator accepts the change, it stops the stream
    #: conflicting: ``plan`` accepts either :attr:`payload_digest` (the recorded identity) or
    #: this acknowledged digest.  The recorded digest itself is never overwritten.
    observed_digest: str | None = None

    def is_expired(self, now: float) -> bool:
        """Whether ``expires_at`` is in the past (never authorises a re-create)."""
        if self.expires_at is None:
            return False
        return parse_timestamp(self.expires_at) <= now

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection (payload included only when the store kept it)."""
        data: dict[str, Any] = {
            "task_id": self.task_id,
            "event_id": self.event_id,
            "repo": self.repo,
            "ref": self.ref,
            "stream": self.stream,
            "payload_digest": self.payload_digest,
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "position": self.position,
            "expires_at": self.expires_at,
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "verified_at": self.verified_at,
            "body_digest": self.body_digest,
            "attempts": self.attempts,
            "reason": self.reason,
            "reason_detail": self.reason_detail,
            "claimed_by": self.claimed_by,
        }
        if self.payload is not None:
            data["payload"] = dict(self.payload)
        return data


@dataclass(frozen=True, slots=True)
class Record:
    """A disposition decision for one task id (``PROTOCOL.md`` §处置与关闭)."""

    task_id: str
    repo: str
    ref: str
    stream: str
    event_id: str
    disposition: str
    evidence: Mapping[str, Any]
    recorded_at: str
    updated_at: str
    evidence_digest: str
    digest: str

    @property
    def terminal(self) -> bool:
        """Whether the disposition claims the event is finished."""
        return self.disposition in TERMINAL_DISPOSITIONS

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection."""
        return {
            "task_id": self.task_id,
            "repo": self.repo,
            "ref": self.ref,
            "stream": self.stream,
            "event_id": self.event_id,
            "disposition": self.disposition,
            "evidence": dict(self.evidence),
            "recorded_at": self.recorded_at,
            "updated_at": self.updated_at,
            "evidence_digest": self.evidence_digest,
            "digest": self.digest,
        }


def record_digest(record: Record) -> str:
    """Digest of a record's *decision* (timestamps excluded: they are metadata)."""
    return digest_value(
        {
            "task_id": record.task_id,
            "disposition": record.disposition,
            "evidence_digest": record.evidence_digest,
        }
    )


@dataclass(frozen=True, slots=True)
class LeaseFence:
    """Who a write believes it is: the lease scope, owner, fencing token and epoch.

    Carried by the create *claim* so that a writer whose lease was taken over (it froze past the
    TTL and somebody else took the repository) cannot claim a task and POST an issue after the
    new owner started working on the same event.
    """

    scope: str
    owner: str
    fence: str
    epoch: int

    @classmethod
    def of(cls, lease: WriterLease) -> LeaseFence:
        """Build the fence of a held lease."""
        return cls(scope=lease.scope, owner=lease.owner, fence=lease.fence, epoch=lease.epoch)

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection."""
        return {
            "scope": self.scope,
            "owner": self.owner,
            "fence": self.fence,
            "epoch": self.epoch,
        }


@dataclass(frozen=True, slots=True)
class Claim:
    """Result of the create claim (:meth:`Ledger.mark_intent_creating`).

    ``applied`` is the whole point: ``True`` means *this* call performed ``pending -> creating``
    and the caller may POST.  ``False`` means somebody else (or an earlier call of ours) already
    claimed, so the caller must search for the marker instead of creating; posting anyway is how
    two live writers end up creating two issues for one task id.
    """

    applied: bool
    previous_state: str
    intent: Intent


@dataclass(frozen=True, slots=True)
class WriterLease:
    """One held writer lease.

    ``took_over`` is true when the previous lease had expired and this acquisition reclaimed
    it; ``previous_owner``/``previous_expires_at`` then say whose lease it was, so a takeover
    is never invisible.  ``fence`` is this holder's random fencing token: releasing with a stale
    fence is refused instead of stealing the lease from its new owner.  It is called ``fence``
    rather than ``token`` on purpose — the remote document denylist refuses any key named
    ``token``, and a lease fence is coordination state, never a credential.
    """

    scope: str
    owner: str
    fence: str
    epoch: int
    acquired_at: str
    expires_at: str
    took_over: bool = False
    previous_owner: str | None = None
    previous_expires_at: str | None = None

    def is_expired(self, now: float) -> bool:
        """Whether this lease has already expired at ``now``."""
        return parse_timestamp(self.expires_at) <= now

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready projection."""
        return {
            "scope": self.scope,
            "owner": self.owner,
            "fence": self.fence,
            "epoch": self.epoch,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "took_over": self.took_over,
            "previous_owner": self.previous_owner,
            "previous_expires_at": self.previous_expires_at,
        }


# --------------------------------------------------------------------------
# shared policy decisions
#
# Each function is pure: it inspects the persisted state plus the requested change and either
# returns the action the backend must perform or raises.  Both backends call the very same
# functions, inside their own transaction/CAS, so the two storage engines cannot drift apart.
# --------------------------------------------------------------------------
#: States a ``content-changed`` block can originate from, i.e. the only states an
#: ``accept_content`` resolution may restore (plus the fallback for an upgraded document).
CONTENT_CHANGED_ORIGINS: frozenset[str] = frozenset({"pending", "creating", "created", "verified"})


def accepts_digest(intent: Intent, digest: str) -> bool:
    """Whether ``digest`` is in the intent's accepted content set.

    The set is the recorded identity (:attr:`Intent.payload_digest`) plus, once a
    ``content-changed`` block has recorded what changed, the observed digest the operator may
    acknowledge.  The recorded digest is never overwritten; a *third* version is outside the set
    and is a fresh conflict.
    """
    return digest == intent.payload_digest or (
        intent.observed_digest is not None and digest == intent.observed_digest
    )


def decide_begin_intent(
    existing: Intent | None,
    *,
    payload_digest: str,
) -> Literal["create", "noop"]:
    """Decide whether ``begin_intent`` creates a row or is an idempotent replay."""
    if existing is None:
        return "create"
    validate_digest(payload_digest, label="payload_digest")
    if not accepts_digest(existing, payload_digest):
        raise IntentConflictError(
            "task id already exists with different content; refusing to overwrite it",
            detail=(
                f"{existing.task_id}: stored digest {existing.payload_digest}, "
                f"requested digest {payload_digest} (identical id + different content = BLOCKED)"
            ),
        )
    return "noop"


def decide_intent_transition(
    existing: Intent,
    *,
    action: str,
    target_state: str,
) -> Literal["noop", "apply"]:
    """Decide whether an intent transition is a replay, a legal move, or refused."""
    if target_state not in INTENT_STATES:
        raise ContractError(f"unknown intent state {target_state!r}")
    if existing.state == target_state:
        return "noop"
    if existing.state in ("verified", "abandoned"):
        raise IntentStateError(
            f"intent is already terminal ({existing.state}); refusing to {action} it",
            detail=f"{existing.task_id}: terminal intents are never rewritten",
        )
    legal: dict[str, frozenset[str]] = {
        "mark_creating": frozenset({"pending"}),
        "mark_created": frozenset({"pending", "creating"}),
        "mark_verified": frozenset({"created"}),
        "abandon": frozenset({"pending", "creating", "created"}),
    }
    allowed = legal.get(action)
    if allowed is None:
        raise ContractError(f"unknown intent action {action!r}")
    if existing.state not in allowed:
        raise IntentStateError(
            f"illegal intent transition {existing.state} -> {target_state} via {action}",
            detail=f"{existing.task_id}",
        )
    return "apply"


def intent_evidence_problem(intent: Intent) -> str | None:
    """Why a stored intent's state is *not* backed by evidence, or ``None`` if it is.

    ``created`` means "an issue exists" and ``verified`` means "an issue exists and its body was
    read back", so both require an issue number (and ``verified`` additionally a verification
    timestamp and the body digest).  A state without its evidence is a fabricated state: trusting
    it marks an event handled with no issue in existence (U05R6-F1).  The returned sentence names
    the repair path, because this is a *state* problem, not a caller error.
    """
    repair = (
        "Reconcile the task id against the issue tracker (create the issue and record it) or "
        "delete the pre-release ledger state so the event is re-planned."
    )
    if intent.state in ("created", "verified") and intent.issue_number is None:
        return (
            f"the intent claims {intent.state!r} but records no issue number, so the state is not "
            f"backed by evidence. {repair}"
        )
    if intent.state == "verified" and (intent.verified_at is None or intent.body_digest is None):
        missing = "verified_at" if intent.verified_at is None else "body_digest"
        return (
            f"the intent claims 'verified' but records no {missing}, so the verification is not "
            f"backed by evidence. {repair}"
        )
    return None


def decide_abandon(
    existing: Intent, *, reason: str, observed_digest: str | None = None
) -> Literal["noop", "apply"]:
    """Decide whether an intent may go BLOCKED.

    Every non-terminal state may be abandoned.  A **verified** intent is terminal and may only
    be retired for :data:`CONTENT_CHANGED_REASON` — the case ``docs/architecture.md`` rules on:
    a re-observed event whose payload changed keeps its identity, so the verified intent has to
    become BLOCKED instead of being silently ignored.  Nothing else rewrites a terminal intent.

    ``observed_digest`` is the digest of the content that triggered the block.  It is required
    for ``content-changed`` (an operator needs to be able to acknowledge *what* changed) and
    refused for any other reason.
    """
    validate_block_reason(reason)
    # An intent that is already BLOCKED stays as it was: the first block wins, and a caller that
    # re-encounters it (the step API on a blocked intent) must get BLOCKED, not a contract error
    # about a digest the original block already recorded.
    if existing.state == "abandoned":
        return "noop"
    if observed_digest is not None:
        if reason != CONTENT_CHANGED_REASON:
            raise ContractError(
                "only a content-changed block records an observed payload digest",
                detail=f"reason {reason!r}",
            )
        validate_digest(observed_digest, label="observed_digest")
    elif reason == CONTENT_CHANGED_REASON:
        raise ContractError(
            "a content-changed block must record the observed payload digest",
            detail=f"{existing.task_id}: the acknowledgement compares against it",
        )
    if existing.state == "verified" and reason != CONTENT_CHANGED_REASON:
        raise IntentStateError(
            "a verified intent can only be retired by a content change",
            detail=f"{existing.task_id}: reason {reason!r} is not {CONTENT_CHANGED_REASON!r}",
        )
    return "apply"


def decide_block_resolution(
    existing: Intent,
    *,
    evidence_issue: int | None = None,
    allow_retry: bool = False,
    accept_content: bool = False,
) -> tuple[str, int | None]:
    """Decide which state an explicitly resolved BLOCKED intent returns to.

    Resetting to ``pending`` would be wrong: ``pending`` means "nothing was ever attempted", so
    the next run would do a single marker search and POST — discarding the issue number the
    intent already holds and the number the operator verified by hand (review U05R2-F1).  The
    restored state therefore matches what is *known*:

    * a number is known (recorded on the intent, or supplied as resolution evidence) -> the
      record is filled in and the state becomes ``created``, so the next run re-reads that
      issue with bounded retries before touching the marker search;
    * no number is known -> ``creating``, so the next run performs a *bounded* marker search and
      BLOCKS when the marker never appears instead of creating;
    * ``allow_retry`` (an explicit operator decision that no issue exists) -> ``pending``, and
      even that path searches with the full retry budget (and reads a recorded number back)
      before it creates.

    A *different* issue number in the evidence than the one recorded is a conflict: the operator
    must not merge two issues by resolving a block.

    A ``content-changed`` block is resolved by ``accept_content=True``, which means *"the
    observed content is acknowledged; resume the normal recovery path of the pre-block state"*.
    The restored state is therefore :attr:`Intent.blocked_from_state` — the state the intent was
    in when the block was booked — and not a blanket ``verified``:

    ``pending``    nothing was created: search the marker, create, verify, commit.
    ``creating``   the create outcome is unknown: search the marker; not found stays BLOCKED.
    ``created``    the issue exists: re-read it by number, verify, commit, record.
    ``verified``   only the bookkeeping is missing: commit the cursor and write the record.
                   (When the cursor already covers the event this is the acknowledgement-only
                   case and nothing else needs to happen.)

    Restoring ``verified`` is legal **only** when the block genuinely came from ``verified``:
    fabricating it would report an event as handled with no issue in existence.
    ``allow_retry`` is meaningless here and is refused, as is ``accept_content`` for any other
    block reason.
    """
    if existing.state != "abandoned":
        raise IntentStateError(
            "only a BLOCKED intent can be resolved", detail=f"{existing.task_id} is {existing.state}"
        )
    if existing.reason == CONTENT_CHANGED_REASON:
        if accept_content and allow_retry:
            raise ContractError(
                "accepting a content change and retrying a create are different decisions",
                detail=f"{existing.task_id}: pass only one of accept_content/allow_retry",
            )
        if not accept_content:
            raise IntentStateError(
                "a content-changed block is resolved by accepting the observed content",
                detail=(
                    f"{existing.task_id}: pass accept_content=True after reviewing the change "
                    "(the accepted content then stops conflicting and the recovery path of the "
                    "pre-block state resumes)"
                ),
            )
        if existing.observed_digest is None:
            raise IntentStateError(
                "the block does not record the observed content",
                detail=(
                    f"{existing.task_id}: there is no acknowledged digest, so accepting would "
                    "resolve a conflict the ledger cannot describe"
                ),
            )
        origin = existing.blocked_from_state
        if origin not in CONTENT_CHANGED_ORIGINS:
            raise IntentStateError(
                "the block predates origin recording; it cannot be resolved automatically",
                detail=(
                    f"{existing.task_id}: blocked_from_state={origin!r} is not one of "
                    f"{sorted(CONTENT_CHANGED_ORIGINS)}. The intent's pre-block state is not "
                    "knowable from this record, and a verified state is never fabricated (that "
                    "would mark the event handled with no issue in existence). Reconcile the "
                    "task id against the issue tracker to rebuild the state, or delete the "
                    "pre-release ledger state and let the next scan re-plan the event."
                ),
            )
        issue_number = existing.issue_number if origin in ("created", "verified") else None
        restored = replace(existing, state=origin, issue_number=issue_number)
        problem = intent_evidence_problem(restored)
        if problem is not None:
            # A resolution must never write a state the ledger then refuses to read: that would
            # brick the store for every later operation (U05R7-F2).
            raise IntentStateError(
                "refusing to restore a state the ledger would then refuse to read",
                detail=(f"{existing.task_id}: origin {origin!r} is not backed by evidence. {problem}"),
            )
        return origin, issue_number
    if accept_content:
        raise IntentStateError(
            "there is no content change to accept",
            detail=f"{existing.task_id} is blocked for {existing.reason!r}",
        )
    if evidence_issue is not None:
        validate_count(evidence_issue, label="resolution evidence")
    if (
        evidence_issue is not None
        and existing.issue_number is not None
        and existing.issue_number != evidence_issue
    ):
        raise IntentConflictError(
            "the resolution names a different issue than the ledger recorded",
            detail=(
                f"{existing.task_id}: recorded #{existing.issue_number}, resolution says #{evidence_issue}"
            ),
        )
    number = existing.issue_number if existing.issue_number is not None else evidence_issue
    if number is not None:
        return "created", number
    if allow_retry:
        return "pending", None
    return "creating", None


def decide_mark_created(
    existing: Intent,
    *,
    issue_number: int,
    issue_url: str | None,
) -> Literal["noop", "apply"]:
    """Decide the ``created`` transition, refusing two different issues for one task id.

    A second, *different* issue number for the same task id means a duplicate was created; the
    store must say so loudly instead of keeping the last writer's number.
    """
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number < 1:
        raise ContractError("issue_number must be a positive integer", detail=repr(issue_number))
    validate_count(issue_number, label="issue_number")
    validate_issue_url(issue_url)
    if existing.state in ("created", "verified"):
        if existing.issue_number is not None and existing.issue_number != issue_number:
            raise IntentConflictError(
                "two different issues were reported for the same task id",
                detail=(
                    f"{existing.task_id}: recorded #{existing.issue_number}, "
                    f"reported #{issue_number} (duplicate creation is BLOCKED, never merged)"
                ),
            )
        if existing.state == "verified":
            return "noop"
        return "noop"
    return decide_intent_transition(existing, action="mark_created", target_state="created")


def decide_mark_verified(
    existing: Intent,
    *,
    body_digest: str,
) -> Literal["noop", "apply"]:
    """Decide the ``verified`` transition, refusing a body that changed after verification.

    ``PROTOCOL.md`` §状态机: an edit revokes the previous approval and the body digest has to be
    re-checked.  A different digest on an already-verified intent is therefore a conflict for a
    human, not a silent update.
    """
    validate_digest(body_digest, label="body_digest")
    if existing.state == "verified":
        if existing.body_digest is not None and existing.body_digest != body_digest:
            raise IntentConflictError(
                "the issue body changed after it was verified; the verification is stale",
                detail=(
                    f"{existing.task_id}: verified digest {existing.body_digest[:12]}…, "
                    f"current digest {body_digest[:12]}…"
                ),
            )
        return "noop"
    return decide_intent_transition(existing, action="mark_verified", target_state="verified")


def decide_cursor_advance(
    stored: Cursor | None,
    new: Cursor,
    *,
    blocking_intents: Sequence[Intent] = (),
    via_intent: Intent | None = None,
    allow_rewind: bool = False,
) -> Literal["advance", "noop"]:
    """Decide whether a cursor write advances, is a replay, or must be refused.

    Refused when (a) it moves backwards and ``allow_rewind`` is false, (b) it claims a position
    that already holds different content, (c) an outstanding intent of the same stream sits at
    or before the target position (that would silently skip an unconfirmed event), or (d) the
    intent it claims to be confirmed by is not verified / does not cover this event.
    """
    if stored is not None:
        if new.position < stored.position:
            if not allow_rewind:
                raise CursorRegressionError(
                    "refusing to move a cursor backwards",
                    detail=(
                        f"{stored.repo} {stored.ref} {stored.stream}: stored position "
                        f"{stored.position} (sha {stored.sha or '-'}), requested position {new.position}"
                    ),
                )
        elif new.position == stored.position:
            same = new.sha == stored.sha and new.event_id == stored.event_id
            if same:
                return "noop"
            if not allow_rewind:
                raise CursorConflictError(
                    "two different cursors claim the same position",
                    detail=(
                        f"{stored.repo} {stored.ref} {stored.stream} position {stored.position}: "
                        f"stored event {stored.event_id or '-'} sha {stored.sha or '-'}, "
                        f"requested event {new.event_id or '-'} sha {new.sha or '-'}"
                    ),
                )
    for intent in blocking_intents:
        if via_intent is not None and intent.task_id == via_intent.task_id:
            continue
        if intent.position is not None:
            covered = intent.position <= new.position
        else:
            covered = intent.event_id == new.event_id
        if not covered:
            continue
        raise IntentStateError(
            "cursor advance blocked by an unconfirmed intent (no silent skip)",
            detail=(
                f"{new.repo} {new.ref} {new.stream}: task {intent.task_id} is {intent.state} "
                f"at position {intent.position}; verify it (or resolve it explicitly) first"
            ),
        )
    if via_intent is not None:
        if via_intent.state != "verified":
            raise IntentStateError(
                "a cursor may only be confirmed by a verified intent",
                detail=f"{via_intent.task_id} is {via_intent.state}",
            )
        problem = intent_evidence_problem(via_intent)
        if problem is not None:
            raise IntentStateError(
                "refusing to confirm a cursor with an intent that is not backed by evidence",
                detail=f"{via_intent.task_id}: {problem}",
            )
        if (via_intent.repo, via_intent.ref, via_intent.stream) != (new.repo, new.ref, new.stream):
            raise ContractError(
                "the confirming intent belongs to a different stream",
                detail=f"{via_intent.task_id}: {via_intent.repo} {via_intent.ref} {via_intent.stream}",
            )
        if via_intent.event_id != new.event_id:
            raise ContractError(
                "the confirming intent does not cover the cursor's event",
                detail=f"intent event {via_intent.event_id!r} vs cursor event {new.event_id!r}",
            )
        if via_intent.position is not None and via_intent.position > new.position:
            raise IntentStateError(
                "the confirming intent sits after the cursor position",
                detail=f"intent position {via_intent.position} > cursor position {new.position}",
            )
    return "advance"


def decide_record(
    existing: Record | None,
    *,
    disposition: str,
    evidence_digest: str,
    allow_override: bool = False,
) -> Literal["create", "noop", "update"]:
    """Decide whether a disposition write creates, replays or replaces a record.

    A terminal disposition (``ported``/``equivalent``/``not-applicable``) is never silently
    replaced: that would rewrite a human decision (``PROTOCOL.md`` §Claim 与证据:
    append-only or controlled CAS).
    """
    validate_disposition(disposition)
    validate_digest(evidence_digest, label="evidence_digest")
    if existing is None:
        return "create"
    if existing.disposition == disposition and existing.evidence_digest == evidence_digest:
        return "noop"
    if existing.terminal and not allow_override:
        raise RecordConflictError(
            "refusing to replace a terminal disposition",
            detail=(
                f"{existing.task_id}: {existing.disposition} -> {disposition}; "
                "pass allow_override with an explicit justification"
            ),
        )
    return "update"


def decide_lease(
    existing: WriterLease | None,
    *,
    scope: str,
    owner: str,
    now: float,
) -> Literal["acquire", "takeover", "held"]:
    """Decide whether a writer may take ``scope``.

    ``held`` means a lease is still live: the caller fails fast with
    :class:`LeaseConflictError` instead of waiting (a waiting writer would deadlock a scan and
    hide the misconfiguration).  That includes a re-acquire by the *same* owner: one scope has
    one holder, and double-acquiring it without releasing is a bug worth surfacing.  ``takeover``
    means the previous lease expired and this acquisition must be visible as such.

    ``owner`` has to be unique per live writer (a run id, a pid, a hostname); two processes that
    share an owner string would be indistinguishable in the lease record.
    """
    validate_scope(scope)
    validate_owner(owner)
    if existing is None:
        return "acquire"
    if existing.is_expired(now):
        return "takeover"
    return "held"


def decide_claim_intent(
    existing: Intent,
    *,
    fence: LeaseFence | None = None,
    lease: WriterLease | None = None,
) -> Literal["apply", "noop"]:
    """Decide whether a create claim is mine to make.

    ``apply`` means the intent was ``pending`` and *this* call moved it to ``creating``.  A
    ``noop`` (already ``creating``, or ``created``/``verified``) is **not** success: a create
    attempt may already be in flight or may have created the issue, so the caller must adopt an
    existing marker or block — never POST.  A fenced claim from a lease that was taken over is
    refused outright (:class:`StaleFenceError`).
    """
    check_fence(fence, lease)
    if existing.state in ("creating", "created", "verified"):
        # Somebody (maybe an earlier call of ours) already claimed the create step.  This is not
        # success: the caller must look for the marker instead of POSTing.
        return "noop"
    if existing.state == "abandoned":
        raise IntentStateError(
            "cannot claim a create step for a BLOCKED intent; resolve the block first",
            detail=f"{existing.task_id}: {existing.reason or 'no reason recorded'}",
        )
    decision = decide_intent_transition(existing, action="mark_creating", target_state="creating")
    return "apply" if decision == "apply" else "noop"


def decide_lease_renewal(
    existing: WriterLease | None,
    *,
    fence: LeaseFence | None,
    scope: str,
    owner: str,
    now: float,
) -> bool:
    """Decide whether ``renew_writer`` may extend the lease (heartbeat).

    Returns ``True`` when the lease should be re-stamped, ``False`` when it is already fresh
    enough that a renewal would be a pointless write (that is what keeps an idle scan from
    committing).  Raises when the lease is gone or was taken over.
    """
    check_fence(fence, existing)
    if existing is None:
        raise StaleFenceError(
            "cannot renew a lease that no longer exists", detail=f"{scope} owned by {owner!r}"
        )
    if existing.owner != owner:
        raise StaleFenceError(
            "cannot renew a lease owned by another owner",
            detail=f"{scope}: owner is {existing.owner!r}",
        )
    if existing.is_expired(now):
        raise StaleFenceError(
            "cannot renew an expired lease; re-acquire it",
            detail=f"{scope} expired at {existing.expires_at}",
        )
    return True


# --------------------------------------------------------------------------
# remote document policy (fail closed)
# --------------------------------------------------------------------------
def split_repo_url(value: str) -> tuple[str, str, str] | None:
    """``(host, owner, name)`` of a ``https://<host>/<owner>/<repo>/...`` URL, or ``None``."""
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    match = _REPO_URL_PARTS_RE.match(value)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def url_repository(value: str) -> str | None:
    """``owner/name`` of a ``https://<host>/<owner>/<repo>/...`` URL, or ``None``."""
    parts = split_repo_url(value)
    return None if parts is None else f"{parts[1]}/{parts[2]}"


def _token_tail_run(value: str, start: int) -> int:
    """Length of the alphanumeric/``_-`` run after ``start``."""
    run = 0
    for character in value[start:]:
        if not (character.isalnum() or character in "_-"):
            break
        run += 1
    return run


#: How long an alphanumeric tail after a credential prefix has to be to count as a secret.
MIN_TOKEN_TAIL = 16


def looks_like_token(value: str) -> bool:
    """Whether a string *contains* a credential anywhere (prefix + high-entropy tail).

    The search is deliberately not anchored: a token embedded in a longer value (an owner such
    as ``runner-<token>``, a URL path, a JSON key) is just as much a leak as one that starts the
    string, and the public document is a leak surface regardless of position.
    """
    if not isinstance(value, str):
        return False
    for prefix in _CREDENTIAL_PREFIXES:
        start = value.find(prefix)
        while start != -1:
            if _token_tail_run(value, start + len(prefix)) >= MIN_TOKEN_TAIL:
                return True
            start = value.find(prefix, start + 1)
    if "-----BEGIN " in value and "PRIVATE KEY" in value:
        return True
    return "bearer " in value.casefold()


def _walk_document(
    value: Any,
    *,
    path: str,
    findings: list[str],
    allowed_repositories: frozenset[str] | None = None,
    allowed_hosts: frozenset[str] | None = None,
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                findings.append(f"{path}: non-string key")
                continue
            if len(key) > MAX_PUBLIC_KEY_LENGTH:
                findings.append(f"{path}: key longer than {MAX_PUBLIC_KEY_LENGTH} characters")
            if _has_control_characters(key):
                findings.append(f"{path}: key contains control characters")
            if key.casefold() in FORBIDDEN_DOCUMENT_KEYS:
                findings.append(f"{path}.{key}: forbidden key")
            if looks_like_token(key):
                findings.append(f"{path}.{key}: credential-shaped key")
            _walk_document(
                item,
                path=f"{path}.{key}",
                findings=findings,
                allowed_repositories=allowed_repositories,
                allowed_hosts=allowed_hosts,
            )
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk_document(
                item,
                path=f"{path}[{index}]",
                findings=findings,
                allowed_repositories=allowed_repositories,
                allowed_hosts=allowed_hosts,
            )
        return
    if isinstance(value, str):
        if looks_like_token(value):
            findings.append(f"{path}: credential-shaped value")
        if len(value) > MAX_PUBLIC_STRING_LENGTH:
            findings.append(
                f"{path}: string longer than {MAX_PUBLIC_STRING_LENGTH} characters "
                "(free text is not allowed in the public ledger document)"
            )
        if _has_control_characters(value):
            findings.append(f"{path}: string contains control characters")
        if value.startswith("https://") and (allowed_repositories is not None or allowed_hosts is not None):
            parts = split_repo_url(value)
            if parts is None:
                findings.append(f"{path}: unparseable URL")
            else:
                host, owner, name = parts
                if allowed_hosts is not None and host.casefold() not in allowed_hosts:
                    findings.append(f"{path}: URL host is outside the ledger allow-list")
                if (
                    allowed_repositories is not None
                    and f"{owner}/{name}".casefold() not in allowed_repositories
                ):
                    findings.append(f"{path}: URL points at a repository outside the ledger allow-list")


def _has_control_characters(value: str) -> bool:
    return any(character in _CONTROL_CHARACTERS for character in value)


def assert_public_document(
    document: Mapping[str, Any],
    *,
    allowed_repositories: Collection[str] | None = None,
    allowed_hosts: Collection[str] | None = None,
) -> None:
    """Fail closed if a remote ledger document could carry private data.

    Five rules, all exercised by tests: no forbidden key name (``token``, ``prompt``, ``body``,
    ``diff``, ...), no credential-shaped value, no string longer than
    :data:`MAX_PUBLIC_STRING_LENGTH` or containing control characters, and — when
    ``allowed_repositories``/``allowed_hosts`` are given — every ``https://`` value must point
    at one of those hosts *and* one of those ``owner/name`` repositories.  The host matters:
    ``https://evil.example/Owner/Target/issues/1`` has the right path and the wrong origin.  The
    remote backend always passes both lists (defaults: ``github.com`` and the repository that
    owns the state ref).

    A violation refuses the whole write with :class:`~upstream_sync.errors.PolicyError` (exit 7)
    and nothing is sent.  The finding text never repeats the offending value: logs are a leak
    surface too.
    """
    findings: list[str] = []
    allowed = (
        None if allowed_repositories is None else frozenset(item.casefold() for item in allowed_repositories)
    )
    hosts = None if allowed_hosts is None else frozenset(item.casefold() for item in allowed_hosts)
    _walk_document(
        document,
        path="document",
        findings=findings,
        allowed_repositories=allowed,
        allowed_hosts=hosts,
    )
    if findings:
        raise PolicyError(
            "refusing to write a remote ledger document that could carry private data",
            detail="; ".join(findings[:8]),
        )

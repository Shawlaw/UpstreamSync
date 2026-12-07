"""Ledger vocabulary: value objects, digests, validation and shared policies (U05).

Everything in this module is storage-agnostic.  :class:`~upstream_sync.ledger.local.LocalLedger`
(SQLite) and :class:`~upstream_sync.ledger.remote.RemoteLedger` (CAS JSON document on the
``upstream-state`` ref) speak *exactly* the same vocabulary: the same records, the same
digests and the same policy decisions.  Keeping the policy here instead of duplicating it in
both backends is what makes "local mode" and "cloud mode" interchangeable per
``DESIGN.md`` §状态与幂等.

Decisions recorded here
-----------------------
Opaque payloads, digests as identity
    A task payload is an opaque JSON object; the ledger never interprets it and never
    imports ``taskgen``.  Identity of a payload is :func:`payload_digest`, a SHA-256 over a
    key-sorted canonical JSON encoding — so two dicts with the same content but a different
    insertion order are the same payload, while a changed value is a different one.  A task
    id that reappears with a different digest is *not* an update: it is
    :class:`IntentConflictError` (BLOCKED), because overwriting it would silently replace
    what a human may already be reviewing (``PROTOCOL.md`` §幂等键: 相同 ID 内容不一致则 BLOCKED).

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

Evidence is a closed vocabulary
    ``record_disposition`` accepts only the keys in :data:`ALLOWED_EVIDENCE_KEYS` with scalar
    or list-of-scalar values.  A closed vocabulary cannot accidentally carry a prompt, a diff
    or a token to the remote document, and it keeps the remote ledger small and reviewable.

Exception types live here
    ``base.py`` imports this module, so the exceptions both the policy functions and the two
    backends raise must live below it.  Every one of them subclasses
    :class:`~upstream_sync.errors.StateError` (exit code 6, "ledger state conflict") except the
    document-policy failures, which are :class:`~upstream_sync.errors.PolicyError` (exit 7).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
#: Executor modes.  ``local`` and ``cloud`` never consume the same queue (``DESIGN.md``).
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

#: Keys the disposition evidence may use.  Closed on purpose: see the module docstring.
ALLOWED_EVIDENCE_KEYS: frozenset[str] = frozenset(
    {
        "commit_sha",
        "cursor_sha",
        "event_id",
        "issue_number",
        "issue_url",
        "note",
        "pr_number",
        "pr_url",
        "reason",
        "references",
        "summary",
        "verified_at",
    }
)

_STREAM_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REF_RE = re.compile(r"^refs/(?:heads|tags)/[A-Za-z0-9._/-]+$")
#: Storage-key shape.  The *contract* id is ``task-<64 hex>`` (``contracts.compute_task_id``);
#: the ledger stores whatever id the contract derived verbatim and never re-derives it, so it
#: only enforces "a safe opaque key" here instead of duplicating the id rule.
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,191}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_ISSUE_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[0-9]+$")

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
    """Validate a lease owner string (executor identity, never a credential)."""
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None:
        raise ContractError("lease owner must be 1-192 characters of [A-Za-z0-9._:@/-]", detail=repr(owner))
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
    """Validate an event id from ``taskgen`` (``commit-range:<a>..<b>``, ``release:<id>`` ...)."""
    if not isinstance(event_id, str) or not event_id or len(event_id) > 512:
        raise ContractError("event_id must be a non-empty string of at most 512 characters")
    if any(character.isspace() for character in event_id):
        raise ContractError("event_id must not contain whitespace", detail=repr(event_id))
    return event_id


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


def validate_evidence(evidence: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate disposition evidence against the closed vocabulary of :data:`ALLOWED_EVIDENCE_KEYS`."""
    if evidence is None:
        return {}
    if not isinstance(evidence, Mapping):
        raise ContractError("evidence must be a JSON object", detail=type(evidence).__name__)
    materialised: dict[str, Any] = {}
    for key, value in evidence.items():
        if key not in ALLOWED_EVIDENCE_KEYS:
            raise ContractError(
                "evidence key is not part of the ledger vocabulary",
                detail=f"{key!r} not in {sorted(ALLOWED_EVIDENCE_KEYS)}",
            )
        if isinstance(value, (list, tuple)):
            items = list(value)
            for item in items:
                if not isinstance(item, str) or len(item) > 512:
                    raise ContractError(
                        "evidence list values must be strings of at most 512 characters",
                        detail=str(key),
                    )
            materialised[key] = items
            continue
        if value is not None and not isinstance(value, (str, int, bool)):
            raise ContractError(
                "evidence values must be strings, integers, booleans, null or lists of strings",
                detail=f"{key}={type(value).__name__}",
            )
        if isinstance(value, str) and len(value) > 2048:
            raise ContractError("evidence string is too long", detail=f"{key}: {len(value)} chars")
        materialised[key] = value
    size = len(canonical_json(materialised).encode("utf-8"))
    if size > MAX_EVIDENCE_BYTES:
        raise ContractError(
            "evidence exceeds the ledger size limit",
            detail=f"{size} bytes > {MAX_EVIDENCE_BYTES}",
        )
    return materialised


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
    return position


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
    reason: str | None = None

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
def decide_begin_intent(
    existing: Intent | None,
    *,
    payload_digest: str,
) -> Literal["create", "noop"]:
    """Decide whether ``begin_intent`` creates a row or is an idempotent replay."""
    if existing is None:
        return "create"
    validate_digest(payload_digest, label="payload_digest")
    if existing.payload_digest != payload_digest:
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
    append-only 或受控 CAS).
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

    ``held`` means another owner's lease is still live: the caller fails fast with
    :class:`LeaseConflictError` instead of waiting (a waiting writer would deadlock a scan and
    hide the misconfiguration).  ``takeover`` means the previous lease expired and this
    acquisition must be visible as such.
    """
    validate_scope(scope)
    validate_owner(owner)
    if existing is None:
        return "acquire"
    if existing.is_expired(now):
        return "takeover"
    return "held"


# --------------------------------------------------------------------------
# remote document policy (fail closed)
# --------------------------------------------------------------------------
def looks_like_credential(value: str) -> bool:
    """Whether a string looks like a credential (prefix + high-entropy tail)."""
    if not isinstance(value, str):
        return False
    for prefix in _CREDENTIAL_PREFIXES:
        if value.startswith(prefix) and len(value) >= len(prefix) + 16:
            tail = value[len(prefix) :]
            if all(character.isalnum() or character in "_-" for character in tail):
                return True
    if "-----BEGIN " in value and "PRIVATE KEY" in value:
        return True
    return value.lower().startswith("bearer ") and len(value) > 16


def _walk_document(value: Any, *, path: str, findings: list[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                findings.append(f"{path}: non-string key")
                continue
            if key.casefold() in FORBIDDEN_DOCUMENT_KEYS:
                findings.append(f"{path}.{key}: forbidden key")
            _walk_document(item, path=f"{path}.{key}", findings=findings)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _walk_document(item, path=f"{path}[{index}]", findings=findings)
        return
    if isinstance(value, str) and looks_like_credential(value):
        findings.append(f"{path}: credential-shaped value")


def assert_public_document(document: Mapping[str, Any]) -> None:
    """Fail closed if a remote ledger document could carry private data.

    The remote ledger stores *only* public metadata by construction (payloads are reduced to
    their digest), but defence in depth is cheap: a forbidden key name or a credential-shaped
    value refuses the whole write with :class:`~upstream_sync.errors.PolicyError` (exit 7) and
    nothing is sent.  The finding text never repeats the offending value — logs are a leak
    surface too.
    """
    findings: list[str] = []
    _walk_document(document, path="document", findings=findings)
    if findings:
        raise PolicyError(
            "refusing to write a remote ledger document that could carry private data",
            detail="; ".join(findings[:8]),
        )

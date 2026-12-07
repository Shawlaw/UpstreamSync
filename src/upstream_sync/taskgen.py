"""Contract task construction, issue envelope rendering and strict parsing (task U04).

This module is the only place that *creates* an issue-task payload.  It owns
three things and deliberately nothing else:

* the exact identity (``task_id``) of an event, computed by
  :mod:`upstream_sync.contracts` — never re-implemented here;
* the machine-readable envelope described by
  ``contracts/issue-task/v1/PROTOCOL.md`` §信封与身份;
* the redacted, display-only human summary that follows it.

Decisions recorded here
-----------------------
Identity comes from ``contracts``, always
    Upstream tasks split ``upstream.event_id`` with
    :func:`upstream_sync.contracts.split_event_id` and pass the resulting
    ``(event_kind, event_key)`` pair to :func:`contracts.compute_task_id`.  The
    hash is never recomputed locally, so the frozen fixture reproduces exactly
    (see ``test_u04_fixture_task_is_reproduced_by_build_task``).  Maintainer
    tasks use :func:`contracts.compute_maintainer_task_id`, the single authority
    for the independent maintainer scheme (U04 review F7).

``commit-range`` uses the frozen ``range`` event key
    The frozen fixture and PROTOCOL.md §幂等键 give a commit range the event key
    ``range`` (``commit-range:range``), while ``history.RangeFragment.event_id``
    spells the range into the key (``commit-range:<from>..<to>``).  Both bind the
    same data — ``from_sha``/``to_sha`` are already hash components — but only
    one identity can be canonical, and the frozen example wins.  taskgen
    therefore emits ``commit-range:range``, accepts the same value on input, and
    rejects any other commit-range key so that a given range has exactly one
    ``task_id``.

Point events have a derived identity anchor
    A release, security advisory or history reset is a *point* event: it has no
    commit range to anchor, and its observed ref head changes between scans.  If
    ``to_sha`` were an observed anchor, the same event would mint a new
    ``task_id`` every time the ref moved, and repeated scans would duplicate
    issues (U04 review F1).  taskgen therefore derives a synthetic 40-hex anchor
    from the canonical event id (``point_event_anchor``) and uses it as
    ``to_sha``: the identity becomes a pure function of the event payload.  The
    anchor is *not* a commit and must never be resolved or fetched; the
    human-readable display link points at the release list, the advisory page or
    the reset commit instead.  A caller-supplied anchor is rejected by
    :func:`build_task` so two identities for one event are impossible.

Release event keys carry their immutability discriminator
    ``release:<id>@<immutable instant>`` mirrors the security convention
    ``security:<GHSA>@<updated_at>``: an edited release is a new event, an
    unchanged release keeps one identity.  ``history.plan_events`` records only
    the raw release id, so :func:`task_from_fragment` requires the timestamp as
    its ``event_discriminator`` argument.

Display links are derived, never supplied
    The only URLs this module emits are built on the fixed
    ``https://github.com`` host from validated fields: a compare link for a
    commit range, ``/releases`` for a release, the advisory page for a GHSA and
    ``/commit/<sha>`` for a history reset.  A caller may pass ``compare_url`` in
    an ``upstream`` mapping, but only when it is byte-identical to the derived
    value: the field is display-only, never a fetch target (PROTOCOL.md:
    比较链接仅展示).

The parser is a strict, total inverse of the renderer
    ``parse_issue_body`` enforces the 64 KiB limit, exactly one envelope, a
    single fenced ``json`` block immediately inside it, a bounded JSON nesting
    depth, ``contracts.loads_strict`` (duplicate keys, NaN/Infinity and
    recursion rejected), the frozen ``schema_version``, the schema, and the
    recomputed identity.  Everything outside the envelope is inert display text:
    it is never parsed, evaluated or trusted.  CRLF line endings are normalised
    because they are a transport artefact, not content.

Maintainer identity cannot be verified from the payload
    The contract schema has no field for the maintainer key, so a body can never
    prove its own maintainer ``task_id``.  ``parse_issue_body`` therefore
    requires a trusted ``maintainer_key`` for maintainer payloads (or a trusted
    ``expected_task_id`` from the ledger/issue record) and fails closed
    otherwise; ``contracts.verify_task_identity`` refuses unverifiable
    maintainer ids too (U04 review F2).  ``render_issue_body`` and the JSONL
    helpers take the same trusted inputs.

``expected_repository`` mismatch is a :class:`~upstream_sync.errors.ContractError`
    The body parsed fine but describes a different target, so it is not the
    task we asked for; nothing is executed either way, and a contract violation
    (exit 3) is the honest signal.  ``PolicyError`` (exit 7) is reserved for a
    genuine safety refusal — credential-shaped text — because that content must
    never reach a public issue.

Redaction policy: reject, never sanitise
    Any string in a task payload that contains a credential-shaped value
    (GitHub token, fine-grained PAT, PEM private-key header, AWS access key,
    Slack token, URL userinfo, or an assigned secret-looking value) is refused,
    wherever it sits — title, requirements, acceptance, event id, task id,
    schema version, an upstream field or even a key.  Such content means the
    scan pipeline already ingested a secret; quietly sanitising it would publish
    a redacted issue and hide the incident.  Error text never echoes the
    offending value (contract/schema errors are re-raised with credential shapes
    redacted, and value descriptions go through ``_describe``).  Text that would
    corrupt the envelope (HTML comments, code fences, control characters,
    unpaired surrogates) is refused too.  The rendered summary repeats only
    fields of the validated payload, contains no environment details, timestamps
    or hostnames, and says explicitly that it is display-only.

    Redaction here is content-based.  Whether a *private* upstream may be named
    in a *public* issue at all is a visibility decision that needs GitHub API
    data and belongs to ``issue_writer`` (``docs/architecture.md``); taskgen
    adds no data of its own, and the only URL it ever emits is the one derived
    from the validated payload fields on the fixed GitHub host.

Errors
    :class:`~upstream_sync.errors.ContractError` (exit 3) for every payload
    limit, schema violation, envelope defect and identity mismatch;
    :class:`~upstream_sync.errors.PolicyError` (exit 7) for credential-shaped
    content; :class:`~upstream_sync.errors.ConfigError` (exit 2) when the caller
    asks a builder for an event that does not exist (for example a
    ``history-reset`` task from a fast-forward anomaly).

Stricter than the schema, on purpose
    The frozen schema only describes a payload's *shape*.  taskgen additionally
    requires :func:`contracts.verify_task_identity`, the ``type`` implied by the
    event kind, a single fenced JSON block, an empty ``commits`` list for
    release/security/history-reset events, the derived point-event anchor, and a
    commit range whose last commit is its head.  A parsed body is therefore
    exactly a body this module could have rendered, so
    ``parse_issue_body(render_issue_body(task))`` is the identity.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import CONTRACT_VERSION
from .contracts import (
    MAX_ISSUE_BODY_BYTES,
    compute_maintainer_task_id,
    compute_task_id,
    dumps_canonical,
    loads_strict,
    split_event_id,
    validate,
    verify_task_identity,
)
from .errors import ConfigError, ContractError, PolicyError
from .history import MAX_FRAGMENT, Anomaly, Classification, RangeFragment, classify_paths

# --------------------------------------------------------------------------
# frozen contract values and module limits
# --------------------------------------------------------------------------
#: Version of the vendored contract this module produces (``schema_version``).
SCHEMA_VERSION = CONTRACT_VERSION

#: The one envelope marker pair (PROTOCOL.md §信封与身份).
ENVELOPE_MARKER = "<!-- issue-task:v1 -->"
ENVELOPE_END_MARKER = "<!-- /issue-task -->"
FENCE_OPEN = "```json"
FENCE_CLOSE = "```"

#: Fixed candidate source (never a user-supplied URL).
GITHUB_HOST = "https://github.com"

SOURCE_UPSTREAM = "upstream-sync"
SOURCE_MAINTAINER = "maintainer"
SOURCES = (SOURCE_UPSTREAM, SOURCE_MAINTAINER)

COMMIT_RANGE_KIND = "commit-range"
RELEASE_KIND = "release"
SECURITY_KIND = "security"
HISTORY_RESET_KIND = "history-reset"
MAINTAINER_KIND = "maintainer"
EVENT_KINDS = frozenset({COMMIT_RANGE_KIND, RELEASE_KIND, SECURITY_KIND, HISTORY_RESET_KIND})

#: Event kinds that have no commit range: point events (see the module docstring).
POINT_EVENT_KINDS = frozenset({RELEASE_KIND, SECURITY_KIND, HISTORY_RESET_KIND})

#: Canonical ``event_key`` of a commit range (PROTOCOL.md §幂等键, frozen fixture).
COMMIT_RANGE_KEY = "range"

UPSTREAM_PORT_TYPE = "upstream.port"
UPSTREAM_SECURITY_TYPE = "upstream.security"
UPSTREAM_HISTORY_RESET_TYPE = "upstream.history-reset"
UPSTREAM_TYPES = frozenset({UPSTREAM_PORT_TYPE, UPSTREAM_SECURITY_TYPE, UPSTREAM_HISTORY_RESET_TYPE})
MAINTAINER_TYPES = frozenset({"feature", "bug", "docs", "test", "dependency"})

#: The task type each upstream event kind must produce.
EVENT_TASK_TYPE = {
    COMMIT_RANGE_KIND: UPSTREAM_PORT_TYPE,
    RELEASE_KIND: UPSTREAM_PORT_TYPE,
    SECURITY_KIND: UPSTREAM_SECURITY_TYPE,
    HISTORY_RESET_KIND: UPSTREAM_HISTORY_RESET_TYPE,
}

PRIORITIES = ("P0", "P1", "P2", "P3", "P4")

#: Schema limits enforced *before* validation so the error names the field.
MAX_TITLE_LENGTH = 200
MAX_TEXT_ITEM_LENGTH = 2000
MAX_TEXT_ITEMS = 40
MAX_COMMITS = MAX_FRAGMENT  # 250, the frozen ``task.commits`` maxItems
MAX_EVENT_ID_LENGTH = 256
MAX_REF_LENGTH = 200
MAX_REPOSITORY_LENGTH = 200
MAX_MAINTAINER_KEY_LENGTH = 200

#: Hard bounds that keep hostile input inside the error taxonomy (U04 review F3/F5).
MAX_JSON_NESTING = 64
MAX_PAYLOAD_WALK_DEPTH = 64

# --------------------------------------------------------------------------
# patterns
# --------------------------------------------------------------------------
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_TASK_ID_RE = re.compile(r"task-[0-9a-f]{64}")
_INSTANT_TEXT = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_INSTANT_RE = re.compile(_INSTANT_TEXT)
#: ``<release id>@<immutable instant>`` (U04 review F1).
_RELEASE_KEY_RE = re.compile(r"[0-9]+@" + _INSTANT_TEXT)
#: ``<GHSA>-xxxx-xxxx-xxxx@<ISO-8601 UTC instant>`` (PROTOCOL.md §幂等键).
_SECURITY_KEY_RE = re.compile(r"GHSA-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}@" + _INSTANT_TEXT)
_REF_PREFIXES = ("refs/heads/", "refs/tags/")
_REF_FORBIDDEN_CHARS = frozenset(' ~^:?*[\\"')
_CONTROL_CHARACTERS = frozenset("\x7f")
_LINE_SEPARATORS = ("\u2028", "\u2029")

#: Credential shapes that must never appear in a payload or a rendered body.
#: The patterns are described, not echoed, by the tests: the CI audit greps the
#: working tree for live-looking tokens.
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

#: The canonical key order.  ``dumps_canonical`` preserves insertion order, so a
#: fixed order is what makes the bytes (and therefore the envelope) stable.
TASK_KEYS = (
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
UPSTREAM_KEYS = ("repository", "ref", "from_sha", "to_sha", "event_id", "commits", "compare_url")
_UPSTREAM_MAPPING_KEYS = frozenset(UPSTREAM_KEYS)
_UPSTREAM_REQUIRED_KEYS = ("repository", "ref", "event_id")

#: The only content allowed between the markers: whitespace, one fenced json
#: block, whitespace.  ``DOTALL`` so a pretty-printed JSON block still parses;
#: anything else inside the envelope is a malformed envelope.
_ENVELOPE_BODY_RE = re.compile(
    r"\A\s*" + re.escape(FENCE_OPEN) + r"[ \t]*\n(?P<json>.*?)\n" + re.escape(FENCE_CLOSE) + r"\s*\Z",
    re.DOTALL,
)


# --------------------------------------------------------------------------
# value object
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True, kw_only=True)
class UpstreamEvent:
    """The upstream half of a task: what happened, where, and when.

    ``event_id`` is the canonical ``<event_kind>:<event_key>`` string; its kind
    selects the task ``type`` and the identity components.  ``commits`` is the
    ordered coverage record of a commit range and must be empty for release,
    security and history-reset events, which are point events.

    ``to_sha`` is required for a commit range and is the derived
    :func:`point_event_anchor` for a point event: leave it ``None`` (or pass the
    derived value) for those kinds.  An observed ref head must never be supplied
    here, because it would give one event several ``task_id`` values.
    """

    repository: str
    ref: str
    event_id: str
    to_sha: str | None = None
    from_sha: str | None = None
    commits: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# redaction helpers (error text is a leak surface too)
# --------------------------------------------------------------------------
def _redact(text: str) -> str:
    """Replace every credential-shaped substring with ``<redacted>``."""
    for _, pattern in _CREDENTIAL_PATTERNS:
        text = pattern.sub("<redacted>", text)
    return text


def _describe(value: object, *, limit: int = 80) -> str:
    """A redacted, truncated description of a value for an error message."""
    rendered = _redact(repr(value))
    if len(rendered) > limit:
        rendered = rendered[: limit - 3] + "..."
    return rendered


def _redacted_error(error: ContractError) -> ContractError:
    """Re-raise a contract error with credential shapes removed from its text."""
    detail = _redact(error.detail) if error.detail else None
    return ContractError(_redact(error.message), detail=detail)


# --------------------------------------------------------------------------
# small validators (they run before the schema so the error names the field)
# --------------------------------------------------------------------------
def _check_choice(value: object, field: str, allowed: Sequence[str]) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if value not in allowed:
        raise ContractError(f"{field} must be one of {', '.join(allowed)}", detail=f"got {_describe(value)}")
    return value


def _check_repository(value: object, field: str) -> str:
    """Validate a GitHub ``Owner/Name`` full name (the contract's pattern, tightened)."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if len(value) > MAX_REPOSITORY_LENGTH or _REPOSITORY_RE.fullmatch(value) is None:
        raise ContractError(
            f"{field} must be a GitHub repository full name",
            detail=f"got {_describe(value)}; expected 'Owner/Name'",
        )
    # The contract regex allows '.'/'..' components; GitHub never returns them and
    # path normalisation would make the derived compare link ambiguous.
    if any(component in (".", "..") for component in value.split("/")):
        raise ContractError(f"{field} contains a '.' or '..' path component", detail=_describe(value))
    # A credential-shaped name is not a repository; refuse to put it in a payload.
    _check_no_secrets(value, field)
    return value


def _check_sha(value: object, field: str) -> str:
    """Require a full, lower-case, 40-hex commit SHA (never normalise a guess)."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a commit SHA", detail=f"got {type(value).__name__}")
    if _SHA_RE.fullmatch(value) is None:
        raise ContractError(f"{field} must be 40 lowercase hex characters", detail=f"got {_describe(value)}")
    return value


def _check_sha_optional(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _check_sha(value, field)


def _check_instant(value: object, field: str) -> str:
    """Require the one ISO-8601 UTC shape GitHub emits for timestamps."""
    if not isinstance(value, str) or _INSTANT_RE.fullmatch(value) is None:
        raise ContractError(
            f"{field} must be a canonical ISO-8601 UTC instant",
            detail=f"got {_describe(value)}; expected YYYY-MM-DDTHH:MM:SSZ",
        )
    return value


def _check_ref(value: object, field: str) -> str:
    """Require a fully qualified ``refs/heads/...`` or ``refs/tags/...`` ref."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if not value:
        raise ContractError(f"{field} must not be empty")
    if len(value) > MAX_REF_LENGTH:
        raise ContractError(
            f"{field} must be at most {MAX_REF_LENGTH} characters", detail=f"got {len(value)}"
        )
    if not value.startswith(_REF_PREFIXES):
        raise ContractError(
            f"{field} must be a fully qualified ref",
            detail=f"got {_describe(value)}; expected refs/heads/<name> or refs/tags/<name>",
        )
    name = value.split("/", 2)[2]
    if (
        not name
        or ".." in name
        or "//" in name
        or name.startswith(("/", "."))
        or name.endswith(("/", ".", ".lock"))
        or any(character in _REF_FORBIDDEN_CHARS for character in name)
    ):
        raise ContractError(f"{field} is not a valid ref name", detail=f"got {_describe(value)}")
    _check_no_markup(value, field)
    _check_no_secrets(value, field)
    return value


def _check_commits(value: object, field: str = "upstream.commits") -> tuple[str, ...]:
    """Require an ordered, duplicate-free tuple of at most 250 full SHAs."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ContractError(f"{field} must be an array of commit SHAs", detail=f"got {type(value).__name__}")
    items = tuple(value)
    if len(items) > MAX_COMMITS:
        raise ContractError(f"{field} must contain at most {MAX_COMMITS} commits", detail=f"got {len(items)}")
    seen: set[str] = set()
    for index, item in enumerate(items):
        sha = _check_sha(item, f"{field}[{index}]")
        if sha in seen:
            raise ContractError(f"{field} contains a duplicate commit", detail=f"{sha} at index {index}")
        seen.add(sha)
    return items


def _check_text(value: object, field: str, *, max_length: int | None = None) -> str:
    """Validate one display string: length, no controls/markup, no secrets."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if not value:
        raise ContractError(f"{field} must not be empty")
    if max_length is not None and len(value) > max_length:
        raise ContractError(f"{field} must be at most {max_length} characters", detail=f"got {len(value)}")
    # Credentials first: their error must not echo the value.
    _check_no_secrets(value, field)
    _check_no_markup(value, field)
    return value


def _check_text_items(value: object, field: str) -> tuple[str, ...]:
    """Validate ``requirements``/``acceptance``: <= 40 unique items of <= 2000 chars."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ContractError(f"{field} must be an array of strings", detail=f"got {type(value).__name__}")
    items = tuple(value)
    if len(items) > MAX_TEXT_ITEMS:
        raise ContractError(
            f"{field} must contain at most {MAX_TEXT_ITEMS} items", detail=f"got {len(items)}"
        )
    seen: set[str] = set()
    for index, item in enumerate(items):
        text = _check_text(item, f"{field}[{index}]", max_length=MAX_TEXT_ITEM_LENGTH)
        if text in seen:
            raise ContractError(f"{field} contains a duplicate item", detail=f"{field}[{index}]")
        seen.add(text)
    return items


def _check_no_surrogates(value: str, field: str) -> None:
    """Reject unpaired surrogate code points: they cannot be encoded as UTF-8."""
    for character in value:
        code = ord(character)
        if 0xD800 <= code <= 0xDFFF:
            raise ContractError(
                f"{field} must not contain an unpaired surrogate code point",
                detail=f"{field} contains U+{code:04X}",
            )


def _check_no_markup(value: str, field: str) -> None:
    """Reject text that would corrupt the envelope or the Markdown summary."""
    _check_no_surrogates(value, field)
    for character in value:
        if ord(character) < 0x20 or character in _CONTROL_CHARACTERS:
            raise ContractError(
                f"{field} must not contain control characters",
                detail=f"{field} contains U+{ord(character):04X}",
            )
    for separator in _LINE_SEPARATORS:
        if separator in value:
            raise ContractError(f"{field} must not contain a Unicode line separator", detail=field)
    if "<!--" in value or "-->" in value:
        raise ContractError(
            f"{field} must not contain an HTML comment marker",
            detail=f"{field} contains an envelope/hostile-markup sequence",
        )
    if FENCE_CLOSE in value:
        raise ContractError(f"{field} must not contain a code fence", detail=field)


def _check_no_secrets(value: str, field: str) -> None:
    """Refuse credential-shaped text; never echo the offending value."""
    for shape, pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(value):
            raise PolicyError(
                f"refusing to handle a {field} that contains a {shape}-shaped string",
                detail="the value is not echoed, because the error text is a leak surface too",
            )


def _check_event_id(value: object, field: str = "upstream.event_id") -> tuple[str, str]:
    """Split and validate ``<event_kind>:<event_key>`` against the canonical shapes."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if not value:
        raise ContractError(f"{field} must not be empty")
    if len(value) > MAX_EVENT_ID_LENGTH:
        raise ContractError(
            f"{field} must be at most {MAX_EVENT_ID_LENGTH} characters", detail=f"got {len(value)}"
        )
    if ":" not in value:
        raise ContractError(
            f"{field} must be '<event_kind>:<event_key>'", detail="the ':' separator is missing"
        )
    kind, key = split_event_id(value)
    if kind not in EVENT_KINDS:
        raise ContractError(
            f"{field} has an unknown event kind",
            detail=f"{_describe(kind)} is not one of {sorted(EVENT_KINDS)}",
        )
    if kind == COMMIT_RANGE_KIND:
        if key != COMMIT_RANGE_KEY:
            raise ContractError(
                f"{field} is not the canonical commit-range identity",
                detail=(
                    f"expected {COMMIT_RANGE_KIND}:{COMMIT_RANGE_KEY} and got {_describe(value)}; "
                    "from_sha/to_sha already bind the range, so the frozen fixture's event key is "
                    "the only canonical one"
                ),
            )
        return kind, key
    if kind == RELEASE_KIND:
        if _RELEASE_KEY_RE.fullmatch(key) is None:
            raise ContractError(
                f"{field} must be 'release:<release id>@<immutable instant>'",
                detail=(
                    f"got {_describe(value)}; a release event key carries the release id and the "
                    "timestamp that makes the event immutable "
                    "(for example release:123@2024-01-01T00:00:00Z)"
                ),
            )
        return kind, key
    if kind == SECURITY_KIND:
        if _SECURITY_KEY_RE.fullmatch(key) is None:
            raise ContractError(
                f"{field} must be 'security:<GHSA>@<updated_at>'",
                detail=(
                    f"got {_describe(value)}; expected security:GHSA-xxxx-xxxx-xxxx@2024-01-01T00:00:00Z"
                ),
            )
        return kind, key
    if _SHA_RE.fullmatch(key) is None:
        raise ContractError(f"{field} must be 'history-reset:<40-hex sha>'", detail=f"got {_describe(value)}")
    return kind, key


# --------------------------------------------------------------------------
# derived values
# --------------------------------------------------------------------------
def point_event_anchor(event_kind: str, event_key: str) -> str:
    """A deterministic 40-hex anchor for an event that has no commit range.

    The contract requires every task's ``to_sha`` to be a 40-hex string, but a
    release, advisory or history reset has no range to anchor, and an observed
    ref head changes between scans.  Using an observed head would mint a new
    ``task_id`` for the same event (U04 review F1), so the anchor is derived from
    the canonical event id instead and the identity becomes a pure function of
    the event payload.

    This is **not** a task identity hash (those come from
    ``contracts.compute_task_id``) and **not** a commit: consumers must never
    resolve, fetch or display it as history.
    """
    if event_kind not in POINT_EVENT_KINDS:
        raise ConfigError(
            f"{_describe(event_kind)} is not a point event kind",
            detail=f"point event kinds: {', '.join(sorted(POINT_EVENT_KINDS))}",
        )
    if not isinstance(event_key, str) or not event_key:
        raise ConfigError("event_key must be a non-empty string")
    digest = hashlib.sha256(dumps_canonical([event_kind, event_key]).encode("ascii")).hexdigest()
    return digest[:40]


def event_url(
    repository: str,
    *,
    event_kind: str,
    event_key: str,
    from_sha: str | None,
    to_sha: str,
) -> str:
    """The display-only GitHub link for an upstream event, on the fixed host.

    Every component must already be validated; nothing user-supplied (a query
    string, a foreign host) can reach the URL.  A commit range gets a compare
    link, a release the release list, an advisory its GHSA page and a history
    reset the reset commit.  Point-event anchors are synthetic, so they are
    never used as fetchable commit links.
    """
    base = f"{GITHUB_HOST}/{repository}"
    if event_kind == COMMIT_RANGE_KIND:
        if from_sha is None:
            return f"{base}/commit/{to_sha}"
        return f"{base}/compare/{from_sha}...{to_sha}"
    if event_kind == HISTORY_RESET_KIND:
        return f"{base}/commit/{event_key}"
    if event_kind == SECURITY_KIND:
        return f"{base}/security/advisories/{event_key.split('@', 1)[0]}"
    if event_kind == RELEASE_KIND:
        return f"{base}/releases"
    raise ConfigError(f"{_describe(event_kind)} has no derived display link")


def maintainer_task_id(*, target_repo: str, maintainer_key: str) -> str:
    """The stable id of a manually created task, via the contract authority.

    The scheme itself lives in :func:`contracts.compute_maintainer_task_id` (the
    single identity authority); this wrapper only validates the inputs first.
    A maintainer task has no upstream components at all, so PROTOCOL.md allows
    an independent UUID or a stable hash of the issue number; that id can never
    be substituted for an upstream identity.
    """
    repository = _check_repository(target_repo, "repository")
    key = _check_text(maintainer_key, "maintainer_key", max_length=MAX_MAINTAINER_KEY_LENGTH)
    return compute_maintainer_task_id(target_repo=repository, maintainer_key=key)


# --------------------------------------------------------------------------
# priority hint
# --------------------------------------------------------------------------
_BASE_PRIORITY_SCORE = {
    SECURITY_KIND: 1,
    HISTORY_RESET_KIND: 1,
    RELEASE_KIND: 2,
    COMMIT_RANGE_KIND: 3,
    MAINTAINER_KIND: 3,
}
_SEVERITY_PRIORITY_SCORE = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_LOW_SIGNAL_CATEGORIES = frozenset({"tests", "docs"})


def priority_hint(
    event_kind: str,
    *,
    classification: Classification | None = None,
    paths: Iterable[str] | None = None,
    severity: str | None = None,
) -> str:
    """Deterministic ``P0..P4`` hint from the event kind, path hints and severity.

    The mapping (documented because it is a stable, reproducible contract of this
    module — never an authorization decision):

    ================ ===== ==================================================
    event kind       base  rationale
    ================ ===== ==================================================
    ``security``     P1    a published advisory needs a human look
    ``history-reset`` P1    the scan is blocked until a human re-baselines it
    ``release``      P2    a release bundles changes, not "live" history
    ``commit-range`` P3    ordinary feed
    ``maintainer``   P3    a manually filed request
    ================ ===== ==================================================

    ``security`` severity (``critical``/``high``/``medium``/``low``) replaces the
    base with P0/P1/P2/P3.  An unknown or absent severity never *lowers* a task
    below its kind base.  Non-security events ignore ``severity``.

    Path classification only nudges: any ``ci`` path (or else any ``deps`` path)
    raises the hint by one rank; a change confined to ``tests``/``docs`` lowers it
    by one.  ``source`` changes and an ``unknown`` group never shift the hint, so
    an unrecognised path can never be silently deprioritised.

    The function reads no labels, authors, issue metadata or environment: it has
    no such inputs.  Identical arguments always return the same priority.
    """
    if not isinstance(event_kind, str) or event_kind not in {*EVENT_KINDS, MAINTAINER_KIND}:
        raise ConfigError(
            f"unknown event kind {_describe(event_kind)}",
            detail=f"expected one of {', '.join(sorted(EVENT_KINDS))}, {MAINTAINER_KIND}",
        )
    if classification is not None and paths is not None:
        raise ConfigError("pass either classification or paths, not both")
    if classification is not None and not isinstance(classification, Classification):
        raise ConfigError("classification must be a history.Classification")
    if paths is not None:
        if isinstance(paths, str):
            raise ConfigError("paths must be an iterable of paths, not a single string")
        classification = classify_paths(paths)
    if severity is not None and not isinstance(severity, str):
        raise ConfigError("severity must be a string when provided")

    score = _BASE_PRIORITY_SCORE[event_kind]
    if event_kind == SECURITY_KIND and severity is not None:
        score = _SEVERITY_PRIORITY_SCORE.get(severity.strip().lower(), score)

    if classification is not None and not classification.is_empty:
        present = {name for name, members in classification.groups if members}
        if "ci" in present or "deps" in present:
            score -= 1
        elif present <= _LOW_SIGNAL_CATEGORIES:
            score += 1
        # ``source`` and ``unknown`` keep the base score: a hint must never hide
        # a change it does not understand.

    return PRIORITIES[max(0, min(len(PRIORITIES) - 1, score))]


def _derive_priority(
    event_kind: str,
    *,
    classification: Classification | None,
    severity: str | None,
) -> str:
    """Internal alias so builder parameters named ``priority_hint`` cannot shadow it."""
    return priority_hint(event_kind, classification=classification, severity=severity)


# --------------------------------------------------------------------------
# payload validation (shared by build, render, parse and JSONL)
# --------------------------------------------------------------------------
def _as_mapping(payload: object, context: str) -> dict[str, Any]:
    """Require a JSON object and normalise the containers jsonschema expects."""
    if not isinstance(payload, Mapping):
        raise ContractError(f"{context} is not a JSON object", detail=f"got {type(payload).__name__}")
    converted = dict(payload)
    for field in ("requirements", "acceptance"):
        if isinstance(converted.get(field), tuple):
            converted[field] = list(converted[field])
    upstream = converted.get("upstream")
    if isinstance(upstream, Mapping):
        normalised = dict(upstream)
        if isinstance(normalised.get("commits"), tuple):
            normalised["commits"] = list(normalised["commits"])
        converted["upstream"] = normalised
    return converted


def _scan_payload_strings(payload: object) -> None:
    """Reject credential-shaped and unencodable strings anywhere in a payload.

    This runs *before* the schema and identity checks, so no jsonschema message,
    pattern error or identity detail can echo a secret (U04 review F4) and no
    lone surrogate can reach the renderer's UTF-8 encode (U04 review F5).  Dict
    keys are scanned as well, but their text is never repeated in an error: a
    hostile key must not become a leak.
    """
    stack: list[tuple[object, str, int]] = [(payload, "payload", 0)]
    while stack:
        node, path, depth = stack.pop()
        if depth > MAX_PAYLOAD_WALK_DEPTH:
            raise ContractError(
                "task payload nests too deeply",
                detail=f"{path} exceeds {MAX_PAYLOAD_WALK_DEPTH} levels",
            )
        if isinstance(node, str):
            _check_no_secrets(node, path)
            _check_no_surrogates(node, path)
            continue
        if isinstance(node, Mapping):
            children: list[tuple[object, str, int]] = []
            for key, value in node.items():
                child_path = f"{path}.<field>"
                if isinstance(key, str):
                    _check_no_secrets(key, "payload key")
                    _check_no_surrogates(key, "payload key")
                    child_path = f"{path}.{key}"
                children.append((value, child_path, depth + 1))
            stack.extend(reversed(children))
            continue
        if isinstance(node, (list, tuple)):
            children = [(value, f"{path}[{index}]", depth + 1) for index, value in enumerate(node)]
            stack.extend(reversed(children))


def _ordered_task(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild a validated payload in the canonical key order (stable bytes)."""
    ordered: dict[str, Any] = {key: payload[key] for key in TASK_KEYS if key in payload}
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        ordered["upstream"] = {key: upstream[key] for key in UPSTREAM_KEYS if key in upstream}
    return ordered


def _check_upstream_values(upstream: Mapping[str, Any]) -> None:
    """Semantic rules of the upstream block, all stricter than shape alone."""
    repository = _check_repository(upstream["repository"], "upstream.repository")
    _check_ref(upstream["ref"], "upstream.ref")
    from_sha = _check_sha_optional(upstream["from_sha"], "upstream.from_sha")
    to_sha = _check_sha(upstream["to_sha"], "upstream.to_sha")
    commits = _check_commits(upstream["commits"])
    kind, key = _check_event_id(upstream["event_id"])

    expected_url = event_url(repository, event_kind=kind, event_key=key, from_sha=from_sha, to_sha=to_sha)
    if upstream["compare_url"] != expected_url:
        raise ContractError(
            "upstream.compare_url must be the derived GitHub link",
            detail=f"expected {expected_url!r}, got {_describe(upstream['compare_url'])}",
        )

    if kind == COMMIT_RANGE_KIND:
        if not commits:
            raise ContractError(
                "commit-range task must list the commits it covers",
                detail="upstream.commits is empty",
            )
        if from_sha == to_sha:
            raise ContractError(
                "commit-range task has an empty range",
                detail=f"upstream.from_sha equals upstream.to_sha ({to_sha})",
            )
        if from_sha is not None and from_sha in commits:
            raise ContractError(
                "commit-range task lists its baseline as a covered commit",
                detail=f"upstream.commits contains upstream.from_sha {from_sha}",
            )
        if commits[-1] != to_sha:
            raise ContractError(
                "commit-range task does not end at its head",
                detail=f"upstream.commits[-1] is {commits[-1]!r}, upstream.to_sha is {to_sha!r}",
            )
        return

    # Point events: the identity is a pure function of the event id (U04 F1).
    if from_sha is not None:
        raise ContractError(
            "point event must not carry a baseline",
            detail="upstream.from_sha must be null for release/security/history-reset events",
        )
    expected_anchor = point_event_anchor(kind, key)
    if to_sha != expected_anchor:
        raise ContractError(
            "point event anchor is not the derived identity anchor",
            detail=(
                f"expected {expected_anchor}, got {to_sha}; a point event has no range, so its "
                "anchor must be derived from the event id rather than observed"
            ),
        )
    if commits:
        raise ContractError(
            f"{kind} event must not carry a commit range",
            detail="upstream.commits must be empty for release/security/history-reset events",
        )


def _check_task_semantics(payload: Mapping[str, Any]) -> None:
    """Source/type/event coherence, upstream values, and the derived display link."""
    _check_repository(payload["repository"], "repository")
    source = payload["source"]
    task_type = payload["type"]
    upstream = payload.get("upstream")
    if source == SOURCE_UPSTREAM:
        if not isinstance(upstream, Mapping):
            raise ContractError("upstream-sync task requires an upstream block", detail="upstream is missing")
        kind, _ = _check_event_id(upstream["event_id"])
        expected_type = EVENT_TASK_TYPE[kind]
        if task_type != expected_type:
            raise ContractError(
                "task type does not match its event kind",
                detail=f"type {task_type!r} for event kind {kind!r}; expected {expected_type!r}",
            )
        _check_upstream_values(upstream)
        return

    if upstream is not None:
        raise ContractError("maintainer task must not carry an upstream block", detail="upstream is present")
    if task_type not in MAINTAINER_TYPES:
        raise ContractError(
            "maintainer task type must be one of " + ", ".join(sorted(MAINTAINER_TYPES)),
            detail=f"got {task_type!r}",
        )


def _check_text_policy(payload: Mapping[str, Any]) -> None:
    """Re-run the display/redaction policy over an already schema-valid payload."""
    _check_text(payload["title"], "title", max_length=MAX_TITLE_LENGTH)
    for field in ("requirements", "acceptance"):
        items = payload[field]
        if not isinstance(items, list):  # pragma: no cover - schema guarantees this
            raise ContractError(f"{field} must be an array of strings")
        for index, item in enumerate(items):
            _check_text(item, f"{field}[{index}]", max_length=MAX_TEXT_ITEM_LENGTH)
    upstream = payload.get("upstream")
    if isinstance(upstream, Mapping):
        _check_ref(upstream["ref"], "upstream.ref")


def _check_payload_size(payload: Mapping[str, Any]) -> None:
    size = len(dumps_canonical(payload))
    if size > MAX_ISSUE_BODY_BYTES:
        raise ContractError(
            "task payload exceeds the issue-body size limit",
            detail=f"canonical JSON is {size} bytes, over the {MAX_ISSUE_BODY_BYTES}-byte parser limit",
        )


def _pinned_maintainer_identity(
    payload: Mapping[str, Any],
    maintainer_key: str | None,
    expected_task_id: str | None,
) -> bool:
    """Whether a maintainer id is pinned to a trusted ledger value.

    A maintainer id cannot be recomputed from the payload (the schema has no
    field for the key).  It can still be verified against a trusted value: the
    ledger/issue record knows both the id and the key.  With ``maintainer_key``
    the authority recomputes it; with only ``expected_task_id`` the payload id
    must equal that pinned value and no computation is needed.
    """
    return (
        maintainer_key is None
        and expected_task_id is not None
        and payload.get("source") == SOURCE_MAINTAINER
        and payload.get("task_id") == expected_task_id
    )


def _validate_task(
    payload: object,
    *,
    context: str = "task payload",
    expected_repository: str | None = None,
    maintainer_key: str | None = None,
    expected_task_id: str | None = None,
) -> dict[str, Any]:
    """Validate shape, identity and policy; return the canonical-order payload.

    The order is: trusted arguments, string policy, schema version, schema,
    identity (or a pinned ledger id), semantic coherence, display policy,
    expected target, size.  Each failure names the offending field.

    ``expected_repository``, ``maintainer_key`` and ``expected_task_id`` are the
    explicit *trusted* inputs.  They are optional only because a caller that
    does not ask for that check has already made the matching trust decision
    (for example build_task just computed the id); a maintainer payload always
    fails closed unless one of ``maintainer_key``/``expected_task_id`` pins it.
    """
    if expected_repository is not None:
        _check_repository(expected_repository, "expected_repository")
    if expected_task_id is not None and (
        not isinstance(expected_task_id, str) or _TASK_ID_RE.fullmatch(expected_task_id) is None
    ):
        raise ContractError(
            "expected_task_id must be a contract task id",
            detail=f"got {_describe(expected_task_id)}",
        )
    if maintainer_key is not None:
        _check_text(maintainer_key, "maintainer_key", max_length=MAX_MAINTAINER_KEY_LENGTH)
    converted = _as_mapping(payload, context)
    _scan_payload_strings(converted)
    version = converted.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ContractError(
            f"{context} has an unsupported schema_version",
            detail=f"expected {SCHEMA_VERSION!r}, found {_describe(version)}",
        )
    try:
        validate(converted, "task")
    except ContractError as exc:
        raise _redacted_error(exc) from exc
    if expected_task_id is not None and converted["task_id"] != expected_task_id:
        raise ContractError(
            "task_id does not match the expected ledger id",
            detail=(f"claimed {_describe(converted['task_id'])}, expected {_describe(expected_task_id)}"),
        )
    if not _pinned_maintainer_identity(converted, maintainer_key, expected_task_id):
        try:
            verify_task_identity(converted, maintainer_key=maintainer_key)
        except ContractError as exc:
            raise _redacted_error(exc) from exc
    ordered = _ordered_task(converted)
    _check_task_semantics(ordered)
    _check_text_policy(ordered)
    if expected_repository is not None and ordered["repository"] != expected_repository:
        raise ContractError(
            "task repository does not match the expected target",
            detail=(
                f"envelope repository {_describe(ordered['repository'])}, "
                f"expected {_describe(expected_repository)}"
            ),
        )
    _check_payload_size(ordered)
    return ordered


# --------------------------------------------------------------------------
# building
# --------------------------------------------------------------------------
def _coerce_upstream(upstream: UpstreamEvent | Mapping[str, Any]) -> tuple[UpstreamEvent, Any]:
    """Accept the frozen fixture's upstream mapping verbatim, minus compare_url trust."""
    if isinstance(upstream, UpstreamEvent):
        return upstream, None
    if not isinstance(upstream, Mapping):
        raise ContractError(
            "upstream must be an UpstreamEvent or a mapping", detail=f"got {type(upstream).__name__}"
        )
    unknown = sorted(set(upstream) - _UPSTREAM_MAPPING_KEYS)
    if unknown:
        raise ContractError("upstream block contains unknown field(s)", detail=_redact(", ".join(unknown)))
    missing = [key for key in _UPSTREAM_REQUIRED_KEYS if key not in upstream]
    if missing:
        raise ContractError("upstream block is missing required field(s)", detail=", ".join(missing))
    event = UpstreamEvent(
        repository=upstream["repository"],
        ref=upstream["ref"],
        to_sha=upstream.get("to_sha"),
        event_id=upstream["event_id"],
        from_sha=upstream.get("from_sha"),
        commits=upstream.get("commits", ()),
    )
    return event, upstream.get("compare_url")


def _build_upstream_payload(event: UpstreamEvent, given_compare_url: Any) -> dict[str, Any]:
    """Validate the event and derive its upstream block (display link included)."""
    repository = _check_repository(event.repository, "upstream.repository")
    ref = _check_ref(event.ref, "upstream.ref")
    kind, key = _check_event_id(event.event_id)
    commits = _check_commits(event.commits)

    if kind == COMMIT_RANGE_KIND:
        from_sha = _check_sha_optional(event.from_sha, "upstream.from_sha")
        to_sha = _check_sha(event.to_sha, "upstream.to_sha")
    else:
        if event.from_sha is not None:
            raise ContractError(
                "point event must not carry a baseline",
                detail="pass from_sha=None; the identity comes from the event id",
            )
        from_sha = None
        to_sha = point_event_anchor(kind, key)
        if event.to_sha is not None and _check_sha(event.to_sha, "upstream.to_sha") != to_sha:
            raise ContractError(
                "point event anchor must be the derived identity anchor",
                detail=(
                    f"leave upstream.to_sha unset (or pass the derived {to_sha}); an observed "
                    "anchor would give the same event a second task_id"
                ),
            )

    derived_url = event_url(repository, event_kind=kind, event_key=key, from_sha=from_sha, to_sha=to_sha)
    if given_compare_url is not None and (
        not isinstance(given_compare_url, str) or given_compare_url != derived_url
    ):
        raise ContractError(
            "upstream.compare_url must not be supplied",
            detail=(f"only the derived link {derived_url!r} is accepted; got {_describe(given_compare_url)}"),
        )
    return {
        "repository": repository,
        "ref": ref,
        "from_sha": from_sha,
        "to_sha": to_sha,
        "event_id": event.event_id,
        "commits": list(commits),
        "compare_url": derived_url,
    }


def build_task(
    *,
    source: str,
    target_repo: str,
    type: str,
    priority_hint: str,
    title: str,
    requirements: Sequence[str],
    acceptance: Sequence[str],
    upstream: UpstreamEvent | Mapping[str, Any] | None = None,
    maintainer_key: str | None = None,
) -> dict[str, Any]:
    """Build one contract task, validated and ready to publish.

    ``source="upstream-sync"`` requires an ``upstream`` event whose ``event_id``
    is canonical, and the task ``type`` must be the one implied by the event
    kind (``upstream.port`` for commit ranges and releases,
    ``upstream.security`` for advisories, ``upstream.history-reset`` for resets).
    A commit-range event must carry its real ``to_sha``; a point event must leave
    it unset so the identity anchor is derived from the event id (U04 review F1).
    ``source="maintainer"`` requires ``maintainer_key`` (a stable external
    identifier such as ``"issue:123"``), carries no upstream block, and takes a
    ``type`` from ``feature``/``bug``/``docs``/``test``/``dependency``.

    Every schema limit is checked first, so an error names the field, then the
    payload is validated against the frozen schema, its identity is recomputed by
    :mod:`upstream_sync.contracts`, and the rendered body is proved to fit the
    64 KiB parser limit.  The returned dict is in canonical key order, so
    ``dumps_canonical`` is byte-stable for identical inputs.
    """
    source = _check_choice(source, "source", SOURCES)
    if source == SOURCE_UPSTREAM:
        task_type = _check_choice(type, "type", sorted(UPSTREAM_TYPES))
    else:
        task_type = _check_choice(type, "type", sorted(MAINTAINER_TYPES))
    priority = _check_choice(priority_hint, "priority_hint", PRIORITIES)
    title_text = _check_text(title, "title", max_length=MAX_TITLE_LENGTH)
    requirement_items = _check_text_items(requirements, "requirements")
    acceptance_items = _check_text_items(acceptance, "acceptance")
    target = _check_repository(target_repo, "repository")

    payload: dict[str, Any]
    if source == SOURCE_UPSTREAM:
        if maintainer_key is not None:
            raise ContractError(
                "upstream-sync task must not carry maintainer_key",
                detail="maintainer_key is only for maintainer tasks",
            )
        if upstream is None:
            raise ContractError(
                "upstream-sync task requires an upstream block",
                detail="pass UpstreamEvent(...) or a mapping with repository/ref/event_id",
            )
        event, given_compare_url = _coerce_upstream(upstream)
        kind, key = _check_event_id(event.event_id)
        expected_type = EVENT_TASK_TYPE[kind]
        if task_type != expected_type:
            raise ContractError(
                "task type does not match its event kind",
                detail=f"type {task_type!r} for event kind {kind!r}; expected {expected_type!r}",
            )
        upstream_payload = _build_upstream_payload(event, given_compare_url)
        task_id = compute_task_id(
            source=source,
            target_repo=target,
            upstream_repo=upstream_payload["repository"],
            ref=upstream_payload["ref"],
            from_sha=upstream_payload["from_sha"],
            to_sha=upstream_payload["to_sha"],
            event_kind=kind,
            event_key=key,
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "source": source,
            "type": task_type,
            "repository": target,
            "priority_hint": priority,
            "title": title_text,
            "requirements": list(requirement_items),
            "acceptance": list(acceptance_items),
            "upstream": upstream_payload,
        }
        validated = _validate_task(payload, context="built task")
    else:
        if upstream is not None:
            raise ContractError(
                "maintainer task must not carry an upstream block",
                detail="upstream is only for upstream-sync tasks",
            )
        if maintainer_key is None:
            raise ContractError(
                "maintainer task requires maintainer_key",
                detail="use a stable identifier such as 'issue:123' so repeats get the same task_id",
            )
        task_id = maintainer_task_id(target_repo=target, maintainer_key=maintainer_key)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "source": source,
            "type": task_type,
            "repository": target,
            "priority_hint": priority,
            "title": title_text,
            "requirements": list(requirement_items),
            "acceptance": list(acceptance_items),
        }
        # ``maintainer_key`` is the trusted input that lets the authority verify
        # the id it just computed; without it verify_task_identity fails closed.
        validated = _validate_task(payload, context="built task", maintainer_key=maintainer_key)
    _render_issue_body_checked(validated)  # every returned task is publishable and re-parseable
    return validated


def task_from_fragment(
    fragment: RangeFragment,
    *,
    target_repo: str,
    repository: str,
    ref: str,
    title: str,
    requirements: Sequence[str],
    acceptance: Sequence[str],
    priority_hint: str | None = None,
    classification: Classification | None = None,
    severity: str | None = None,
    event_discriminator: str | None = None,
) -> dict[str, Any]:
    """Build a task from one ``history.RangeFragment`` (U03) event.

    A ``commit-range`` fragment becomes ``commit-range:range`` and keeps its real
    range shas.  A release or security fragment is a *point* event: its
    ``to_sha`` is the derived :func:`point_event_anchor`, so repeated scans give
    one identity regardless of how the ref moved (U04 review F1).  Event
    fragments must not carry commits or a baseline.

    ``history.plan_events`` records only the raw release id, and a release event
    key must carry its immutability discriminator (``release:<id>@<instant>``,
    mirroring ``security:<GHSA>@<updated_at>``).  Pass the release's immutable
    timestamp as ``event_discriminator`` (for example ``ReleaseInfo.published_at``
    or the API's ``updated_at``); a security fragment from U03 already embeds its
    timestamp, and supplying the argument again is refused rather than guessed.

    ``priority_hint`` defaults to :func:`priority_hint` for the event kind; pass
    ``classification`` (from ``history.classify_paths``) to let path hints nudge
    it.  ``priority_hint`` is never taken from issue labels or authors.
    """
    if not isinstance(fragment, RangeFragment):
        raise ConfigError("fragment must be a history.RangeFragment")
    kind = fragment.event_kind
    commits: tuple[str, ...] = ()
    to_sha: str | None = None
    if kind == COMMIT_RANGE_KIND:
        if event_discriminator is not None:
            raise ConfigError("event_discriminator only applies to release/security fragments")
        commits = tuple(fragment.commits)
        if not commits:
            raise ContractError(
                "commit-range fragment carries no commits",
                detail="history.plan_fragments never emits an empty range",
            )
        if fragment.head_sha != commits[-1]:
            raise ContractError(
                "commit-range fragment head does not match its last commit",
                detail=f"head {fragment.head_sha!r}, last commit {commits[-1]!r}",
            )
        event_id = f"{COMMIT_RANGE_KIND}:{COMMIT_RANGE_KEY}"
        task_type = EVENT_TASK_TYPE[COMMIT_RANGE_KIND]
        from_sha, to_sha = fragment.base_sha, fragment.head_sha
    elif kind in {RELEASE_KIND, SECURITY_KIND}:
        if fragment.commits:
            raise ContractError(
                f"{kind} fragment must not carry a commit range",
                detail="events are points; keep the commits on the commit-range fragment",
            )
        if fragment.base_sha is not None:
            raise ContractError(
                f"{kind} fragment must not carry a baseline",
                detail="a point event has no range; the identity comes from the event id",
            )
        if fragment.event_key is None:
            raise ConfigError(f"{kind} fragment has no event_key")
        event_key = fragment.event_key
        if "@" in event_key:
            if event_discriminator is not None:
                raise ConfigError(
                    f"{kind} fragment already carries its immutable timestamp",
                    detail="do not pass event_discriminator as well",
                )
        else:
            if event_discriminator is None:
                raise ContractError(
                    f"{kind} event needs its immutable timestamp",
                    detail=(
                        "history.plan_events records only the raw id; pass event_discriminator="
                        "the event's updated_at/published_at (canonical ISO-8601 UTC) so the "
                        "event key is stable and cannot be confused with an edited event"
                    ),
                )
            event_key = f"{event_key}@{_check_instant(event_discriminator, 'event_discriminator')}"
        event_id = f"{kind}:{event_key}"
        from_sha = None
        task_type = EVENT_TASK_TYPE[kind]
    else:
        raise ConfigError(
            f"unsupported fragment event kind {kind!r}",
            detail="use task_from_anomaly for history-reset events",
        )

    hint = (
        priority_hint
        if priority_hint is not None
        else _derive_priority(kind, classification=classification, severity=severity)
    )
    return build_task(
        source=SOURCE_UPSTREAM,
        target_repo=target_repo,
        type=task_type,
        priority_hint=hint,
        title=title,
        requirements=requirements,
        acceptance=acceptance,
        upstream=UpstreamEvent(
            repository=repository,
            ref=ref,
            event_id=event_id,
            to_sha=to_sha,
            from_sha=from_sha,
            commits=commits,
        ),
    )


def task_from_anomaly(
    anomaly: Anomaly,
    *,
    target_repo: str,
    repository: str,
    title: str,
    requirements: Sequence[str],
    acceptance: Sequence[str],
    priority_hint: str | None = None,
    ref: str | None = None,
    classification: Classification | None = None,
    severity: str | None = None,
) -> dict[str, Any]:
    """Build a ``history-reset`` task from a ``history.Anomaly`` (U03) event.

    Only ``needs_history_reset`` anomalies (``force-push``, ``history-reset``,
    ``tag-move``, ``ref-deleted``) identify an event; asking for a task for a
    quiet or merely fast-forwarding ref is a caller error and raises
    :class:`~upstream_sync.errors.ConfigError`.  The identity is
    ``history-reset:<new sha>`` — the sha that must be re-baselined — or the last
    known sha for a deleted ref.  That sha lives in the event id, and the payload
    anchor is the derived :func:`point_event_anchor`: the previous head is
    ledger context, so observing the same rewrite from a different baseline does
    not mint a second identity (U04 review F1).  Every rewrite needs a human
    decision, so the hint is P1 unless path hints say otherwise.
    """
    if not isinstance(anomaly, Anomaly):
        raise ConfigError("anomaly must be a history.Anomaly")
    if not anomaly.needs_history_reset:
        raise ConfigError(
            f"{anomaly.kind} anomaly does not require a history-reset task",
            detail="only force-push, history-reset, tag-move and ref-deleted events create one",
        )
    event_id = anomaly.history_reset_key
    if event_id is None:  # pragma: no cover - needs_history_reset implies a key
        raise ConfigError("anomaly has no history-reset event key")
    if anomaly.current_sha is None and anomaly.previous_sha is None:
        raise ContractError(
            "history-reset anomaly has no commit SHA",
            detail="both previous_sha and current_sha are null, so nothing can anchor the task",
        )
    ref_value = ref if ref is not None else anomaly.ref_name
    if not ref_value:
        raise ContractError(
            "history-reset task needs a ref",
            detail="the anomaly recorded no ref_name; pass ref='refs/heads/<name>'",
        )
    hint = (
        priority_hint
        if priority_hint is not None
        else _derive_priority(HISTORY_RESET_KIND, classification=classification, severity=severity)
    )
    return build_task(
        source=SOURCE_UPSTREAM,
        target_repo=target_repo,
        type=UPSTREAM_HISTORY_RESET_TYPE,
        priority_hint=hint,
        title=title,
        requirements=requirements,
        acceptance=acceptance,
        upstream=UpstreamEvent(
            repository=repository,
            ref=ref_value,
            event_id=event_id,
            to_sha=None,
            from_sha=None,
            commits=(),
        ),
    )


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
def _render_range(upstream: Mapping[str, Any]) -> str:
    to_sha = upstream["to_sha"]
    from_sha = upstream["from_sha"]
    if from_sha is None:
        return f"(no baseline) -> `{to_sha}`"
    return f"`{from_sha}` -> `{to_sha}`"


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
    requirement_lines = [f"{index}. {text}" for index, text in enumerate(payload["requirements"], start=1)]
    lines += requirement_lines or ["- (none)"]
    lines += ["", "### Acceptance", ""]
    acceptance_lines = [f"{index}. {text}" for index, text in enumerate(payload["acceptance"], start=1)]
    lines += acceptance_lines or ["- (none)"]
    lines += [
        "",
        "This summary is display only. The fenced JSON envelope above is the only machine-readable",
        "content; nothing here grants authorization, selects a target, names a secret, or accepts a",
        "merge.",
    ]
    return "\n".join(lines) + "\n"


def _render_body(payload: Mapping[str, Any]) -> str:
    canonical = dumps_canonical(payload)
    if "\n" in canonical or "\r" in canonical:  # pragma: no cover - ensure_ascii escapes control chars
        raise ContractError(
            "canonical task JSON must stay on one line",
            detail="a task field contained a raw line break",
        )
    summary = _render_summary(payload)
    return f"{ENVELOPE_MARKER}\n{FENCE_OPEN}\n{canonical}\n{FENCE_CLOSE}\n{ENVELOPE_END_MARKER}\n\n{summary}"


def _render_issue_body_checked(payload: Mapping[str, Any]) -> str:
    body = _render_body(payload)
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
            detail=(
                f"{size} bytes, over the {MAX_ISSUE_BODY_BYTES}-byte limit; "
                "shorten requirements/acceptance or the title"
            ),
        )
    return body


def render_issue_body(task: Mapping[str, Any], *, maintainer_key: str | None = None) -> str:
    """Render the issue envelope plus a redacted, display-only human summary.

    The body is exactly one ``<!-- issue-task:v1 -->`` marker, one fenced
    ``json`` block holding the canonical task object, one ``<!-- /issue-task -->``
    marker, and then prose.  Rendering is deterministic: identical tasks render
    to identical bytes regardless of the input dict's key order.  A task whose
    body would exceed the 64 KiB parser limit is refused, so anything this
    function returns is re-parseable by :func:`parse_issue_body`.

    A maintainer task needs its trusted ``maintainer_key``: the contract cannot
    carry it, and the id must be verified before publishing.
    """
    payload = _validate_task(task, maintainer_key=maintainer_key)
    return _render_issue_body_checked(payload)


# --------------------------------------------------------------------------
# parsing (the body is hostile input)
# --------------------------------------------------------------------------
def _body_bytes(text: object, *, what: str) -> bytes:
    if isinstance(text, str):
        try:
            return text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ContractError(f"{what} is not encodable as UTF-8", detail=str(exc)) from exc
    if isinstance(text, (bytes, bytearray, memoryview)):
        return bytes(text)
    raise ContractError(f"{what} must be text or bytes", detail=f"got {type(text).__name__}")


def _check_json_nesting(text: str) -> None:
    """Reject a JSON text nested deeper than a task payload can ever be.

    A tiny scanner rather than a second parser: it only tracks brackets outside
    strings.  It keeps hostile deep nesting inside the ContractError taxonomy
    instead of letting the decoder raise ``RecursionError`` (U04 review F3).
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
                    "JSON block nests too deeply",
                    detail=(
                        f"more than {MAX_JSON_NESTING} levels; a task payload nests at most 4, "
                        "so a deeper document is hostile"
                    ),
                )
        elif character in "}]":
            depth -= 1
    # Unbalanced or otherwise malformed JSON is reported by loads_strict.


def _loads_task_json(text: str, *, context: str) -> Any:
    """Decode a task JSON document, keeping every failure inside the taxonomy."""
    _check_json_nesting(text)
    try:
        return loads_strict(text, max_bytes=MAX_ISSUE_BODY_BYTES)
    except ContractError as exc:
        raise _redacted_error(exc) from exc
    except (RecursionError, MemoryError, ValueError) as exc:
        # Belt and braces: the depth scan above should have caught nesting, but
        # a decoder failure must never escape as an untyped crash.
        raise ContractError(
            f"{context} could not be decoded safely",
            detail=f"the JSON decoder raised {type(exc).__name__}; the payload is rejected",
        ) from exc


def parse_issue_body(
    text: str | bytes | bytearray,
    *,
    expected_repository: str | None = None,
    maintainer_key: str | None = None,
    expected_task_id: str | None = None,
) -> dict[str, Any]:
    """Parse an issue body and return the validated task, or raise.

    The body is untrusted data.  Only a single fenced ``json`` block inside a
    single envelope is read; everything else is inert.  Rejected: bodies over
    64 KiB, missing or duplicated markers, any content other than the one block
    inside the envelope, empty blocks, duplicate JSON keys, NaN/Infinity,
    over-deep JSON, lone surrogates, credential-shaped strings, unknown
    ``schema_version``, schema violations, identity mismatches, payloads that
    this module could not have rendered, and (when ``expected_repository`` is
    given) a task for a different target.  Nothing from the body is ever
    executed, evaluated or treated as an instruction.

    Trusted inputs are explicit: ``expected_repository`` enforces the target
    allowlist, ``expected_task_id`` pins the id to the ledger/issue record, and
    ``maintainer_key`` lets the authority verify a maintainer task.  A maintainer
    payload without either trusted id input fails closed, because its id cannot
    be recomputed from the body.
    """
    raw = _body_bytes(text, what="issue body")
    if len(raw) > MAX_ISSUE_BODY_BYTES:
        raise ContractError(
            "issue body exceeds the 64 KiB parser limit",
            detail=f"{len(raw)} bytes > {MAX_ISSUE_BODY_BYTES} bytes",
        )
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError("issue body is not valid UTF-8", detail=str(exc)) from exc
    body = decoded.replace("\r\n", "\n")  # CRLF is a transport artefact, not content

    start_count = body.count(ENVELOPE_MARKER)
    end_count = body.count(ENVELOPE_END_MARKER)
    if start_count == 0 or end_count == 0:
        raise ContractError(
            "issue task envelope marker is missing",
            detail=f"expected exactly one {ENVELOPE_MARKER!r} and one {ENVELOPE_END_MARKER!r}",
        )
    if start_count > 1 or end_count > 1:
        raise ContractError(
            "multiple issue-task envelopes rejected",
            detail=f"found {start_count} opening marker(s) and {end_count} closing marker(s)",
        )
    start = body.index(ENVELOPE_MARKER) + len(ENVELOPE_MARKER)
    end = body.index(ENVELOPE_END_MARKER)
    if end < start:
        raise ContractError(
            "malformed issue-task envelope", detail="the closing marker precedes the opening marker"
        )
    match = _ENVELOPE_BODY_RE.match(body[start:end])
    if match is None:
        raise ContractError(
            "malformed issue-task envelope",
            detail=(
                "the opening marker must be followed by exactly one fenced json block and then "
                "the closing marker"
            ),
        )
    json_text = match.group("json")
    if FENCE_CLOSE in json_text:
        # The non-greedy fence match would otherwise swallow a second fenced
        # block and fail later as "malformed JSON"; name the real defect.
        raise ContractError(
            "malformed issue-task envelope",
            detail="the envelope must contain exactly one fenced block; the JSON text has its own fence",
        )
    if not json_text.strip():
        raise ContractError("issue-task envelope has an empty JSON block")
    payload = _loads_task_json(json_text, context="issue-task envelope")
    return _validate_task(
        payload,
        context="issue-task envelope",
        expected_repository=expected_repository,
        maintainer_key=maintainer_key,
        expected_task_id=expected_task_id,
    )


# --------------------------------------------------------------------------
# JSONL projections
# --------------------------------------------------------------------------
def _resolve_maintainer_keys(maintainer_keys: Mapping[str, str] | None) -> dict[str, str]:
    if maintainer_keys is None:
        return {}
    if not isinstance(maintainer_keys, Mapping):
        raise ContractError(
            "maintainer_keys must map task ids to maintainer keys",
            detail=f"got {type(maintainer_keys).__name__}",
        )
    resolved: dict[str, str] = {}
    for task_id, key in maintainer_keys.items():
        if not isinstance(task_id, str) or not isinstance(key, str):
            raise ContractError("maintainer_keys must map task ids to key strings")
        resolved[task_id] = key
    return resolved


def _claimed_task_id(task: object) -> str | None:
    if isinstance(task, Mapping):
        claimed = task.get("task_id")
        if isinstance(claimed, str):
            return claimed
    return None


def to_jsonl(
    tasks: Iterable[Mapping[str, Any]],
    *,
    maintainer_keys: Mapping[str, str] | None = None,
) -> str:
    """Serialise tasks as one canonical JSON object per line.

    Each task is validated exactly like a published payload (schema, identity,
    redaction policy), must fit the 64 KiB line limit, and must not repeat a
    ``task_id``: a duplicate is an export bug, never something to emit twice.
    ``maintainer_keys`` supplies the trusted key per maintainer task id; without
    it a maintainer task is refused, because its id cannot be recomputed.
    """
    keys = _resolve_maintainer_keys(maintainer_keys)
    lines: list[str] = []
    seen: set[str] = set()
    for index, task in enumerate(tasks):
        payload = _validate_task(
            task,
            context=f"task #{index} in the JSONL export",
            maintainer_key=keys.get(_claimed_task_id(task) or ""),
        )
        task_id = payload["task_id"]
        if task_id in seen:
            raise ContractError("duplicate task_id in the JSONL export", detail=_describe(task_id))
        seen.add(task_id)
        lines.append(dumps_canonical(payload))
    return "".join(f"{line}\n" for line in lines)


def parse_jsonl(
    text: str | bytes | bytearray,
    *,
    maintainer_keys: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Parse a JSONL export strictly: a bad line is an error, never a skip.

    Every line is parsed with :func:`contracts.loads_strict` (so duplicate keys,
    NaN/Infinity, over-deep JSON and oversized lines are rejected), validated
    against the schema, checked for identity, and deduplicated by ``task_id``.
    Only the *empty* string is an empty export: a blank or whitespace-only line
    is an error, because silently dropping it would hide a truncated export.
    ``maintainer_keys`` supplies the trusted key per maintainer task id.
    """
    keys = _resolve_maintainer_keys(maintainer_keys)
    raw = _body_bytes(text, what="JSONL export")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError("JSONL export is not valid UTF-8", detail=str(exc)) from exc
    normalised = decoded.replace("\r\n", "\n")
    if normalised == "":
        return []
    lines = normalised.split("\n")
    if lines[-1] == "":
        lines.pop()  # a single trailing newline terminates the last record
    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            raise ContractError("JSONL export contains a blank line", detail=f"line {number}")
        size = len(line.encode("utf-8"))
        if size > MAX_ISSUE_BODY_BYTES:
            raise ContractError(
                "JSONL line exceeds the 64 KiB parser limit",
                detail=f"line {number}: {size} bytes > {MAX_ISSUE_BODY_BYTES} bytes",
            )
        payload = _loads_task_json(line, context=f"JSONL line {number}")
        validated = _validate_task(
            payload,
            context=f"JSONL line {number}",
            maintainer_key=keys.get(_claimed_task_id(payload) or ""),
        )
        if validated["task_id"] in seen:
            raise ContractError(
                "duplicate task_id in the JSONL export",
                detail=f"line {number}: {_describe(validated['task_id'])}",
            )
        seen.add(validated["task_id"])
        tasks.append(validated)
    return tasks


__all__ = [
    "COMMIT_RANGE_KEY",
    "COMMIT_RANGE_KIND",
    "ENVELOPE_END_MARKER",
    "ENVELOPE_MARKER",
    "EVENT_KINDS",
    "EVENT_TASK_TYPE",
    "GITHUB_HOST",
    "HISTORY_RESET_KIND",
    "MAINTAINER_KIND",
    "MAINTAINER_TYPES",
    "MAX_COMMITS",
    "MAX_EVENT_ID_LENGTH",
    "MAX_JSON_NESTING",
    "MAX_PAYLOAD_WALK_DEPTH",
    "MAX_TEXT_ITEMS",
    "MAX_TEXT_ITEM_LENGTH",
    "MAX_TITLE_LENGTH",
    "POINT_EVENT_KINDS",
    "PRIORITIES",
    "RELEASE_KIND",
    "SCHEMA_VERSION",
    "SECURITY_KIND",
    "SOURCES",
    "SOURCE_MAINTAINER",
    "SOURCE_UPSTREAM",
    "UPSTREAM_KEYS",
    "UPSTREAM_TYPES",
    "UpstreamEvent",
    "build_task",
    "event_url",
    "maintainer_task_id",
    "parse_issue_body",
    "parse_jsonl",
    "point_event_anchor",
    "priority_hint",
    "render_issue_body",
    "task_from_anomaly",
    "task_from_fragment",
    "to_jsonl",
]

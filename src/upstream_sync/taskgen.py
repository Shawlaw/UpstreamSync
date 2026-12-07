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
Identity comes from ``contracts.compute_task_id``, always
    ``build_task`` splits ``upstream.event_id`` with
    :func:`upstream_sync.contracts.split_event_id` and passes the resulting
    ``(event_kind, event_key)`` pair to :func:`contracts.compute_task_id`.  The
    hash is never recomputed locally, so the frozen fixture reproduces exactly
    (see ``test_u04_fixture_task_is_reproduced_by_build_task``).

``commit-range`` uses the frozen ``range`` event key
    The frozen fixture and PROTOCOL.md §幂等键 give a commit range the event key
    ``range`` (``commit-range:range``), while ``history.RangeFragment.event_id``
    spells the range into the key (``commit-range:<from>..<to>``).  Both bind the
    same data — ``from_sha``/``to_sha`` are already hash components — but only
    one identity can be canonical, and the frozen example wins.  taskgen
    therefore emits ``commit-range:range``, accepts the same value on input, and
    rejects any other commit-range key so that a given range has exactly one
    ``task_id``.  The other event keys are spelled by PROTOCOL.md and by
    ``history.plan_events``: ``release:<release id>``,
    ``security:<GHSA>@<updated_at>`` and ``history-reset:<sha>``.

``compare_url`` is derived, never supplied
    The link is always ``https://github.com/<upstream>/compare/<from>...<to>``
    (``https://github.com/<upstream>/commit/<to>`` when there is no baseline),
    built only from validated components on the fixed GitHub host.  A caller may
    pass ``compare_url`` in an ``upstream`` mapping, but only when it is
    byte-identical to the derived value: the field is display-only, never a
    fetch target (PROTOCOL.md: 比较链接仅展示).

The parser is a strict, total inverse of the renderer
    ``parse_issue_body`` enforces the 64 KiB limit, exactly one envelope, a
    single fenced ``json`` block immediately inside it, ``contracts.loads_strict``
    (duplicate keys and NaN/Infinity rejected), the frozen ``schema_version``,
    the schema, and the recomputed identity.  Everything outside the envelope is
    inert display text: it is never parsed, evaluated or trusted.  CRLF line
    endings are normalised because they are a transport artefact, not content.

``expected_repository`` mismatch is a :class:`~upstream_sync.errors.ContractError`
    The body parsed fine but describes a different target, so it is not the
    task we asked for; nothing is executed either way, and a contract violation
    (exit 3) is the honest signal.  ``PolicyError`` (exit 7) is reserved for a
    genuine safety refusal — credential-shaped text — because that content must
    never reach a public issue.

Redaction policy: reject, never sanitise
    A task title, requirement or acceptance item that contains a
    credential-shaped string (GitHub token, fine-grained PAT, PEM private-key
    header, AWS access key, Slack token, URL userinfo, or an assigned
    secret-looking value), an HTML comment, a code fence or a control character
    is refused.  Such text means the scan pipeline already ingested a secret or
    a markup injection; quietly sanitising it would publish a redacted issue and
    hide the incident.  Errors never echo the offending value for secrets.
    The rendered summary repeats only fields of the validated payload, contains
    no environment details, timestamps or hostnames, and says explicitly that it
    is display-only.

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
    release/security/history-reset events, and a commit range whose last commit
    is its head.  A parsed body is therefore exactly a body this module could
    have rendered, so ``parse_issue_body(render_issue_body(task))`` is the
    identity.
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

# --------------------------------------------------------------------------
# patterns
# --------------------------------------------------------------------------
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_RELEASE_ID_RE = re.compile(r"[0-9]+")
#: ``<GHSA>-xxxx-xxxx-xxxx@<ISO-8601 UTC instant>`` (PROTOCOL.md §幂等键).
_SECURITY_KEY_RE = re.compile(
    r"GHSA-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}-[0-9A-Za-z]{4}@[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
)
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
_UPSTREAM_REQUIRED_KEYS = ("repository", "ref", "to_sha", "event_id")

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
    security and history-reset events, which are point events (see
    :func:`build_task`).
    """

    repository: str
    ref: str
    to_sha: str
    event_id: str
    from_sha: str | None = None
    commits: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# small validators (they run before the schema so the error names the field)
# --------------------------------------------------------------------------
def _check_choice(value: object, field: str, allowed: Sequence[str]) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if value not in allowed:
        raise ContractError(f"{field} must be one of {', '.join(allowed)}", detail=f"got {value!r}")
    return value


def _check_repository(value: object, field: str) -> str:
    """Validate a GitHub ``Owner/Name`` full name (the contract's pattern, tightened)."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a string", detail=f"got {type(value).__name__}")
    if len(value) > MAX_REPOSITORY_LENGTH or _REPOSITORY_RE.fullmatch(value) is None:
        raise ContractError(
            f"{field} must be a GitHub repository full name", detail=f"got {value!r}; expected 'Owner/Name'"
        )
    # The contract regex allows '.'/'..' components; GitHub never returns them and
    # path normalisation would make the derived compare link ambiguous.
    if any(component in (".", "..") for component in value.split("/")):
        raise ContractError(f"{field} contains a '.' or '..' path component", detail=value)
    # A credential-shaped name is not a repository; refuse to put it in a payload.
    _check_no_secrets(value, field)
    return value


def _check_sha(value: object, field: str) -> str:
    """Require a full, lower-case, 40-hex commit SHA (never normalise a guess)."""
    if not isinstance(value, str):
        raise ContractError(f"{field} must be a commit SHA", detail=f"got {type(value).__name__}")
    if _SHA_RE.fullmatch(value) is None:
        raise ContractError(f"{field} must be 40 lowercase hex characters", detail=f"got {value!r}")
    return value


def _check_sha_optional(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _check_sha(value, field)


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
            detail=f"got {value!r}; expected refs/heads/<name> or refs/tags/<name>",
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
        raise ContractError(f"{field} is not a valid ref name", detail=f"got {value!r}")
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
    """Validate one display string: length, no control characters, no markup, no secrets."""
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


def _check_no_markup(value: str, field: str) -> None:
    """Reject text that would corrupt the envelope or the Markdown summary."""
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
                f"refusing to publish a {field} that contains a {shape}-shaped string",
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
            f"{field} has an unknown event kind", detail=f"{kind!r} is not one of {sorted(EVENT_KINDS)}"
        )
    if kind == COMMIT_RANGE_KIND:
        if key != COMMIT_RANGE_KEY:
            raise ContractError(
                f"{field} is not the canonical commit-range identity",
                detail=(
                    f"expected {COMMIT_RANGE_KIND}:{COMMIT_RANGE_KEY} and got {value!r}; from_sha/to_sha "
                    "already bind the range, so the frozen fixture's event key is the only canonical one"
                ),
            )
        return kind, key
    if kind == RELEASE_KIND:
        if _RELEASE_ID_RE.fullmatch(key) is None:
            raise ContractError(
                f"{field} must be 'release:<release id>'",
                detail=f"the release id in {value!r} is not numeric",
            )
        return kind, key
    if kind == SECURITY_KIND:
        if _SECURITY_KEY_RE.fullmatch(key) is None:
            raise ContractError(
                f"{field} must be 'security:<GHSA>@<updated_at>'",
                detail=f"{value!r} does not match security:GHSA-xxxx-xxxx-xxxx@2024-01-01T00:00:00Z",
            )
        return kind, key
    if _SHA_RE.fullmatch(key) is None:
        raise ContractError(f"{field} must be 'history-reset:<40-hex sha>'", detail=f"got {value!r}")
    return kind, key


# --------------------------------------------------------------------------
# derived values
# --------------------------------------------------------------------------
def compare_url(repository: str, from_sha: str | None, to_sha: str) -> str:
    """The display-only GitHub link for an upstream event, on the fixed host.

    ``repository`` must already be a validated ``Owner/Name`` and the SHAs must
    be full 40-hex values; nothing user-supplied (a query string, a foreign
    host) can reach the URL.  Without a baseline there is nothing to compare, so
    the link points at the anchored commit instead.
    """
    base = f"{GITHUB_HOST}/{repository}"
    if from_sha is None:
        return f"{base}/commit/{to_sha}"
    return f"{base}/compare/{from_sha}...{to_sha}"


def maintainer_task_id(*, target_repo: str, maintainer_key: str) -> str:
    """A stable id for a manually created task (PROTOCOL.md §幂等键).

    Upstream tasks hash the contract's eight-component array through
    :func:`contracts.compute_task_id`.  A maintainer task has no upstream
    components at all, so PROTOCOL.md allows an independent UUID or a stable
    hash of the issue number; this is the latter: ``sha256`` over the canonical
    ``[source, target_repo, key]`` array.  It is a *different* scheme on a
    different input shape — never a substitute for the upstream identity, and
    ``contracts.verify_task_identity`` deliberately does not recompute it.
    """
    repository = _check_repository(target_repo, "repository")
    key = _check_text(maintainer_key, "maintainer_key", max_length=MAX_MAINTAINER_KEY_LENGTH)
    components = [SOURCE_MAINTAINER, repository, key]
    digest = hashlib.sha256(dumps_canonical(components).encode("ascii")).hexdigest()
    return "task-" + digest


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
            f"unknown event kind {event_kind!r}",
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
    kind, _ = _check_event_id(upstream["event_id"])

    expected_url = compare_url(repository, from_sha, to_sha)
    if upstream["compare_url"] != expected_url:
        raise ContractError(
            "upstream.compare_url must be the derived GitHub link",
            detail=f"expected {expected_url!r}, got {upstream['compare_url']!r}",
        )

    if kind == COMMIT_RANGE_KIND:
        if not commits:
            raise ContractError(
                "commit-range task must list the commits it covers", detail="upstream.commits is empty"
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

    if commits:
        raise ContractError(
            f"{kind} event must not carry a commit range",
            detail="upstream.commits must be empty for release/security/history-reset events",
        )


def _check_task_semantics(payload: Mapping[str, Any]) -> None:
    """Source/type/event coherence, upstream values, and the derived compare link."""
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


def _validate_task(
    payload: object,
    *,
    context: str = "task payload",
    expected_repository: str | None = None,
) -> dict[str, Any]:
    """Validate shape, identity and policy; return the canonical-order payload.

    The order is: schema version, schema, identity, semantic coherence, display
    policy, expected target, size.  Each failure names the offending field.
    """
    if expected_repository is not None:
        _check_repository(expected_repository, "expected_repository")
    converted = _as_mapping(payload, context)
    version = converted.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ContractError(
            f"{context} has an unsupported schema_version",
            detail=f"expected {SCHEMA_VERSION!r}, found {version!r}",
        )
    validate(converted, "task")
    verify_task_identity(converted)
    ordered = _ordered_task(converted)
    _check_task_semantics(ordered)
    _check_text_policy(ordered)
    if expected_repository is not None and ordered["repository"] != expected_repository:
        raise ContractError(
            "task repository does not match the expected target",
            detail=f"envelope repository {ordered['repository']!r}, expected {expected_repository!r}",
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
        raise ContractError("upstream block contains unknown field(s)", detail=", ".join(unknown))
    missing = [key for key in _UPSTREAM_REQUIRED_KEYS if key not in upstream]
    if missing:
        raise ContractError("upstream block is missing required field(s)", detail=", ".join(missing))
    event = UpstreamEvent(
        repository=upstream["repository"],
        ref=upstream["ref"],
        to_sha=upstream["to_sha"],
        event_id=upstream["event_id"],
        from_sha=upstream.get("from_sha"),
        commits=upstream.get("commits", ()),
    )
    return event, upstream.get("compare_url")


def _build_upstream_payload(event: UpstreamEvent, given_compare_url: Any) -> dict[str, Any]:
    """Validate the event and derive its upstream block (compare_url included)."""
    repository = _check_repository(event.repository, "upstream.repository")
    ref = _check_ref(event.ref, "upstream.ref")
    from_sha = _check_sha_optional(event.from_sha, "upstream.from_sha")
    to_sha = _check_sha(event.to_sha, "upstream.to_sha")
    commits = _check_commits(event.commits)
    _check_event_id(event.event_id)

    derived = compare_url(repository, from_sha, to_sha)
    if given_compare_url is not None and (
        not isinstance(given_compare_url, str) or given_compare_url != derived
    ):
        raise ContractError(
            "upstream.compare_url must not be supplied",
            detail=f"only the derived link {derived!r} is accepted; got {given_compare_url!r}",
        )
    return {
        "repository": repository,
        "ref": ref,
        "from_sha": from_sha,
        "to_sha": to_sha,
        "event_id": event.event_id,
        "commits": list(commits),
        "compare_url": derived,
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
                detail="pass UpstreamEvent(...) or a mapping with repository/ref/to_sha/event_id",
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

    validated = _validate_task(payload, context="built task")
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
    anchor_sha: str | None = None,
) -> dict[str, Any]:
    """Build a task from one ``history.RangeFragment`` (U03) event.

    A ``commit-range`` fragment becomes ``commit-range:range``; a release or
    security fragment uses its own ``event_key``, because PROTOCOL.md gives each
    kind its own identity.  A release whose tag no longer resolves, and every
    security advisory, has no commit anchor in ``history`` — the contract still
    requires a 40-hex ``to_sha``, so the caller must supply ``anchor_sha`` (the
    ref head at observation time) and a missing anchor fails closed.  Event
    fragments must not carry commits: they are points, not ranges, and their
    ``base_sha`` (normally ``None``) is kept as the baseline when present.

    ``priority_hint`` defaults to :func:`priority_hint` for the event kind; pass
    ``classification`` (from ``history.classify_paths``) to let path hints nudge
    it.  ``priority_hint`` is never taken from issue labels or authors.
    """
    if not isinstance(fragment, RangeFragment):
        raise ConfigError("fragment must be a history.RangeFragment")
    kind = fragment.event_kind
    commits: tuple[str, ...] = ()
    if kind == COMMIT_RANGE_KIND:
        if anchor_sha is not None:
            raise ConfigError("anchor_sha only applies to release/security fragments")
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
        if fragment.event_key is None:
            raise ConfigError(f"{kind} fragment has no event_key")
        anchor = anchor_sha if anchor_sha is not None else fragment.head_sha
        if not anchor:
            raise ContractError(
                f"{kind} event has no commit anchor",
                detail="the contract requires a 40-hex to_sha; pass anchor_sha from the observed ref head",
            )
        from_sha = _check_sha_optional(fragment.base_sha, "fragment.base_sha")
        to_sha = _check_sha(anchor, "anchor_sha")
        event_id = f"{kind}:{fragment.event_key}"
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
            to_sha=to_sha,
            event_id=event_id,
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
    known sha for a deleted ref, which then becomes the anchor (``to_sha``).
    Every rewrite needs a human decision, so the hint is P1 unless path hints say
    otherwise.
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
    previous, current = anomaly.previous_sha, anomaly.current_sha
    if current is not None:
        from_sha, to_sha = previous, current
    elif previous is not None:
        from_sha, to_sha = None, previous
    else:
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
            to_sha=to_sha,
            event_id=event_id,
            from_sha=from_sha,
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
            f"- **Range**: {_render_range(upstream)}",
            f"- **Commits in range**: {len(upstream['commits'])}",
            f"- **Compare link**: {upstream['compare_url']}",
        ]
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
    size = len(body.encode("utf-8"))
    if size > MAX_ISSUE_BODY_BYTES:
        raise ContractError(
            "rendered issue body exceeds the 64 KiB parser limit",
            detail=(
                f"{size} bytes, over the {MAX_ISSUE_BODY_BYTES}-byte limit; "
                "shorten requirements/acceptance or the title"
            ),
        )
    return body


def render_issue_body(task: Mapping[str, Any]) -> str:
    """Render the issue envelope plus a redacted, display-only human summary.

    The body is exactly one ``<!-- issue-task:v1 -->`` marker, one fenced
    ``json`` block holding the canonical task object, one ``<!-- /issue-task -->``
    marker, and then prose.  Rendering is deterministic: identical tasks render
    to identical bytes regardless of the input dict's key order.  A task whose
    body would exceed the 64 KiB parser limit is refused, so anything this
    function returns is re-parseable by :func:`parse_issue_body`.
    """
    payload = _validate_task(task)
    return _render_issue_body_checked(payload)


# --------------------------------------------------------------------------
# parsing (the body is hostile input)
# --------------------------------------------------------------------------
def _body_bytes(text: object, *, what: str) -> bytes:
    if isinstance(text, str):
        try:
            return text.encode("utf-8")
        except UnicodeEncodeError as exc:  # pragma: no cover - defensive
            raise ContractError(f"{what} is not encodable as UTF-8", detail=str(exc)) from exc
    if isinstance(text, (bytes, bytearray, memoryview)):
        return bytes(text)
    raise ContractError(f"{what} must be text or bytes", detail=f"got {type(text).__name__}")


def parse_issue_body(
    text: str | bytes | bytearray,
    *,
    expected_repository: str | None = None,
) -> dict[str, Any]:
    """Parse an issue body and return the validated task, or raise.

    The body is untrusted data.  Only a single fenced ``json`` block inside a
    single envelope is read; everything else is inert.  Rejected: bodies over
    64 KiB, missing or duplicated markers, any content other than the one block
    inside the envelope, empty blocks, duplicate JSON keys, NaN/Infinity,
    unknown ``schema_version``, schema violations, identity mismatches, payloads
    that this module could not have rendered, and (when ``expected_repository``
    is given) a task for a different target.  Nothing from the body is ever
    executed, evaluated or treated as an instruction.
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
    payload = loads_strict(json_text, max_bytes=MAX_ISSUE_BODY_BYTES)
    return _validate_task(payload, context="issue-task envelope", expected_repository=expected_repository)


# --------------------------------------------------------------------------
# JSONL projections
# --------------------------------------------------------------------------
def to_jsonl(tasks: Iterable[Mapping[str, Any]]) -> str:
    """Serialise tasks as one canonical JSON object per line.

    Each task is validated exactly like a published payload (schema, identity,
    redaction policy), must fit the 64 KiB line limit, and must not repeat a
    ``task_id``: a duplicate is an export bug, never something to emit twice.
    """
    lines: list[str] = []
    seen: set[str] = set()
    for index, task in enumerate(tasks):
        payload = _validate_task(task, context=f"task #{index} in the JSONL export")
        task_id = payload["task_id"]
        if task_id in seen:
            raise ContractError("duplicate task_id in the JSONL export", detail=task_id)
        seen.add(task_id)
        lines.append(dumps_canonical(payload))
    return "".join(f"{line}\n" for line in lines)


def parse_jsonl(text: str | bytes | bytearray) -> list[dict[str, Any]]:
    """Parse a JSONL export strictly: a bad line is an error, never a skip.

    Every line is parsed with :func:`contracts.loads_strict` (so duplicate keys,
    NaN/Infinity and oversized lines are rejected), validated against the schema,
    checked for identity, and deduplicated by ``task_id``.  A blank line is an
    error: silently dropping it would hide a truncated export.
    """
    raw = _body_bytes(text, what="JSONL export")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError("JSONL export is not valid UTF-8", detail=str(exc)) from exc
    normalised = decoded.replace("\r\n", "\n")
    if not normalised.strip():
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
        payload = loads_strict(line, max_bytes=MAX_ISSUE_BODY_BYTES)
        validated = _validate_task(payload, context=f"JSONL line {number}")
        if validated["task_id"] in seen:
            raise ContractError(
                "duplicate task_id in the JSONL export",
                detail=f"line {number}: {validated['task_id']}",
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
    "MAX_TEXT_ITEMS",
    "MAX_TEXT_ITEM_LENGTH",
    "MAX_TITLE_LENGTH",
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
    "compare_url",
    "maintainer_task_id",
    "parse_issue_body",
    "parse_jsonl",
    "priority_hint",
    "render_issue_body",
    "task_from_anomaly",
    "task_from_fragment",
    "to_jsonl",
]

"""Authenticated GitHub REST client (task U02).

The client is the only module that speaks the GitHub API.  It exposes typed,
frozen value objects (the shape is fixed by ``docs/architecture.md`` §
``github/``), complete pagination, bounded retries and the safety checks that
later tasks depend on.

Decisions recorded here
-----------------------
Retries live in this module, not in the transport
    :class:`GitHubClient` owns one retry policy and applies it to whatever
    :class:`~upstream_sync.github.transport.Transport` was injected.  A wrapped
    transport can therefore never be retried twice, tests observe attempts on the
    fake, and a future transport cannot accidentally weaken the policy.  Only
    idempotent ``GET``/``HEAD`` requests are retried; a ``POST``/``PUT`` is sent
    exactly once.  Writes that might have committed are resolved by reading back
    (see :meth:`GitHubClient.write_state_ledger`), never by blind resend.
    Backoff is exponential with *full jitter* and is bounded by ``max_backoff``;
    ``Retry-After`` (delta-seconds or HTTP-date) is honoured, capped at
    ``max_backoff`` so a hostile value cannot park the process forever.
    Rate-limit 403s are retried, a plain 403 becomes
    :class:`~upstream_sync.errors.AuthError`, and exhausted retries become
    :class:`~upstream_sync.errors.NetworkError`.

404 is its own type
    :class:`~upstream_sync.github.transport.NotFoundError` (exit code 4) is
    raised for 404, never :class:`~upstream_sync.errors.AuthError`, so "does not
    exist" cannot be diagnosed as "bad token".  Security advisories are special:
    a 404 there means the endpoint is not accessible for that repository, so
    :class:`AdvisoryAccessError` is raised instead of pretending there are no
    advisories.

Truncation is reported, never hidden
    ``GET /compare`` caps the returned commit list at 250.  :class:`CompareResult`
    sets ``truncated=True`` whenever ``len(commits) < total_commits`` so
    ``history.py`` can fall back to parent walking.  Pagination loops raise
    instead of returning a partial result.

Explicit targets only
    Every read and write takes an explicit ``repo`` argument; no call falls back
    to a global "current repository".  A missing token makes reads anonymous and
    makes every write raise :class:`~upstream_sync.errors.AuthError` before a
    request is sent.

Token hygiene
    The token is taken from ``GITHUB_TOKEN``, then ``GH_TOKEN``, then
    ``gh auth token --hostname github.com`` (argv list, ``shell=False``).  It is
    only ever placed in the ``Authorization`` header; it is never interpolated
    into a URL, a message, a repr or a detail string.  Error text is passed
    through :meth:`GitHubClient._scrub` as a belt-and-braces guard.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import random
import re
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from ..errors import AuthError, ConfigError, NetworkError, PolicyError, StateError
from .transport import (
    ACCEPT_HEADER,
    GITHUB_API_BASE_URL,
    GITHUB_API_HOST,
    GITHUB_API_VERSION,
    USER_AGENT,
    NotFoundError,
    Response,
    Transport,
    UrllibTransport,
    is_pinned_api_url,
    is_rate_limited,
    is_retryable_response,
    retry_after_delay,
)

#: Page size requested from every list endpoint (GitHub's maximum).
PER_PAGE = 100
#: Hard cap on pages followed for one logical list; a loop is an error, not an end.
MAX_PAGINATION_PAGES = 1000
#: Branch that stores the remote ledger document (PROTOCOL.md §Claim 与证据).
STATE_REF = "upstream-state"
#: Path of the ledger document inside :data:`STATE_REF`.
STATE_LEDGER_PATH = ".upstream-sync/state.json"
#: ``GET /compare`` never returns more commits than this (contract limit, too).
COMPARE_COMMIT_LIMIT = 250
#: GitHub's maximum issue title length.
MAX_ISSUE_TITLE = 256
#: GitHub's maximum label name length.
MAX_LABEL_NAME = 50
#: Deterministic description attached to labels created by this tool.
LABEL_DESCRIPTION = "Managed by upstream-sync"
#: Ghost token timeout for the ``gh`` CLI fallback.
GH_CLI_TIMEOUT_SECONDS = 15.0

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_BACKOFF = 0.5
DEFAULT_MAX_BACKOFF = 30.0

#: HTTP methods that may be retried blindly; everything else is sent once.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})

_KNOWN_VISIBILITIES = frozenset({"public", "private", "internal"})
_NON_PUBLIC_VISIBILITIES = frozenset({"private", "internal"})
_ISSUE_STATES = frozenset({"open", "closed", "all"})

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REF_RE = re.compile(r"^refs/(heads|tags)/(?P<name>[A-Za-z0-9._/-]+)$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_LINK_PART_RE = re.compile(r"^<(?P<url>[^>]*)>\s*;\s*(?P<params>.*)$")
_REL_RE = re.compile(r'rel\s*=\s*"?([^";]+)"?', re.IGNORECASE)


# --------------------------------------------------------------------------
# value objects (frozen; see docs/architecture.md §github/)
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RepoInfo:
    """A repository as reported by the API.

    ``full_name`` is the API's canonical casing — the contract's ``task_id``
    derivation depends on it, so consumers must never re-derive it from user
    input.  ``visibility`` is normalized to ``public``/``private``/``internal``
    or ``None`` when it cannot be determined (which callers must treat as
    unsafe).
    """

    full_name: str
    visibility: str | None
    default_branch: str
    is_fork: bool
    parent_full_name: str | None

    @property
    def is_public(self) -> bool:
        return self.visibility == "public"


@dataclass(frozen=True, slots=True)
class RefInfo:
    """A fully qualified git ref.

    For an annotated tag ``sha`` is the tag object and ``commit_sha`` is the
    peeled commit; for a branch both are the commit SHA.
    """

    ref: str
    sha: str
    object_type: str
    commit_sha: str | None


@dataclass(frozen=True, slots=True)
class CommitInfo:
    """One commit, reduced to what a task needs.

    ``author_login`` is the *GitHub account* attached to the commit (absent for
    unlinked authors).  It is display data: git identity is forgeable and must
    never be used for authorization.  ``committed_at`` is the raw ISO-8601 string
    from the API (UTC, lexicographically sortable).
    """

    sha: str
    parents: tuple[str, ...]
    message_first_line: str
    author_login: str | None
    committed_at: str | None


@dataclass(frozen=True, slots=True)
class CompareResult:
    """Result of ``GET /compare/{base}...{head}``.

    ``truncated`` is true exactly when the API returned fewer commits than
    ``total_commits`` (GitHub caps the list at ``COMPARE_COMMIT_LIMIT``).  Never
    silently treat a truncated comparison as complete.
    """

    status: str
    ahead_by: int
    behind_by: int
    total_commits: int
    commits: tuple[CommitInfo, ...]
    truncated: bool
    files_changed_count: int | None


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    id: int
    tag_name: str
    name: str | None
    draft: bool
    prerelease: bool
    published_at: str | None
    html_url: str | None
    body: str | None


@dataclass(frozen=True, slots=True)
class TagInfo:
    name: str
    commit_sha: str


@dataclass(frozen=True, slots=True)
class AdvisoryInfo:
    ghsa_id: str
    cve_id: str | None
    summary: str
    severity: str | None
    published_at: str | None
    updated_at: str
    html_url: str | None
    withdrawn_at: str | None


@dataclass(frozen=True, slots=True)
class IssueInfo:
    """An issue or pull request.

    The REST issues list includes pull requests; they are reported with
    ``is_pull_request=True`` rather than filtered out, so a caller can see what it
    is ignoring.
    """

    number: int
    title: str
    state: str
    labels: tuple[str, ...]
    is_pull_request: bool
    body: str | None
    html_url: str | None
    created_at: str | None
    updated_at: str | None
    closed_at: str | None
    author_login: str | None


@dataclass(frozen=True, slots=True)
class LedgerRef:
    """The remote ledger document and the blob SHA needed for a CAS update."""

    ref: str
    sha: str
    content: bytes


class AdvisoryAccessError(AuthError):
    """The security-advisory endpoint is not accessible for this repository.

    A 404 there means "this token/repository cannot use the advisories API" (no
    GHAS, no permission, private and unauthenticated) — it must never be rendered
    as "no advisories", which would silently hide vulnerabilities.  Kept as an
    :class:`~upstream_sync.errors.AuthError` subclass (exit code 5) because the
    remedy is an authorization/plan problem.
    """


# --------------------------------------------------------------------------
# token resolution
# --------------------------------------------------------------------------
def resolve_token(
    environ: Mapping[str, str] | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    """Resolve a GitHub token without ever printing it.

    Order: ``GITHUB_TOKEN``, ``GH_TOKEN``, then the GitHub CLI credential store
    via ``gh auth token --hostname github.com`` (argv list, no shell).  Any
    failure (missing CLI, empty output, non-zero exit) yields ``None`` rather
    than raising: an anonymous read-only scan of public repositories is valid.
    Writes call :meth:`GitHubClient._require_token` and fail closed instead.
    """
    environment = os.environ if environ is None else environ
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = environment.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return _gh_cli_token(runner if runner is not None else subprocess.run)


def _gh_cli_token(runner: Callable[..., subprocess.CompletedProcess[str]]) -> str | None:
    argv = ["gh", "auth", "token", "--hostname", "github.com"]
    try:
        completed = runner(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=GH_CLI_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    token = (completed.stdout or "").strip()
    return token or None


# --------------------------------------------------------------------------
# small parsing helpers
# --------------------------------------------------------------------------
def parse_link_header(value: str) -> dict[str, str]:
    """Parse an RFC 8288 ``Link`` header into ``{rel: url}``.

    Splitting happens only at commas that are followed by ``<``, so commas inside
    a URL do not corrupt the parse.  Unknown or malformed parts are skipped; a
    caller that needs a specific relation simply gets no entry for it.
    """
    links: dict[str, str] = {}
    if not value:
        return links
    for chunk in re.split(r",\s*(?=<)", value):
        match = _LINK_PART_RE.match(chunk.strip())
        if match is None:
            continue
        url = match.group("url").strip()
        rel_match = _REL_RE.search(match.group("params"))
        if rel_match is None or not url:
            continue
        for relation in rel_match.group(1).split():
            links.setdefault(relation, url)
    return links


def _error_message(payload: Mapping[str, Any]) -> str:
    message = payload.get("message")
    if isinstance(message, str):
        return message
    errors = payload.get("errors")
    if isinstance(errors, list):
        return " ".join(str(item) for item in errors)
    return ""


def _optional_str(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _require_int(payload: Mapping[str, Any], key: str, context: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise NetworkError(f"{context}: response field {key!r} is missing or not an integer")
    return value


def _opt_int(payload: Mapping[str, Any], key: str, default: int) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _normalise_visibility(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("visibility")
    if isinstance(value, str) and value.lower() in _KNOWN_VISIBILITIES:
        return value.lower()
    private = payload.get("private")
    if isinstance(private, bool):
        return "private" if private else "public"
    return None


def _parent_full_name(payload: Mapping[str, Any]) -> str | None:
    for key in ("parent", "source"):
        parent = payload.get(key)
        if isinstance(parent, Mapping):
            candidate = parent.get("full_name")
            if isinstance(candidate, str) and _REPO_RE.fullmatch(candidate):
                return candidate
    return None


def repo_info(payload: Mapping[str, Any], requested: str) -> RepoInfo:
    """Build :class:`RepoInfo` from a ``/repos/{owner}/{repo}`` payload."""
    context = f"get_repo {requested}"
    full_name = payload.get("full_name")
    if not isinstance(full_name, str) or _REPO_RE.fullmatch(full_name) is None:
        raise NetworkError(
            f"{context}: response has no canonical 'full_name'",
            detail=f"field full_name={full_name!r}",
        )
    default_branch = payload.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise NetworkError(f"{context}: response has no usable 'default_branch'")
    fork = payload.get("fork")
    return RepoInfo(
        full_name=full_name,
        visibility=_normalise_visibility(payload),
        default_branch=default_branch,
        is_fork=fork if isinstance(fork, bool) else False,
        parent_full_name=_parent_full_name(payload),
    )


def commit_info(item: Mapping[str, Any], context: str) -> CommitInfo:
    """Build :class:`CommitInfo` from a commit-shaped payload (commit/compare)."""
    sha = item.get("sha")
    if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
        raise NetworkError(f"{context}: commit entry has no valid 40-hex 'sha'", detail=f"sha={sha!r}")
    message_first_line = ""
    committed_at = None
    commit = item.get("commit")
    if isinstance(commit, Mapping):
        message = commit.get("message")
        if isinstance(message, str):
            lines = message.splitlines()
            message_first_line = lines[0] if lines else ""
        committer = commit.get("committer")
        if isinstance(committer, Mapping):
            committed_at = _optional_str(committer, "date")
    parents: list[str] = []
    raw_parents = item.get("parents")
    if isinstance(raw_parents, list):
        for parent in raw_parents:
            if isinstance(parent, Mapping):
                parent_sha = parent.get("sha")
                if isinstance(parent_sha, str) and _FULL_SHA_RE.fullmatch(parent_sha):
                    parents.append(parent_sha)
    author_login = None
    author = item.get("author")
    if isinstance(author, Mapping):
        login = author.get("login")
        if isinstance(login, str) and login:
            author_login = login
    return CommitInfo(
        sha=sha,
        parents=tuple(parents),
        message_first_line=message_first_line,
        author_login=author_login,
        committed_at=committed_at,
    )


def release_info(payload: Mapping[str, Any], context: str) -> ReleaseInfo:
    release_id = _require_int(payload, "id", context)
    tag_name = payload.get("tag_name")
    if not isinstance(tag_name, str) or not tag_name:
        raise NetworkError(f"{context}: release has no 'tag_name'")
    return ReleaseInfo(
        id=release_id,
        tag_name=tag_name,
        name=_optional_str(payload, "name"),
        draft=payload.get("draft") is True,
        prerelease=payload.get("prerelease") is True,
        published_at=_optional_str(payload, "published_at"),
        html_url=_optional_str(payload, "html_url"),
        body=_optional_str(payload, "body"),
    )


def tag_info(payload: Mapping[str, Any], context: str) -> TagInfo:
    name = payload.get("name")
    commit = payload.get("commit")
    if not isinstance(name, str) or not name:
        raise NetworkError(f"{context}: tag has no 'name'")
    if not isinstance(commit, Mapping):
        raise NetworkError(f"{context}: tag {name!r} has no 'commit' object")
    sha = commit.get("sha")
    if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
        raise NetworkError(f"{context}: tag {name!r} has no valid commit sha")
    return TagInfo(name=name, commit_sha=sha)


def advisory_info(payload: Mapping[str, Any], context: str) -> AdvisoryInfo:
    ghsa_id = payload.get("ghsa_id")
    if not isinstance(ghsa_id, str) or not ghsa_id:
        raise NetworkError(f"{context}: advisory has no 'ghsa_id'")
    updated_at = payload.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        # The security event id is derived from GHSA id + updated_at; guessing
        # would create duplicate or unstable tasks.
        raise NetworkError(f"{context}: advisory {ghsa_id!r} has no 'updated_at'")
    return AdvisoryInfo(
        ghsa_id=ghsa_id,
        cve_id=_optional_str(payload, "cve_id"),
        summary=_optional_str(payload, "summary") or "",
        severity=_optional_str(payload, "severity"),
        published_at=_optional_str(payload, "published_at"),
        updated_at=updated_at,
        html_url=_optional_str(payload, "html_url"),
        withdrawn_at=_optional_str(payload, "withdrawn_at"),
    )


def issue_info(payload: Mapping[str, Any], context: str) -> IssueInfo:
    number = _require_int(payload, "number", context)
    title = payload.get("title")
    if not isinstance(title, str):
        raise NetworkError(f"{context}: issue {number} has no 'title'")
    labels: list[str] = []
    raw_labels = payload.get("labels")
    if isinstance(raw_labels, list):
        for label in raw_labels:
            if isinstance(label, str):
                labels.append(label)
            elif isinstance(label, Mapping):
                name = label.get("name")
                if isinstance(name, str):
                    labels.append(name)
    state = _optional_str(payload, "state") or ""
    author_login = None
    user = payload.get("user")
    if isinstance(user, Mapping):
        login = user.get("login")
        if isinstance(login, str) and login:
            author_login = login
    return IssueInfo(
        number=number,
        title=title,
        state=state,
        labels=tuple(labels),
        is_pull_request="pull_request" in payload,
        body=_optional_str(payload, "body"),
        html_url=_optional_str(payload, "html_url"),
        created_at=_optional_str(payload, "created_at"),
        updated_at=_optional_str(payload, "updated_at"),
        closed_at=_optional_str(payload, "closed_at"),
        author_login=author_login,
    )


def assert_safe_target(upstream: RepoInfo, target: RepoInfo) -> None:
    """Refuse to write data from a private upstream into a public target.

    Fails closed when either visibility is unknown (an access failure is not
    "probably fine").  ``internal`` counts as non-public.  Public → private and
    private → private are allowed: data only moves to an equally or more
    restricted repository.
    """
    if upstream.visibility not in _KNOWN_VISIBILITIES:
        raise PolicyError(
            "refusing to write: upstream visibility is unknown",
            detail=(
                f"upstream {upstream.full_name} reported visibility={upstream.visibility!r}; "
                "an unverifiable visibility must fail closed"
            ),
        )
    if target.visibility not in _KNOWN_VISIBILITIES:
        raise PolicyError(
            "refusing to write: target visibility is unknown",
            detail=(
                f"target {target.full_name} reported visibility={target.visibility!r}; "
                "an unverifiable visibility must fail closed"
            ),
        )
    if upstream.visibility in _NON_PUBLIC_VISIBILITIES and target.visibility == "public":
        raise PolicyError(
            "refusing to publish private upstream data into a public repository",
            detail=(
                f"upstream {upstream.full_name} ({upstream.visibility}) -> "
                f"target {target.full_name} ({target.visibility})"
            ),
        )


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------
class GitHubClient:
    """Bounded-retry, fully paginated GitHub REST client.

    ``transport`` defaults to :class:`~upstream_sync.github.transport.UrllibTransport`
    (the real network); tests inject the in-memory fake.  ``sleep``, ``clock`` and
    ``rand`` are injectable so the retry policy is tested without waiting.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        base_backoff: float = DEFAULT_BASE_BACKOFF,
        max_backoff: float = DEFAULT_MAX_BACKOFF,
        api_base: str = GITHUB_API_BASE_URL,
        token_resolver: Callable[[], str | None] | None = None,
    ) -> None:
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise ConfigError(f"max_attempts must be an integer >= 1; got {max_attempts!r}")
        if base_backoff < 0 or max_backoff < 0:
            raise ConfigError("backoff delays must not be negative")
        parsed = urlsplit(api_base)
        if parsed.scheme != "https" or parsed.hostname != GITHUB_API_HOST:
            raise PolicyError(
                "the GitHub client is pinned to https://api.github.com",
                detail=f"refusing api_base scheme={parsed.scheme!r} host={parsed.hostname!r}",
            )
        if token is None:
            token = token_resolver() if token_resolver is not None else resolve_token()
        if isinstance(token, str) and not token.strip():
            token = None
        self._token = token
        self._transport: Transport = transport if transport is not None else UrllibTransport()
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self._max_attempts = max_attempts
        self._base_backoff = float(base_backoff)
        self._max_backoff = float(max_backoff)
        self._base_url = api_base.rstrip("/")

    # -- introspection ----------------------------------------------------
    @property
    def has_token(self) -> bool:
        """Whether requests are authenticated (the value itself is never exposed)."""
        return self._token is not None

    def __repr__(self) -> str:
        return (
            f"GitHubClient(transport={type(self._transport).__name__}, "
            f"authenticated={self._token is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()

    @staticmethod
    def assert_safe_target(upstream: RepoInfo, target: RepoInfo) -> None:
        """See :func:`assert_safe_target`."""
        assert_safe_target(upstream, target)

    # -- request plumbing -------------------------------------------------
    def _scrub(self, text: str) -> str:
        """Defence in depth: no error string may ever contain the token.

        Applied to messages, details and chained causes, so even a transport that
        echoes request headers or a URL back in an exception cannot leak the
        token through ``str(exc)`` or a formatted traceback.
        """
        token = self._token
        if token and token in text:
            return text.replace(token, "***")
        return text

    def _sanitised_cause(self, exc: BaseException) -> BaseException:
        """Return a scrubbed stand-in for ``exc`` to use as an exception cause.

        The original exception object is still the implicit ``__context__``, but
        ``raise ... from sanitised`` suppresses it in formatted tracebacks, so a
        credential echo in the transport layer never reaches a log.

        The ``Transport`` contract allows :class:`~upstream_sync.errors.NetworkError`,
        :class:`TimeoutError` and :class:`OSError` subclasses; those all accept a
        single message argument, so rebuilding the same type preserves the cause
        chain's shape.  Exotic multi-argument exceptions (for example
        ``ExceptionGroup``) are outside that contract: they fall back to a
        scrubbed ``NetworkError`` rather than risking an unscrubbed cause.
        """
        if isinstance(exc, NetworkError):
            detail = exc.detail
            return NetworkError(
                self._scrub(exc.message),
                detail=None if detail is None else self._scrub(detail),
            )
        try:
            return type(exc)(self._scrub(str(exc)))
        except TypeError:  # pragma: no cover - outside the documented Transport contract
            return NetworkError(self._scrub(str(exc)))

    def _require_token(self, action: str) -> None:
        if self._token is None:
            raise AuthError(
                f"a GitHub token is required to {action}",
                detail="set GITHUB_TOKEN or GH_TOKEN, or authenticate with `gh auth login`",
            )

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Accept": ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if extra:
            headers.update({str(name): str(value) for name, value in extra.items()})
        return headers

    def _url(self, path: str, params: Mapping[str, str] | None = None) -> str:
        url = f"{self._base_url}{path}"
        if params:
            query = urlencode({key: value for key, value in params.items() if value is not None})
            if query:
                url = f"{url}?{query}"
        return url

    @staticmethod
    def _path_of(url: str) -> str:
        return urlsplit(url).path or "/"

    def _repo_path(self, full_name: str) -> str:
        """Validate ``Owner/Name`` and URL-quote it for use in a path."""
        if not isinstance(full_name, str) or _REPO_RE.fullmatch(full_name) is None:
            raise ConfigError(f"malformed repository name {full_name!r}; expected 'Owner/Name'")
        owner, name = full_name.split("/", 1)
        return f"{quote(owner, safe='')}/{quote(name, safe='')}"

    def _validate_link_url(self, url: str, context: str) -> None:
        if not is_pinned_api_url(url):
            parsed = urlsplit(url)
            raise PolicyError(
                f"{context}: pagination link points outside the GitHub API host",
                detail=f"scheme={parsed.scheme!r} host={parsed.hostname!r}",
            )

    def _send(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        retry: bool = True,
    ) -> Response:
        """Send one request, applying the bounded retry policy for idempotent GETs."""
        method = method.upper()
        attempts = self._max_attempts if (retry and method in IDEMPOTENT_METHODS) else 1
        request_headers = self._headers(headers)
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._transport.request(method, url, request_headers, body)
            except NetworkError as exc:
                if attempt >= attempts:
                    raise self._exhausted(method, url, attempt, cause=exc) from self._sanitised_cause(exc)
                self._sleep(self._backoff_delay(attempt))
                continue
            except (TimeoutError, OSError) as exc:
                if attempt >= attempts:
                    raise NetworkError(
                        self._scrub(
                            f"GitHub request failed after {attempt} attempt(s): {method} {self._path_of(url)}"
                        ),
                        detail=self._scrub(f"{type(exc).__name__}: {exc}"),
                    ) from self._sanitised_cause(exc)
                self._sleep(self._backoff_delay(attempt))
                continue
            if is_retryable_response(response):
                if attempt >= attempts:
                    raise self._exhausted(method, url, attempt, response=response)
                self._sleep(self._retry_delay(attempt, response))
                continue
            return response

    def _backoff_delay(self, attempt: int) -> float:
        cap = min(self._max_backoff, self._base_backoff * (2 ** (attempt - 1)))
        return self._rand() * cap

    def _retry_delay(self, attempt: int, response: Response) -> float:
        retry_after = retry_after_delay(response, now=self._clock())
        if retry_after is not None:
            return min(retry_after, self._max_backoff)
        return self._backoff_delay(attempt)

    def _exhausted(
        self,
        method: str,
        url: str,
        attempts: int,
        *,
        response: Response | None = None,
        cause: Exception | None = None,
    ) -> NetworkError:
        message = f"GitHub request failed after {attempts} attempt(s): {method} {self._path_of(url)}"
        if cause is not None:
            detail = self._scrub(str(cause))
        else:
            assert response is not None
            detail = f"last status {response.status}"
            if is_rate_limited(response):
                detail += " (rate limited)"
            body_message = _error_message(response.payload) if isinstance(response.payload, Mapping) else ""
            if body_message:
                detail += f": {body_message[:200]}"
        return NetworkError(self._scrub(message), detail=self._scrub(detail))

    def _raise_for_status(self, response: Response, context: str) -> None:
        if response.ok:
            return
        status = response.status
        detail = f"{self._scrub(context)}: HTTP {status}"
        if status == 401:
            raise AuthError(
                "GitHub rejected the credentials",
                detail=f"{detail}; check that the token is valid and not expired",
            )
        if status == 403:
            if is_rate_limited(response):
                raise NetworkError(
                    "GitHub rate limit is still in effect",
                    detail=f"{detail}; retries were exhausted",
                )
            raise AuthError(
                "GitHub denied the request",
                detail=f"{detail}; the token is missing a scope or the account lacks repository permission",
            )
        if status == 404:
            raise NotFoundError(
                "GitHub resource not found",
                detail=(
                    f"{detail}; the repository, ref or path does not exist or is not visible to this token"
                ),
            )
        if status == 422:
            raise ConfigError(
                "GitHub rejected the request payload",
                detail=detail,
            )
        if status >= 500:
            raise NetworkError("GitHub server error", detail=detail)
        raise NetworkError(f"unexpected GitHub response status {status}", detail=detail)

    def _as_mapping(self, response: Response, context: str) -> Mapping[str, Any]:
        payload = response.payload
        if not isinstance(payload, Mapping):
            raise NetworkError(
                f"{context}: expected a JSON object from GitHub",
                detail=self._scrub(
                    f"HTTP {response.status}, body starts with {response.text_snippet(120)!r}"
                ),
            )
        return payload

    def _as_list(self, response: Response, context: str) -> list[Mapping[str, Any]]:
        payload = response.payload
        if not isinstance(payload, list):
            raise NetworkError(
                f"{context}: expected a JSON array from GitHub",
                detail=self._scrub(
                    f"HTTP {response.status}, body starts with {response.text_snippet(120)!r}"
                ),
            )
        items: list[Mapping[str, Any]] = []
        for item in payload:
            if not isinstance(item, Mapping):
                raise NetworkError(f"{context}: list item is not a JSON object")
            items.append(item)
        return items

    def _get_mapping(
        self, path: str, *, params: Mapping[str, str] | None = None, context: str
    ) -> Mapping[str, Any]:
        response = self._send("GET", self._url(path, params))
        self._raise_for_status(response, context)
        return self._as_mapping(response, context)

    def _iter_pages(self, url: str, *, context: str) -> Iterator[Mapping[str, Any]]:
        seen: set[str] = set()
        next_url: str | None = url
        pages = 0
        while next_url is not None:
            pages += 1
            if pages > MAX_PAGINATION_PAGES:
                raise NetworkError(
                    f"{context}: pagination did not terminate",
                    detail=f"more than {MAX_PAGINATION_PAGES} pages",
                )
            if next_url in seen:
                raise NetworkError(
                    f"{context}: pagination loop detected",
                    detail=f"page URL repeated: {self._path_of(next_url)}",
                )
            seen.add(next_url)
            response = self._send("GET", next_url)
            self._raise_for_status(response, context)
            yield from self._as_list(response, context)
            next_url = self._next_url(response, context)

    def _next_url(self, response: Response, context: str) -> str | None:
        header = response.header("Link")
        if not header:
            return None
        next_url = parse_link_header(header).get("next")
        if next_url is None:
            return None
        self._validate_link_url(next_url, context)
        return next_url

    # -- repository / refs / commits --------------------------------------
    def get_repo(self, full_name: str) -> RepoInfo:
        """Fetch repository metadata; ``full_name`` is the API's canonical casing."""
        context = f"get_repo {full_name}"
        payload = self._get_mapping(f"/repos/{self._repo_path(full_name)}", context=context)
        return repo_info(payload, full_name)

    def get_ref(self, repo: str, ref: str) -> RefInfo:
        """Fetch a ref by ``refs/heads/...``, ``refs/tags/...`` or ``default``."""
        if not isinstance(ref, str):
            raise ConfigError(f"unsupported ref {ref!r}")
        if ref == "default":
            default_branch = self.get_repo(repo).default_branch
            ref = f"refs/heads/{default_branch}"
        match = _REF_RE.fullmatch(ref)
        if match is None:
            raise ConfigError(
                f"unsupported ref {ref!r}",
                detail="use 'default', 'refs/heads/<branch>' or 'refs/tags/<tag>'",
            )
        kind = "heads" if ref.startswith("refs/heads/") else "tags"
        name = match.group("name")
        context = f"get_ref {repo} {ref}"
        payload = self._get_mapping(
            f"/repos/{self._repo_path(repo)}/git/ref/{kind}/{quote(name, safe='/')}",
            context=context,
        )
        target = payload.get("object")
        if not isinstance(target, Mapping):
            raise NetworkError(f"{context}: response has no 'object'")
        sha = target.get("sha")
        object_type = target.get("type")
        if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
            raise NetworkError(f"{context}: response has no valid object sha")
        if not isinstance(object_type, str) or not object_type:
            raise NetworkError(f"{context}: response has no object type")
        canonical_ref = payload.get("ref")
        if not isinstance(canonical_ref, str) or not canonical_ref:
            canonical_ref = ref
        commit_sha: str | None = sha
        if object_type == "tag":
            # Annotated tag: callers need the commit, not the tag object.
            commit_sha = self._peel_tag(repo, sha, context)
        return RefInfo(ref=canonical_ref, sha=sha, object_type=object_type, commit_sha=commit_sha)

    def _peel_tag(self, repo: str, tag_sha: str, context: str) -> str | None:
        payload = self._get_mapping(
            f"/repos/{self._repo_path(repo)}/git/tags/{tag_sha}",
            context=context,
        )
        target = payload.get("object")
        if not isinstance(target, Mapping):
            return None
        sha = target.get("sha")
        target_type = target.get("type")
        if target_type == "commit" and isinstance(sha, str) and _FULL_SHA_RE.fullmatch(sha):
            return sha
        return None

    def get_commit(self, repo: str, sha: str) -> CommitInfo:
        """Fetch one commit by full or abbreviated SHA."""
        if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
            raise ConfigError(f"malformed commit sha {sha!r}; expected 7-40 hexadecimal characters")
        context = f"get_commit {repo}@{sha}"
        payload = self._get_mapping(
            f"/repos/{self._repo_path(repo)}/commits/{quote(sha, safe='')}",
            context=context,
        )
        return commit_info(payload, context)

    def compare(self, repo: str, base: str, head: str) -> CompareResult:
        """Compare two commits/branches, reporting GitHub's 250-commit truncation."""
        base_spec = self._compare_revision(base, "base")
        head_spec = self._compare_revision(head, "head")
        context = f"compare {repo} {base}...{head}"
        payload = self._get_mapping(
            f"/repos/{self._repo_path(repo)}/compare/{base_spec}...{head_spec}",
            context=context,
        )
        status = payload.get("status")
        if not isinstance(status, str) or not status:
            raise NetworkError(f"{context}: response has no comparison 'status'")
        if "total_commits" not in payload:
            raise NetworkError(f"{context}: response has no 'total_commits'; truncation cannot be verified")
        total_commits = _require_int(payload, "total_commits", context)
        raw_commits = payload.get("commits")
        if not isinstance(raw_commits, list):
            raise NetworkError(f"{context}: response has no 'commits' array")
        commits = tuple(commit_info(item, context) for item in raw_commits if isinstance(item, Mapping))
        if len(commits) != len(raw_commits):
            raise NetworkError(f"{context}: response contains a malformed commit entry")
        files = payload.get("files")
        files_changed_count = len(files) if isinstance(files, list) else None
        return CompareResult(
            status=status,
            ahead_by=_opt_int(payload, "ahead_by", 0),
            behind_by=_opt_int(payload, "behind_by", 0),
            total_commits=total_commits,
            commits=commits,
            # GitHub caps the compare commit list at 250; fewer commits than the
            # reported total means the range is incomplete (U03 must walk parents).
            truncated=len(commits) < total_commits,
            files_changed_count=files_changed_count,
        )

    @staticmethod
    def _compare_revision(value: str, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{label} must be a non-empty commit sha or ref name")
        if _FULL_SHA_RE.fullmatch(value) or _SHA_RE.fullmatch(value):
            return quote(value, safe="")
        if (
            _BRANCH_RE.fullmatch(value) is None
            or ".." in value
            or "//" in value
            or value.startswith(("/", "."))
            or value.endswith(("/", "."))
        ):
            raise ConfigError(f"unsupported {label} revision {value!r}")
        return quote(value, safe="")

    # -- paginated lists ---------------------------------------------------
    def iter_releases(self, repo: str) -> Iterator[ReleaseInfo]:
        """Yield every release, following ``Link: rel="next"`` to exhaustion."""
        repo_path = self._repo_path(repo)
        url = self._url(f"/repos/{repo_path}/releases", {"per_page": str(PER_PAGE)})
        return self._release_stream(url, repo)

    def _release_stream(self, url: str, repo: str) -> Iterator[ReleaseInfo]:
        for item in self._iter_pages(url, context=f"iter_releases {repo}"):
            yield release_info(item, f"iter_releases {repo}")

    def iter_tags(self, repo: str) -> Iterator[TagInfo]:
        """Yield every tag, following ``Link: rel="next"`` to exhaustion."""
        repo_path = self._repo_path(repo)
        url = self._url(f"/repos/{repo_path}/tags", {"per_page": str(PER_PAGE)})
        return self._tag_stream(url, repo)

    def _tag_stream(self, url: str, repo: str) -> Iterator[TagInfo]:
        for item in self._iter_pages(url, context=f"iter_tags {repo}"):
            yield tag_info(item, f"iter_tags {repo}")

    def iter_advisories(self, repo: str) -> Iterator[AdvisoryInfo]:
        """Yield every published security advisory for ``repo``.

        A 404 from the endpoint raises :class:`AdvisoryAccessError`; it is never
        interpreted as "no advisories" (that would hide vulnerabilities).
        """
        repo_path = self._repo_path(repo)
        url = self._url(f"/repos/{repo_path}/security-advisories", {"per_page": str(PER_PAGE)})
        return self._advisory_stream(url, repo)

    def _advisory_stream(self, url: str, repo: str) -> Iterator[AdvisoryInfo]:
        context = f"iter_advisories {repo}"
        try:
            for item in self._iter_pages(url, context=context):
                yield advisory_info(item, context)
        except NotFoundError as exc:
            raise AdvisoryAccessError(
                "security advisories are not accessible for this repository",
                detail=(
                    f"{repo}: HTTP 404 from the security-advisories endpoint; "
                    "this means the API is unavailable (permissions/GHAS), not that there are no advisories"
                ),
            ) from exc

    def iter_issues(self, repo: str, state: str = "all") -> Iterator[IssueInfo]:
        """Yield every issue (and pull request), paginated to exhaustion."""
        repo_path = self._repo_path(repo)
        if state not in _ISSUE_STATES:
            raise ConfigError(
                f"unsupported issue state {state!r}; use one of {', '.join(sorted(_ISSUE_STATES))}"
            )
        url = self._url(f"/repos/{repo_path}/issues", {"per_page": str(PER_PAGE), "state": state})
        return self._issue_stream(url, repo, state)

    def _issue_stream(self, url: str, repo: str, state: str) -> Iterator[IssueInfo]:
        context = f"iter_issues {repo} (state={state})"
        for item in self._iter_pages(url, context=context):
            yield issue_info(item, context)

    # -- writes ------------------------------------------------------------
    @staticmethod
    def _json_body(payload: Mapping[str, Any]) -> bytes:
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")

    def create_issue(
        self,
        repo: str,
        *,
        title: str,
        body: str = "",
        labels: Sequence[str] = (),
    ) -> IssueInfo:
        """Create one issue in ``repo`` (the explicit target; no global fallback)."""
        repo_path = self._repo_path(repo)
        self._require_token("create an issue")
        if not isinstance(title, str) or not title.strip():
            raise ConfigError("issue title must be a non-empty string")
        if len(title) > MAX_ISSUE_TITLE:
            raise ConfigError(
                f"issue title is {len(title)} characters; GitHub allows at most {MAX_ISSUE_TITLE}"
            )
        if not isinstance(body, str):
            raise ConfigError("issue body must be a string")
        label_list = self._label_names(labels)
        context = f"create_issue {repo}"
        response = self._send(
            "POST",
            self._url(f"/repos/{repo_path}/issues"),
            body=self._json_body({"title": title, "body": body, "labels": label_list}),
            headers={"Content-Type": "application/json"},
            retry=False,
        )
        self._raise_for_status(response, context)
        return issue_info(self._as_mapping(response, context), context)

    def ensure_labels(self, repo: str, names: Sequence[str]) -> tuple[str, ...]:
        """Create missing labels in ``repo`` and reuse existing ones (idempotent).

        Returns the names that were created, in request order.  Matching is
        case-insensitive because GitHub label names are.  A concurrently created
        label (HTTP 422 ``already_exists``) counts as "reused", never as failure.
        """
        repo_path = self._repo_path(repo)
        self._require_token("create labels")
        wanted = self._label_names(names)
        context = f"ensure_labels {repo}"
        existing = {label.lower() for label in self._list_label_names(repo_path, context)}
        created: list[str] = []
        create_url = self._url(f"/repos/{repo_path}/labels")
        for name in wanted:
            if name.lower() in existing:
                continue
            response = self._send(
                "POST",
                create_url,
                body=self._json_body(
                    {
                        "name": name,
                        "color": _label_colour(name),
                        "description": LABEL_DESCRIPTION,
                    }
                ),
                headers={"Content-Type": "application/json"},
                retry=False,
            )
            if response.status == 422 and _already_exists(response):
                existing.add(name.lower())
                continue
            self._raise_for_status(response, context)
            self._as_mapping(response, context)
            created.append(name)
            existing.add(name.lower())
        return tuple(created)

    def _list_label_names(self, repo_path: str, context: str) -> list[str]:
        url = self._url(f"/repos/{repo_path}/labels", {"per_page": str(PER_PAGE)})
        names: list[str] = []
        for item in self._iter_pages(url, context=context):
            name = item.get("name")
            if isinstance(name, str) and name:
                names.append(name)
        return names

    @staticmethod
    def _label_names(names: Sequence[str]) -> list[str]:
        if isinstance(names, str):
            raise ConfigError("labels must be a sequence of names, not a single string")
        result: list[str] = []
        seen: set[str] = set()
        for name in names:
            if not isinstance(name, str):
                raise ConfigError(f"label names must be strings; got {type(name).__name__}")
            stripped = name.strip()
            if not stripped:
                raise ConfigError("label names must not be empty")
            if len(stripped) > MAX_LABEL_NAME:
                raise ConfigError(f"label {stripped!r} is longer than {MAX_LABEL_NAME} characters")
            if "," in stripped:
                raise ConfigError(f"label {stripped!r} must not contain a comma")
            if stripped.casefold() in seen:
                continue
            seen.add(stripped.casefold())
            result.append(stripped)
        return result

    def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> LedgerRef | None:
        """Read the remote ledger document, or ``None`` when it does not exist.

        The read requires a token: without credentials a 404 cannot be
        distinguished from a permission failure, and treating "inaccessible" as
        "empty" would let a later write clobber real state.

        A 404 on the document path is resolved before "no ledger yet" is returned.  GitHub may
        answer ``403`` *or* ``404`` on this endpoint when the token cannot read the repository's
        contents (it depends on the token type and the repository's visibility), so both are
        treated here as "cannot read": after the repository itself proves visible and non-empty,
        the contents root of the default branch is read.  A ``403``/``404`` there is an
        :class:`~upstream_sync.errors.AuthError` (a read-only token needs ``Contents: read``),
        never an empty ledger.  An empty repository (``size == 0``) has no commits and therefore
        cannot have a state ref, so ``None`` stays correct for it.  The extra reads only happen
        while the ledger is absent; the write path is unchanged.

        Residual: an empty repository (``size == 0``) is trusted without the readability probe
        because it cannot contain a ledger, so a non-empty repository that GitHub reports with a
        stale ``size`` of 0 would still read as "no ledger yet" (not observed in practice).
        """
        repo_path = self._repo_path(repo)
        self._require_token("read the state ledger")
        ledger_ref = self._validate_state_ref(ref)
        context = f"read_state_ledger {repo}@{ledger_ref}"
        response = self._send(
            "GET",
            self._url(f"/repos/{repo_path}/contents/{STATE_LEDGER_PATH}", {"ref": ledger_ref}),
        )
        if response.status == 404:
            # Distinguish "no ledger yet" from "repository is not visible to this
            # token": a typo in the target must not look like empty state and let a
            # later write create a ledger in the wrong place.  The extra reads only
            # happen while the ledger is absent.
            repository = self._get_mapping(f"/repos/{repo_path}", context=f"{context} repository")
            repo_info(repository, repo)  # canonical name/default branch, exactly like get_repo
            size = _require_int(repository, "size", context)
            if size < 0:
                raise NetworkError(f"{context}: repository field 'size' is negative", detail=str(size))
            if size == 0:
                # An empty repository has no commits and therefore no state ref.
                return None
            root = self._send("GET", self._url(f"/repos/{repo_path}/contents"))
            if root.status in (403, 404):
                raise AuthError(
                    "the token cannot read this repository's contents",
                    detail=(
                        f"{context}: the upstream-state document is absent and the contents root "
                        f"answered HTTP {root.status} for a non-empty repository; a read-only "
                        "operation needs a token with Contents: read (GitHub answers 403 or 404 "
                        "here depending on the token type, so both mean 'cannot read')"
                    ),
                )
            self._raise_for_status(root, f"{context} access check")
            return None
        self._raise_for_status(response, context)
        payload = self._as_mapping(response, context)
        sha = payload.get("sha")
        content = payload.get("content")
        encoding = payload.get("encoding", "base64")
        if not isinstance(sha, str) or not sha:
            raise NetworkError(f"{context}: response has no blob 'sha'")
        if encoding != "base64" or not isinstance(content, str):
            raise NetworkError(f"{context}: response is not base64 content")
        try:
            decoded = base64.b64decode(content, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise NetworkError(f"{context}: ledger content is not valid base64") from exc
        return LedgerRef(ref=ledger_ref, sha=sha, content=decoded)

    def write_state_ledger(
        self,
        repo: str,
        *,
        content_b64: str,
        expected_sha: str | None,
        message: str,
        ref: str = STATE_REF,
    ) -> LedgerRef:
        """Create or update the ledger document with a compare-and-swap.

        ``expected_sha`` is the blob SHA returned by :meth:`read_state_ledger`.
        ``None`` means "create only": it fails with
        :class:`~upstream_sync.errors.StateError` if the document already exists.
        A stale SHA likewise raises ``StateError``; nothing is forced and no
        branch is moved non-fast-forward.  The pre-read exists for a clear error
        message; the authoritative precondition is GitHub's own ``sha`` check on
        the contents endpoint (HTTP 409/422), which is also mapped to
        ``StateError``.
        """
        repo_path = self._repo_path(repo)
        self._require_token("write the state ledger")
        ledger_ref = self._validate_state_ref(ref)
        content = self._validate_ledger_content(content_b64)
        if not isinstance(message, str) or not message.strip():
            raise ConfigError("state ledger commit message must be a non-empty string")
        context = f"write_state_ledger {repo}@{ledger_ref}"
        current = self.read_state_ledger(repo, ref=ledger_ref)
        if expected_sha is None:
            if current is not None:
                raise StateError(
                    "state ledger already exists; refusing to overwrite it",
                    detail=f"{repo}@{ledger_ref} blob sha {current.sha}",
                )
            self._ensure_state_ref(repo_path, repo, ledger_ref)
            body: dict[str, Any] = {
                "message": message,
                "content": content_b64,
                "branch": ledger_ref,
            }
        else:
            if current is None:
                raise StateError(
                    "state ledger does not exist; cannot update it",
                    detail=f"{repo}@{ledger_ref}: expected blob sha {expected_sha} but nothing was found",
                )
            if current.sha != expected_sha:
                raise StateError(
                    "state ledger changed since it was read (CAS conflict)",
                    detail=f"{repo}@{ledger_ref}: expected blob sha {expected_sha}, found {current.sha}",
                )
            body = {
                "message": message,
                "content": content_b64,
                "branch": ledger_ref,
                "sha": expected_sha,
            }
        response = self._send(
            "PUT",
            self._url(f"/repos/{repo_path}/contents/{STATE_LEDGER_PATH}"),
            body=self._json_body(body),
            headers={"Content-Type": "application/json"},
            retry=False,
        )
        if response.status in (409, 412):
            raise StateError(
                "state ledger update lost the CAS race",
                detail=f"{repo}@{ledger_ref}: GitHub reported a conflicting update (HTTP {response.status})",
            )
        if response.status == 422:
            raise StateError(
                "state ledger update was rejected",
                detail=f"{repo}@{ledger_ref}: GitHub rejected the contents update (HTTP 422)",
            )
        self._raise_for_status(response, context)
        payload = self._as_mapping(response, context)
        file_payload = payload.get("content")
        new_sha = file_payload.get("sha") if isinstance(file_payload, Mapping) else None
        if not isinstance(new_sha, str) or not new_sha:
            raise NetworkError(f"{context}: response has no new blob 'sha'")
        return LedgerRef(ref=ledger_ref, sha=new_sha, content=content)

    def _ensure_state_ref(self, repo_path: str, repo: str, ref: str) -> str:
        """Create ``refs/heads/<ref>`` at the default branch head when absent."""
        context = f"ensure state ref {repo}@{ref}"
        ref_url = self._url(f"/repos/{repo_path}/git/ref/heads/{quote(ref, safe='/')}")
        response = self._send("GET", ref_url)
        if response.ok:
            payload = self._as_mapping(response, context)
            return _ref_sha(payload, context)
        if response.status != 404:
            self._raise_for_status(response, context)
        repo_payload = self._get_mapping(f"/repos/{repo_path}", context=f"get_repo {repo}")
        default_branch = repo_info(repo_payload, repo).default_branch
        base = self.get_ref(repo, f"refs/heads/{quote(default_branch, safe='/')}")
        base_sha = base.commit_sha or base.sha
        response = self._send(
            "POST",
            self._url(f"/repos/{repo_path}/git/refs"),
            body=self._json_body({"ref": f"refs/heads/{ref}", "sha": base_sha}),
            headers={"Content-Type": "application/json"},
            retry=False,
        )
        if response.status == 422:
            # Another writer created the branch between our read and write; use
            # whatever now exists (the contents CAS still protects the document).
            reread = self._send("GET", ref_url)
            self._raise_for_status(reread, context)
            return _ref_sha(self._as_mapping(reread, context), context)
        self._raise_for_status(response, context)
        return _ref_sha(self._as_mapping(response, context), context)

    @staticmethod
    def _validate_state_ref(ref: str) -> str:
        if (
            not isinstance(ref, str)
            or not ref
            or _BRANCH_RE.fullmatch(ref) is None
            or ref.startswith(("/", "."))
            or ref.endswith(("/", "."))
            or ".." in ref
            or "//" in ref
            or ref.startswith("refs/")
        ):
            raise ConfigError(f"malformed state ref {ref!r}; expected a branch name such as 'upstream-state'")
        return ref

    @staticmethod
    def _validate_ledger_content(content_b64: str) -> bytes:
        if not isinstance(content_b64, str) or not content_b64.strip():
            raise ConfigError("state ledger content must be a non-empty base64 string")
        try:
            # Tolerate line breaks (GitHub's own contents API wraps base64 output).
            return base64.b64decode("".join(content_b64.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConfigError("state ledger content is not valid base64") from exc


# --------------------------------------------------------------------------
# module-level helpers used above
# --------------------------------------------------------------------------
def _already_exists(response: Response) -> bool:
    payload = response.payload
    if isinstance(payload, Mapping):
        errors = payload.get("errors")
        if isinstance(errors, list):
            for error in errors:
                if isinstance(error, Mapping) and error.get("code") == "already_exists":
                    return True
        message = payload.get("message")
        if isinstance(message, str) and "already_exists" in message:
            return True
    return "already_exists" in response.text


def _label_colour(name: str) -> str:
    """Deterministic label colour so repeated runs converge on identical labels."""
    return hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:6]


def _ref_sha(payload: Mapping[str, Any], context: str) -> str:
    target = payload.get("object")
    sha = target.get("sha") if isinstance(target, Mapping) else None
    if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
        raise NetworkError(f"{context}: response has no valid object sha")
    return sha


__all__ = [
    "AdvisoryAccessError",
    "AdvisoryInfo",
    "CommitInfo",
    "COMPARE_COMMIT_LIMIT",
    "CompareResult",
    "GitHubClient",
    "IssueInfo",
    "LedgerRef",
    "MAX_PAGINATION_PAGES",
    "PER_PAGE",
    "RefInfo",
    "ReleaseInfo",
    "RepoInfo",
    "STATE_LEDGER_PATH",
    "STATE_REF",
    "TagInfo",
    "advisory_info",
    "assert_safe_target",
    "commit_info",
    "issue_info",
    "parse_link_header",
    "release_info",
    "repo_info",
    "resolve_token",
    "tag_info",
]

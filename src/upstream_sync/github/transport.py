"""HTTP transport primitives for the GitHub REST adapter (task U02).

This module is the *only* place in UpstreamSync that opens a socket.  It exposes
a tiny protocol (:class:`Transport`) so every test can answer from memory
(``tests/support/fake_github.py``) and so a future authenticated proxy could be
swapped in without touching :mod:`upstream_sync.github.api`.

Decisions recorded here
-----------------------
Fixed host
    :class:`UrllibTransport` only ever talks to ``https://api.github.com``.  Any
    other URL — including a redirect target — is refused with
    :class:`~upstream_sync.errors.PolicyError` *before* a connection is made.
    GitHub's own API redirects (a renamed repository stays on the same host) are
    followed; cross-host redirects are not.

API version pinning
    Every request pins ``X-GitHub-Api-Version: 2022-11-28``.  A *successful*
    response must echo ``X-GitHub-Api-Version-Selected``.  A missing echo header
    means the server did not honour the pin (an old GitHub Enterprise Server, or
    a proxy that strips headers), so response shapes are not guaranteed; the
    transport fails closed with :class:`~upstream_sync.errors.NetworkError`
    instead of guessing.  Error responses (4xx/5xx) are *not* subject to this
    check: their status is the load-bearing part, their body is not, and a
    missing header on a 404 must still surface as a 404 (an actionable
    "not found"), not as a transport failure.

Retries
    Retry policy deliberately does **not** live here.  :class:`GitHubClient`
    owns it (one policy owner, applies to every injected transport, and cannot
    accidentally double-retry a wrapped transport).  This module only classifies
    responses (:func:`is_retryable_response`, :func:`retry_after_delay`) and
    raises :class:`~upstream_sync.errors.NetworkError` for transport failures.

404 is not 401
    :class:`NotFoundError` is a distinct type with exit code 4 (a remote
    outcome), not 5 (authentication).  A missing repository or ref must never be
    reported as "bad credentials" and vice versa.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, runtime_checkable
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

from .. import __version__
from ..errors import EXIT_NETWORK, NetworkError, PolicyError, UpstreamSyncError

#: The single GitHub API host this tool is allowed to contact.
GITHUB_API_HOST = "api.github.com"
#: Base URL of the GitHub REST API.
GITHUB_API_BASE_URL = f"https://{GITHUB_API_HOST}"
#: The REST API version this adapter is written against.
GITHUB_API_VERSION = "2022-11-28"
#: Response header GitHub uses to confirm the selected API version.
API_VERSION_RESPONSE_HEADER = "x-github-api-version-selected"
#: ``Accept`` value for the v3 REST API.
ACCEPT_HEADER = "application/vnd.github+json"
#: GitHub requires a descriptive ``User-Agent`` on every request.
USER_AGENT = f"upstream-sync/{__version__}"
#: Socket timeout for a single request, in seconds.
DEFAULT_TIMEOUT_SECONDS = 30.0

_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate-limit",
    "abuse detection",
    "too many requests",
)


class NotFoundError(UpstreamSyncError):
    """The remote resource definitively does not exist (HTTP 404).

    Exit code 4 (remote communication outcome) rather than 5 (auth): a 404 is a
    definite answer, and treating it as a credential problem would send operators
    hunting for a token bug.  It is intentionally *not* a
    :class:`~upstream_sync.errors.NetworkError` subclass either, so a caller
    cannot mistake "does not exist" for "try again later".
    """

    exit_code = EXIT_NETWORK
    kind = "not-found"


class Headers(Mapping[str, str]):
    """Immutable, case-insensitive header mapping.

    HTTP header names are case-insensitive; GitHub is inconsistent about
    ``Link``/``link`` and ``Retry-After`` casing across endpoints and proxies, so
    lookups are normalized while the original spelling is preserved for
    diagnostics and for any future signing/verification code.
    """

    __slots__ = ("_by_lower", "_values")

    def __init__(self, values: Mapping[str, str] | Iterable[tuple[str, str]] = ()) -> None:
        self._values: dict[str, str] = dict(values)
        self._by_lower: dict[str, str] = {name.lower(): value for name, value in self._values.items()}

    def __getitem__(self, key: str) -> str:
        return self._by_lower[key.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Headers({self._values!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Headers):
            return self._by_lower == other._by_lower
        if isinstance(other, Mapping):
            return dict(self.items()) == {str(k).lower(): v for k, v in other.items()}
        return NotImplemented

    def __hash__(self) -> int:
        return hash(frozenset(self._by_lower.items()))


@dataclass(frozen=True, slots=True)
class Response:
    """One HTTP response: status, headers, parsed JSON payload and raw text.

    ``payload`` is the decoded JSON document (or ``None`` when the body is empty,
    is not JSON, or could not be decoded).  ``text`` keeps the raw body for
    diagnostics; error messages should use :meth:`text_snippet` so a hostile or
    enormous body cannot flood a log line.
    """

    status: int
    headers: Mapping[str, str] = field(default_factory=Headers)
    payload: Any = None
    text: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.headers, Headers):
            object.__setattr__(self, "headers", Headers(self.headers))

    def header(self, name: str, default: str | None = None) -> str | None:
        """Case-insensitive header lookup."""
        return self.headers.get(name, default)

    @property
    def ok(self) -> bool:
        """True for 2xx statuses."""
        return 200 <= self.status < 300

    def text_snippet(self, limit: int = 200) -> str:
        """Return whitespace-collapsed, truncated raw body text for diagnostics."""
        collapsed = " ".join(self.text.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[:limit] + "…"


@runtime_checkable
class Transport(Protocol):
    """Minimal HTTP seam: the real implementation and the test fake both match."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> Response:  # pragma: no cover - protocol definition
        ...


def is_pinned_api_url(url: str) -> bool:
    """True only for ``https://api.github.com[:443]/...`` with no userinfo.

    A strict netloc check matters for two reasons: a redirect or ``Link`` header
    must not be able to move the client to another host (or another port on the
    same host), and a token must never be smuggled into a URL's userinfo.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == GITHUB_API_HOST
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
    )


def _read_text(raw: Any) -> str:
    """Read a response-like object's body as text, tolerating missing/odd bodies."""
    if raw is None:
        return ""
    data = raw if isinstance(raw, bytes) else str(raw)
    return data.decode("utf-8", errors="replace")


def _normalise_headers(raw: Any) -> Headers:
    if raw is None:
        return Headers()
    items = raw.items() if hasattr(raw, "items") else raw
    return Headers((str(name), str(value)) for name, value in items)


def _parse_payload(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except ValueError:
        return None


class _SameHostRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Follow redirects only while they stay on the pinned GitHub API host."""

    def redirect_request(
        self,
        req: urllib_request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib_request.Request | None:
        if not is_pinned_api_url(newurl):
            target = urlsplit(newurl)
            raise PolicyError(
                "refusing to follow a redirect off the GitHub API host",
                detail=f"redirect target scheme={target.scheme!r} host={target.hostname!r}",
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(_SameHostRedirectHandler())


class UrllibTransport:
    """Real :class:`Transport` over :mod:`urllib.request`.

    ``opener`` is injectable so the transport's own contract (host pinning,
    version pinning, header defaults, error normalization) can be tested without
    a socket; production code uses the default opener.
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        base_url: str = GITHUB_API_BASE_URL,
        opener: Any | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or parsed.hostname != GITHUB_API_HOST:
            raise PolicyError(
                "the GitHub transport is pinned to https://api.github.com",
                detail=f"refusing base_url scheme={parsed.scheme!r} host={parsed.hostname!r}",
            )
        if timeout <= 0:
            raise PolicyError("the GitHub transport timeout must be positive", detail=f"timeout={timeout!r}")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._opener = opener if opener is not None else _default_opener()

    @property
    def base_url(self) -> str:
        return self._base_url

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> Response:
        self._validate_url(url)
        merged: dict[str, str] = {
            "Accept": ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        merged.update({str(name): str(value) for name, value in headers.items()})
        request = urllib_request.Request(url, data=body, headers=merged, method=method.upper())
        try:
            raw = self._opener.open(request, timeout=self._timeout)
        except urllib_error.HTTPError as exc:
            # urllib raises for every non-2xx; the HTTP status is a normal answer
            # for this layer, not a transport failure.
            text = _read_text(exc.read())
            return Response(
                status=int(exc.code),
                headers=_normalise_headers(exc.headers),
                payload=_parse_payload(text),
                text=text,
            )
        except (urllib_error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise NetworkError(
                f"GitHub request failed: {method.upper()} {self._path(url)}",
                detail=f"{type(exc).__name__}: {reason}",
            ) from exc
        status = getattr(raw, "status", None)
        if not isinstance(status, int):
            raise NetworkError(f"GitHub request returned no HTTP status: {method.upper()} {self._path(url)}")
        text = _read_text(raw.read())
        response = Response(
            status=status,
            headers=_normalise_headers(getattr(raw, "headers", None)),
            payload=_parse_payload(text),
            text=text,
        )
        if response.ok:
            self._require_api_version(response)
        return response

    def _require_api_version(self, response: Response) -> None:
        selected = response.header(API_VERSION_RESPONSE_HEADER)
        if selected is None:
            raise NetworkError(
                "GitHub did not report the selected API version",
                detail=(
                    f"{API_VERSION_RESPONSE_HEADER} is missing on a successful response; "
                    "the server likely predates the pinned API version (old GHES) or a proxy "
                    "strips headers, so response shapes cannot be trusted"
                ),
            )
        if selected != GITHUB_API_VERSION:
            raise NetworkError(
                "GitHub selected a different API version than requested",
                detail=f"requested {GITHUB_API_VERSION!r}, server selected {selected!r}",
            )

    def _validate_url(self, url: str) -> None:
        if not is_pinned_api_url(url):
            parsed = urlsplit(url)
            raise PolicyError(
                "refusing to call a non-GitHub URL",
                detail=f"scheme={parsed.scheme!r} host={parsed.hostname!r}",
            )

    def _path(self, url: str) -> str:
        parsed = urlsplit(url)
        return parsed.path or "/"


# --------------------------------------------------------------------------
# retry classification (the policy itself lives in GitHubClient)
# --------------------------------------------------------------------------
def _response_message(response: Response) -> str:
    payload = response.payload
    if isinstance(payload, Mapping):
        message = payload.get("message")
        if isinstance(message, str):
            return message
        errors = payload.get("errors")
        if isinstance(errors, list):
            return " ".join(str(item) for item in errors)
    return response.text


def is_rate_limited(response: Response) -> bool:
    """True for a primary/secondary rate-limit response.

    GitHub signals "slow down" with 429, or with a 403 whose body documents the
    rate limit / whose ``x-ratelimit-remaining`` is ``0``.  A plain 403 (missing
    scope, protected branch, no permission) is *not* rate limiting.
    """
    if response.status == 429:
        return True
    if response.status != 403:
        return False
    if response.header("x-ratelimit-remaining") == "0":
        return True
    message = _response_message(response).lower()
    return any(marker in message for marker in _RATE_LIMIT_MARKERS)


def is_retryable_response(response: Response) -> bool:
    """Retryable server-side responses: rate limits and 5xx."""
    return is_rate_limited(response) or response.status >= 500


def retry_after_delay(response: Response, *, now: float) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date) into seconds from ``now``.

    ``now`` is a Unix epoch timestamp (injectable so HTTP-date parsing is
    deterministic in tests).  Returns ``None`` when the header is absent or
    unparsable, and never a negative value.
    """
    raw = response.header("Retry-After")
    if not raw:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        return max(0.0, seconds)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return max(0.0, moment.timestamp() - now)
    except (OverflowError, OSError):  # pragma: no cover - absurd dates only
        return None


def format_http_date(timestamp: float) -> str:
    """Format an epoch timestamp as an HTTP-date (helper for fakes and tests)."""
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")


__all__ = [
    "ACCEPT_HEADER",
    "API_VERSION_RESPONSE_HEADER",
    "DEFAULT_TIMEOUT_SECONDS",
    "GITHUB_API_BASE_URL",
    "GITHUB_API_HOST",
    "GITHUB_API_VERSION",
    "Headers",
    "NotFoundError",
    "Response",
    "Transport",
    "UrllibTransport",
    "USER_AGENT",
    "format_http_date",
    "is_pinned_api_url",
    "is_rate_limited",
    "is_retryable_response",
    "retry_after_delay",
]

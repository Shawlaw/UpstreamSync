"""Unit tests for the GitHub transport primitives (task U02).

These tests never open a socket: :class:`UrllibTransport` accepts an injectable
opener, and the redirect handler can be exercised directly.
"""

from __future__ import annotations

import io
import json
from dataclasses import FrozenInstanceError
from email.message import Message
from urllib import error as urllib_error
from urllib.request import Request

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync.errors import AuthError, NetworkError, PolicyError
from upstream_sync.github.transport import (
    ACCEPT_HEADER,
    API_VERSION_RESPONSE_HEADER,
    DEFAULT_TIMEOUT_SECONDS,
    GITHUB_API_BASE_URL,
    GITHUB_API_VERSION,
    USER_AGENT,
    Headers,
    NotFoundError,
    Response,
    Transport,
    UrllibTransport,
    _SameHostRedirectHandler,
    format_http_date,
    is_rate_limited,
    is_retryable_response,
    retry_after_delay,
)

PAYLOAD = {"full_name": "Octo/Example"}


class StubResponse:
    """Minimal stand-in for ``http.client.HTTPResponse``."""

    def __init__(self, status: int, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.status = status
        self.headers = headers or {}
        self._body = body

    def read(self) -> bytes:
        return self._body


class StubOpener:
    """Records the prepared request and returns/raises a canned result."""

    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[Request, float | None]] = []

    def open(self, request: Request, timeout: float | None = None) -> object:
        self.calls.append((request, timeout))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _versioned_ok(payload: dict[str, str] | None = None) -> StubResponse:
    body = PAYLOAD if payload is None else payload
    return StubResponse(
        200,
        {API_VERSION_RESPONSE_HEADER: GITHUB_API_VERSION, "Content-Type": "application/json"},
        json.dumps(body).encode(),
    )


def _transport(result: object) -> tuple[UrllibTransport, StubOpener]:
    opener = StubOpener(result)
    return UrllibTransport(opener=opener), opener


def _request_header(request: Request, name: str) -> str | None:
    for key, value in request.header_items():
        if key.lower() == name.lower():
            return value
    return None


# --------------------------------------------------------------------------
# Headers / Response value objects
# --------------------------------------------------------------------------
def test_u02_headers_are_case_insensitive() -> None:
    headers = Headers({"Content-Type": "application/json", "LINK": '<x>; rel="next"'})
    assert headers["content-type"] == "application/json"
    assert headers["Link"] == '<x>; rel="next"'
    assert headers["link"] == '<x>; rel="next"'
    assert "CONTENT-TYPE" in headers
    assert headers.get("missing", "fallback") == "fallback"
    # Original spelling is preserved for diagnostics.
    assert "LINK" in list(headers)
    assert Headers({"link": "a"}) == Headers({"LiNk": "a"})


def test_u02_response_is_frozen_and_normalises_headers() -> None:
    response = Response(200, {"Link": '<x>; rel="next"'}, {"a": 1}, "raw body")
    assert response.ok is True
    assert response.header("link") == '<x>; rel="next"'
    assert response.payload == {"a": 1}
    with pytest.raises(FrozenInstanceError):
        response.status = 500  # type: ignore[misc]
    assert Response(404, {}, None, "").ok is False


def test_u02_response_text_snippet_is_bounded() -> None:
    response = Response(500, {}, None, "a\n\n b   c" + "x" * 500)
    snippet = response.text_snippet(limit=10)
    assert snippet.startswith("a b c")
    assert len(snippet) <= 11  # 10 characters plus the ellipsis marker
    assert Response(200, {}, None, " short  body ").text_snippet() == "short body"


# --------------------------------------------------------------------------
# UrllibTransport contract
# --------------------------------------------------------------------------
def test_u02_transport_is_structural() -> None:
    transport, _opener = _transport(_versioned_ok())
    assert isinstance(transport, Transport)
    assert isinstance(FakeTransport(FakeGitHub()), Transport)


def test_u02_urllib_transport_sends_pinned_headers_and_body() -> None:
    transport, opener = _transport(_versioned_ok())
    response = transport.request(
        "post",
        f"{GITHUB_API_BASE_URL}/repos/Octo/Example/issues",
        {"Content-Type": "application/json", "Authorization": "Bearer secret"},
        b'{"title":"x"}',
    )
    assert response.status == 200
    assert response.payload == PAYLOAD
    assert len(opener.calls) == 1
    request, timeout = opener.calls[0]
    assert request.get_method() == "POST"
    assert request.data == b'{"title":"x"}'
    assert timeout == DEFAULT_TIMEOUT_SECONDS
    assert _request_header(request, "Accept") == ACCEPT_HEADER
    assert _request_header(request, "X-GitHub-Api-Version") == GITHUB_API_VERSION
    assert _request_header(request, "User-Agent") == USER_AGENT
    assert _request_header(request, "Content-Type") == "application/json"
    assert _request_header(request, "Authorization") == "Bearer secret"


def test_u02_urllib_transport_pins_the_host() -> None:
    transport, opener = _transport(_versioned_ok())
    for url in (
        "https://example.com/repos/Octo/Example",
        "http://api.github.com/repos/Octo/Example",
        "https://api.github.com:8443/repos/Octo/Example",
        "https://user:password@api.github.com/repos/Octo/Example",
    ):
        with pytest.raises(PolicyError, match="non-GitHub"):
            transport.request("GET", url, {}, None)
    assert opener.calls == []


def test_u02_urllib_transport_rejects_bad_configuration() -> None:
    with pytest.raises(PolicyError, match="pinned"):
        UrllibTransport(base_url="https://ghe.example.com")
    with pytest.raises(PolicyError, match="timeout"):
        UrllibTransport(timeout=0)


def test_u02_urllib_transport_requires_api_version_echo() -> None:
    transport, _opener = _transport(StubResponse(200, {"Content-Type": "application/json"}, b"{}"))
    with pytest.raises(NetworkError, match="selected API version"):
        transport.request("GET", f"{GITHUB_API_BASE_URL}/repos/Octo/Example", {}, None)
    wrong = StubResponse(200, {API_VERSION_RESPONSE_HEADER: "2019-01-01"}, b"{}")
    transport, _opener = _transport(wrong)
    with pytest.raises(NetworkError, match="different API version"):
        transport.request("GET", f"{GITHUB_API_BASE_URL}/repos/Octo/Example", {}, None)


def test_u02_urllib_transport_returns_error_status_without_version_echo() -> None:
    body = b'{"message": "Not Found"}'
    message = Message()
    message["Content-Type"] = "application/json"
    error = urllib_error.HTTPError(
        f"{GITHUB_API_BASE_URL}/repos/Octo/Missing", 404, "Not Found", message, io.BytesIO(body)
    )
    transport, _opener = _transport(error)
    response = transport.request("GET", f"{GITHUB_API_BASE_URL}/repos/Octo/Missing", {}, None)
    # A 404 must stay a 404 (actionable) even when the API-version header is absent.
    assert response.status == 404
    assert response.payload == {"message": "Not Found"}
    assert response.text == body.decode()


def test_u02_urllib_transport_wraps_transport_errors() -> None:
    transport, _opener = _transport(urllib_error.URLError("connection refused"))
    with pytest.raises(NetworkError) as excinfo:
        transport.request("GET", f"{GITHUB_API_BASE_URL}/repos/Octo/Example", {}, None)
    error = excinfo.value
    assert "GET /repos/Octo/Example" in str(error)
    assert "connection refused" in (error.detail or "")


def test_u02_urllib_transport_rejects_missing_status() -> None:
    class NoStatus:
        headers: dict[str, str] = {}

        def read(self) -> bytes:
            return b""

    transport, _opener = _transport(NoStatus())
    with pytest.raises(NetworkError, match="no HTTP status"):
        transport.request("GET", f"{GITHUB_API_BASE_URL}/repos/Octo/Example", {}, None)


def test_u02_redirect_handler_stays_on_github_host() -> None:
    handler = _SameHostRedirectHandler()
    request = Request(f"{GITHUB_API_BASE_URL}/repos/Octo/Example")
    headers = Message()
    with pytest.raises(PolicyError, match="redirect"):
        handler.redirect_request(request, None, 302, "Found", headers, "https://evil.example/x")
    followed = handler.redirect_request(
        request, None, 302, "Found", headers, f"{GITHUB_API_BASE_URL}/repositories/123"
    )
    assert followed is not None
    assert followed.full_url == f"{GITHUB_API_BASE_URL}/repositories/123"


# --------------------------------------------------------------------------
# retry classification helpers
# --------------------------------------------------------------------------
def test_u02_retry_after_parses_seconds_and_http_dates() -> None:
    now = 1_700_000_000.0
    assert retry_after_delay(Response(429, {"Retry-After": "0"}, None), now=now) == 0.0
    assert retry_after_delay(Response(429, {"retry-after": "7"}, None), now=now) == 7.0
    assert retry_after_delay(Response(429, {"Retry-After": "-5"}, None), now=now) == 0.0
    future = format_http_date(now + 5)
    assert retry_after_delay(Response(429, {"Retry-After": future}, None), now=now) == pytest.approx(
        5.0, abs=1.0
    )
    past = format_http_date(now - 60)
    assert retry_after_delay(Response(429, {"Retry-After": past}, None), now=now) == 0.0
    assert retry_after_delay(Response(429, {"Retry-After": "not a date"}, None), now=now) is None
    assert retry_after_delay(Response(429, {}, None), now=now) is None


def test_u02_rate_limit_classification() -> None:
    assert is_rate_limited(Response(429, {}, {"message": "slow down"}))
    assert is_rate_limited(Response(403, {}, {"message": "You have exceeded a secondary rate limit"}))
    assert is_rate_limited(Response(403, {"x-ratelimit-remaining": "0"}, {"message": "Forbidden"}))
    assert not is_rate_limited(Response(403, {}, {"message": "Resource not accessible by integration"}))
    assert not is_rate_limited(Response(401, {}, {"message": "Bad credentials"}))
    assert is_retryable_response(Response(500, {}, None))
    assert is_retryable_response(Response(502, {}, None))
    assert is_retryable_response(Response(429, {}, None))
    assert not is_retryable_response(Response(404, {}, None))
    assert not is_retryable_response(Response(200, {}, None))


def test_u02_not_found_is_distinct_from_auth() -> None:
    error = NotFoundError("missing")
    assert error.exit_code == 4
    assert error.kind == "not-found"
    assert not isinstance(error, AuthError)
    assert not isinstance(error, NetworkError)


def test_u02_format_http_date_round_trips() -> None:
    import email.utils

    moment = email.utils.parsedate_to_datetime(format_http_date(1_700_000_000.0))
    assert moment.timestamp() == 1_700_000_000.0

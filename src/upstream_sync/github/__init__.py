"""GitHub REST adapter: HTTP transport plus a typed, paginated client.

Only this package may perform network I/O (``docs/architecture.md`` §Layering).
``transport`` owns the socket and the fixed-host/API-version rules; ``api`` owns
authentication, retries, pagination, typed value objects and the read/write
surface used by later tasks.
"""

from __future__ import annotations

from .api import (
    AdvisoryAccessError,
    AdvisoryInfo,
    CommitInfo,
    CompareResult,
    GitHubClient,
    IssueInfo,
    LedgerRef,
    RefInfo,
    ReleaseInfo,
    RepoInfo,
    TagInfo,
    assert_safe_target,
    parse_link_header,
    resolve_token,
)
from .transport import (
    ACCEPT_HEADER,
    API_VERSION_RESPONSE_HEADER,
    GITHUB_API_BASE_URL,
    GITHUB_API_HOST,
    GITHUB_API_VERSION,
    USER_AGENT,
    Headers,
    NotFoundError,
    Response,
    Transport,
    UrllibTransport,
    is_pinned_api_url,
    is_rate_limited,
    is_retryable_response,
    retry_after_delay,
)

__all__ = [
    "ACCEPT_HEADER",
    "API_VERSION_RESPONSE_HEADER",
    "GITHUB_API_BASE_URL",
    "GITHUB_API_HOST",
    "GITHUB_API_VERSION",
    "USER_AGENT",
    "AdvisoryAccessError",
    "AdvisoryInfo",
    "CommitInfo",
    "CompareResult",
    "GitHubClient",
    "Headers",
    "IssueInfo",
    "LedgerRef",
    "NotFoundError",
    "RefInfo",
    "ReleaseInfo",
    "RepoInfo",
    "Response",
    "TagInfo",
    "Transport",
    "UrllibTransport",
    "assert_safe_target",
    "is_pinned_api_url",
    "is_rate_limited",
    "is_retryable_response",
    "parse_link_header",
    "resolve_token",
    "retry_after_delay",
]

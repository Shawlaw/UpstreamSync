"""End-to-end tests for :class:`GitHubClient` against the in-memory fake (U02).

Covers the U02 acceptance criteria — mock pagination, 429/403/404 handling,
compare truncation reporting, private->public rejection — plus token hygiene and
ledger CAS.  No socket is ever opened: every client is built on ``FakeTransport``.
"""

from __future__ import annotations

import base64
import subprocess
import time
import traceback
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport, fake_sha

from upstream_sync.errors import (
    AuthError,
    ConfigError,
    NetworkError,
    PolicyError,
    StateError,
    UpstreamSyncError,
)
from upstream_sync.github.api import (
    MAX_PAGINATION_PAGES,
    STATE_LEDGER_PATH,
    AdvisoryAccessError,
    GitHubClient,
    assert_safe_target,
    parse_link_header,
    resolve_token,
)
from upstream_sync.github.transport import NotFoundError, Response, format_http_date

#: The fake token used everywhere; deliberately not credential-shaped so the
#: repository secret scan (and `test_u02_no_credential_shaped_strings_in_tests`)
#: stays quiet.  The leak tests assert this exact value never escapes.
TOKEN = "not-a-real-token"


def _client(
    fake: FakeGitHub, *, sleeps: list[float] | None = None, token: str | None = TOKEN, **options: Any
):
    kwargs: dict[str, Any] = {
        "sleep": sleeps.append if sleeps is not None else (lambda _delay: None),
        "rand": lambda: 1.0,
        "max_attempts": 3,
        "base_backoff": 1.0,
        "max_backoff": 30.0,
    }
    kwargs.update(options)
    return GitHubClient(token, transport=FakeTransport(fake), **kwargs)


def _release(tag: str = "v1.0.0", release_id: int = 1) -> dict[str, Any]:
    return {
        "id": release_id,
        "tag_name": tag,
        "name": tag,
        "draft": False,
        "prerelease": False,
        "published_at": "2024-01-01T00:00:00Z",
        "html_url": f"https://github.com/Octo/Example/releases/tag/{tag}",
        "body": "",
    }


def _advisory(ghsa_id: str) -> dict[str, Any]:
    return {
        "ghsa_id": ghsa_id,
        "cve_id": None,
        "summary": "Synthetic advisory",
        "severity": "high",
        "published_at": "2024-01-01T00:00:00Z",
        "updated_at": "2024-01-02T00:00:00Z",
        "html_url": f"https://github.com/Octo/Example/security/advisories/{ghsa_id}",
        "withdrawn_at": None,
    }


# --------------------------------------------------------------------------
# pagination (acceptance: mock pagination)
# --------------------------------------------------------------------------
def test_u02_pagination_follows_three_pages() -> None:
    fake = FakeGitHub(page_size=2)
    repo = fake.add_repo("Octo/Example")
    for index in range(1, 6):
        repo.add_release(f"v{index}.0.0", release_id=index)
    client = _client(fake)

    releases = list(client.iter_releases("Octo/Example"))

    assert [release.tag_name for release in releases] == [f"v{index}.0.0" for index in range(1, 6)]
    assert len(fake.requests) == 3
    assert [request.param("per_page") for request in fake.requests] == ["100", "100", "100"]
    # Page 1 is the bare URL; Link rel="next" drives pages 2 and 3.
    assert [request.param("page") for request in fake.requests] == [None, "2", "3"]


def test_u02_pagination_handles_empty_pages() -> None:
    fake = FakeGitHub()
    first = _release("a")
    second = _release("b", 2)
    fake.paginate_pages("GET", "/repos/Octo/Example/releases", [[], [first], [], [second]])
    client = _client(fake)

    releases = list(client.iter_releases("Octo/Example"))

    assert [release.tag_name for release in releases] == ["a", "b"]
    assert len(fake.requests) == 4


def test_u02_pagination_loop_is_an_error_not_a_hang() -> None:
    fake = FakeGitHub()
    fake.link_loop("GET", "/repos/Octo/Example/releases", [])
    client = _client(fake)

    with pytest.raises(NetworkError, match="loop"):
        list(client.iter_releases("Octo/Example"))
    # The repeated URL is detected before a third request is sent.
    assert len(fake.requests) == 2


def test_u02_pagination_link_off_host_is_refused() -> None:
    fake = FakeGitHub()

    def handler(request: Any) -> Response:
        return Response(
            status=200,
            headers={"Link": '<https://evil.example/steal?page=2>; rel="next"'},
            payload=[],
        )

    fake.route("GET", "/repos/Octo/Example/releases", handler)
    client = _client(fake)

    with pytest.raises(PolicyError, match="pagination link"):
        list(client.iter_releases("Octo/Example"))
    assert len(fake.requests) == 1


def test_u02_parse_link_header_ignores_commas_inside_urls() -> None:
    header = (
        '<https://api.github.com/x?page=2>; rel="next", '
        '<https://api.github.com/x?filter=a,b&page=5>; rel="last"'
    )
    links = parse_link_header(header)
    assert links["next"] == "https://api.github.com/x?page=2"
    assert links["last"] == "https://api.github.com/x?filter=a,b&page=5"
    assert parse_link_header("") == {}


# --------------------------------------------------------------------------
# 429 / secondary rate limit / 403 / 401 / 404 / 5xx
# --------------------------------------------------------------------------
def test_u02_429_retry_after_delta_seconds_is_retried() -> None:
    fake = FakeGitHub()
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example/releases",
        (429, {"message": "API rate limit exceeded"}, {"Retry-After": "0"}),
        (200, [_release()]),
    )
    client = _client(fake, sleeps=sleeps)

    releases = list(client.iter_releases("Octo/Example"))

    assert [release.tag_name for release in releases] == ["v1.0.0"]
    assert len(fake.requests) == 2
    assert sleeps == [0.0]


def test_u02_429_retry_after_http_date_is_retried() -> None:
    fake = FakeGitHub()
    sleeps: list[float] = []
    now = 1_700_000_000.0
    fake.queue(
        "GET",
        "/repos/Octo/Example/releases",
        (429, {"message": "API rate limit exceeded"}, {"Retry-After": format_http_date(now + 5)}),
        (200, [_release()]),
    )
    client = _client(fake, sleeps=sleeps, clock=lambda: now)

    assert list(client.iter_releases("Octo/Example"))
    assert len(fake.requests) == 2
    assert sleeps == pytest.approx([5.0])


def test_u02_retry_after_is_capped_by_max_backoff() -> None:
    fake = FakeGitHub()
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example/releases",
        (429, {"message": "API rate limit exceeded"}, {"Retry-After": "3600"}),
        (200, [_release()]),
    )
    client = _client(fake, sleeps=sleeps, max_attempts=2, max_backoff=10.0)

    assert list(client.iter_releases("Octo/Example"))
    assert sleeps == [10.0]


def test_u02_exhausted_429_raises_network_error() -> None:
    fake = FakeGitHub()
    sleeps: list[float] = []
    fake.queue("GET", "/repos/Octo/Example", (429, {"message": "API rate limit exceeded"}))
    client = _client(fake, sleeps=sleeps, max_attempts=3)

    with pytest.raises(NetworkError) as excinfo:
        client.get_repo("Octo/Example")

    assert "after 3 attempt" in str(excinfo.value)
    assert len(fake.requests) == 3
    assert len(sleeps) == 2


def test_u02_secondary_rate_limit_403_is_retried() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example",
        (
            403,
            {"message": "You have exceeded a secondary rate limit. Please wait a few minutes."},
            {"x-ratelimit-remaining": "0"},
        ),
        (200, repo.api_payload()),
    )
    client = _client(fake, sleeps=sleeps)

    info = client.get_repo("Octo/Example")

    assert info.full_name == "Octo/Example"
    assert len(fake.requests) == 2
    assert sleeps  # a backoff was applied before the retry


def test_u02_plain_403_is_an_auth_error_and_is_not_retried() -> None:
    fake = FakeGitHub()
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example",
        (403, {"message": "Resource not accessible by integration"}),
    )
    client = _client(fake, sleeps=sleeps)

    with pytest.raises(AuthError) as excinfo:
        client.get_repo("Octo/Example")

    assert not isinstance(excinfo.value, NotFoundError)
    assert len(fake.requests) == 1
    assert sleeps == []


def test_u02_401_is_an_auth_error() -> None:
    fake = FakeGitHub()
    fake.queue("GET", "/repos/Octo/Example", (401, {"message": "Bad credentials"}))
    client = _client(fake)

    with pytest.raises(AuthError, match="rejected the credentials"):
        client.get_repo("Octo/Example")
    assert len(fake.requests) == 1


def test_u02_404_is_not_found_and_not_auth() -> None:
    fake = FakeGitHub()
    client = _client(fake)

    with pytest.raises(NotFoundError) as excinfo:
        client.get_repo("Octo/Missing")

    error = excinfo.value
    assert not isinstance(error, AuthError)
    assert isinstance(error, UpstreamSyncError)
    assert error.exit_code == 4
    assert error.kind == "not-found"
    assert len(fake.requests) == 1


def test_u02_500_twice_then_200_succeeds() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example",
        (500, {"message": "boom"}),
        (500, {"message": "boom"}),
        (200, repo.api_payload()),
    )
    client = _client(fake, sleeps=sleeps, max_attempts=4)

    info = client.get_repo("Octo/Example")

    assert info.full_name == "Octo/Example"
    assert len(fake.requests) == 3
    assert len(sleeps) == 2


def test_u02_500_forever_raises_network_error_after_bound() -> None:
    fake = FakeGitHub()
    fake.queue("GET", "/repos/Octo/Example", (500, {"message": "boom"}))
    client = _client(fake, max_attempts=3)

    with pytest.raises(NetworkError, match="after 3 attempt"):
        client.get_repo("Octo/Example")
    assert len(fake.requests) == 3


def test_u02_network_errors_are_retried_then_reported() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    sleeps: list[float] = []
    fake.queue(
        "GET",
        "/repos/Octo/Example",
        NetworkError("connection reset by peer"),
        NetworkError("connection reset by peer"),
        (200, repo.api_payload()),
    )
    client = _client(fake, sleeps=sleeps, max_attempts=3)

    assert client.get_repo("Octo/Example").full_name == "Octo/Example"
    assert len(fake.requests) == 3
    assert len(sleeps) == 2


def test_u02_post_is_never_retried_blindly() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    fake.queue("POST", "/repos/Octo/Target/issues", (500, {"message": "boom"}))
    client = _client(fake, max_attempts=5)

    with pytest.raises(NetworkError):
        client.create_issue("Octo/Target", title="t", labels=[])

    posts = [request for request in fake.requests if request.method == "POST"]
    assert len(posts) == 1


# --------------------------------------------------------------------------
# compare truncation (acceptance: truncation)
# --------------------------------------------------------------------------
def test_u02_compare_truncation_is_reported() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    repo.add_chain(300)
    root = next(iter(repo.commits))
    head = repo.head
    assert head is not None
    client = _client(fake)

    result = client.compare("Octo/Example", root, head)

    assert result.total_commits == 300
    assert len(result.commits) == 250
    assert result.truncated is True
    assert result.status == "ahead"
    assert result.ahead_by == 300
    assert result.behind_by == 0


def test_u02_compare_complete_range_is_not_truncated() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    repo.add_chain(3)
    root = next(iter(repo.commits))
    head = repo.head
    assert head is not None
    client = _client(fake)

    result = client.compare("Octo/Example", root, head)

    assert result.total_commits == 3
    assert len(result.commits) == 3
    assert result.truncated is False
    assert [commit.message_first_line for commit in result.commits] == ["commit 1", "commit 2", "commit 3"]
    assert result.commits[0].parents == (root,)
    assert result.commits[0].author_login == "octocat"
    assert result.files_changed_count == 0


def test_u02_compare_without_total_commits_fails_closed() -> None:
    fake = FakeGitHub()
    fake.queue(
        "GET",
        "/repos/Octo/Example/compare/{spec:path}",
        (200, {"status": "ahead", "ahead_by": 2, "behind_by": 0, "commits": [], "files": []}),
    )
    client = _client(fake)

    with pytest.raises(NetworkError, match="total_commits"):
        client.compare("Octo/Example", "a" * 40, "b" * 40)


# --------------------------------------------------------------------------
# visibility policy (acceptance: private->public reject)
# --------------------------------------------------------------------------
def test_u02_private_to_public_is_rejected() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Upstream", visibility="private")
    fake.add_repo("Octo/Target", visibility="public")
    client = _client(fake)

    upstream = client.get_repo("Octo/Upstream")
    target = client.get_repo("Octo/Target")

    with pytest.raises(PolicyError, match="private upstream data"):
        assert_safe_target(upstream, target)
    # The static method is the same policy (and is what issue_writer will call).
    with pytest.raises(PolicyError):
        client.assert_safe_target(upstream, target)


def test_u02_unknown_visibility_fails_closed() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Unknown", visibility=None)
    fake.add_repo("Octo/Public", visibility="public")
    client = _client(fake)

    unknown = client.get_repo("Octo/Unknown")
    assert unknown.visibility is None
    with pytest.raises(PolicyError, match="upstream visibility is unknown"):
        assert_safe_target(unknown, client.get_repo("Octo/Public"))
    with pytest.raises(PolicyError, match="target visibility is unknown"):
        assert_safe_target(client.get_repo("Octo/Public"), unknown)


def test_u02_private_to_private_is_allowed() -> None:
    private = client_repo_info(FakeGitHub(), "Octo/A", "private")
    also_private = client_repo_info(FakeGitHub(), "Octo/B", "private")
    assert_safe_target(private, also_private)  # no exception


def test_u02_public_to_public_is_allowed() -> None:
    public = client_repo_info(FakeGitHub(), "Octo/A", "public")
    also_public = client_repo_info(FakeGitHub(), "Octo/B", "public")
    assert_safe_target(public, also_public)


def test_u02_public_to_private_is_allowed() -> None:
    public = client_repo_info(FakeGitHub(), "Octo/Upstream", "public")
    private = client_repo_info(FakeGitHub(), "Octo/Target", "private")
    assert_safe_target(public, private)


def client_repo_info(fake: FakeGitHub, full_name: str, visibility: str):
    fake.add_repo(full_name, visibility=visibility)
    return _client(fake).get_repo(full_name)


# --------------------------------------------------------------------------
# token hygiene
# --------------------------------------------------------------------------
def test_u02_token_never_leaks_in_errors_or_repr() -> None:
    cases: dict[str, Any] = {
        "401": (401, {"message": "Bad credentials"}),
        "429": (429, {"message": "API rate limit exceeded"}),
        "network": NetworkError("connection reset by peer"),
    }
    for label, response in cases.items():
        fake = FakeGitHub()
        fake.queue("GET", "/repos/Octo/Example", response)
        client = _client(fake, max_attempts=2)
        with pytest.raises(UpstreamSyncError) as excinfo:
            client.get_repo("Octo/Example")
        error = excinfo.value
        texts = [error.message, error.detail or "", str(error), repr(error), repr(client), str(client)]
        for text in texts:
            assert TOKEN not in text, f"{label}: token leaked in {text!r}"
        # The only place the token may appear is the Authorization header.
        for request in fake.requests:
            assert TOKEN not in request.url
            for name, value in request.headers.items():
                if name.lower() != "authorization":
                    assert TOKEN not in value, f"{label}: token leaked into header {name!r}"


def test_u02_create_issue_sends_token_only_in_authorization_header() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)

    issue = client.create_issue("Octo/Target", title="Port upstream", body="body", labels=["upstream-sync"])

    assert issue.number == 1
    posts = [request for request in fake.requests if request.method == "POST"]
    assert len(posts) == 1
    post = posts[0]
    assert post.header("Authorization") == f"Bearer {TOKEN}"
    for request in fake.requests:
        assert TOKEN not in request.url
        assert TOKEN not in (request.body or b"").decode("utf-8", "replace")
        for name, value in request.headers.items():
            if name.lower() == "authorization":
                continue
            assert TOKEN not in value, f"token leaked into header {name!r}"
    payload = post.json()
    assert payload["title"] == "Port upstream"
    assert payload["body"] == "body"
    assert payload["labels"] == ["upstream-sync"]


def test_u02_writes_require_a_token_before_any_request() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake, token=None, token_resolver=lambda: None)
    assert client.has_token is False

    with pytest.raises(AuthError, match="create an issue"):
        client.create_issue("Octo/Target", title="t", labels=[])
    with pytest.raises(AuthError, match="create labels"):
        client.ensure_labels("Octo/Target", ["l"])
    with pytest.raises(AuthError, match="read the state ledger"):
        client.read_state_ledger("Octo/Target")
    with pytest.raises(AuthError, match="write the state ledger"):
        client.write_state_ledger(
            "Octo/Target", content_b64=base64.b64encode(b"{}").decode(), expected_sha=None, message="m"
        )
    assert fake.requests == []


def test_u02_token_resolution_order() -> None:
    calls: list[tuple[Any, Any]] = []

    def runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args=["gh"], returncode=0, stdout="cli-token\n", stderr="")

    assert resolve_token({"GITHUB_TOKEN": "env-primary", "GH_TOKEN": "env-secondary"}, runner=runner) == (
        "env-primary"
    )
    assert calls == []
    assert resolve_token({"GH_TOKEN": "env-secondary"}, runner=runner) == "env-secondary"
    assert calls == []
    assert resolve_token({}, runner=runner) == "cli-token"
    argv, kwargs = calls[0]
    assert argv[0] == ["gh", "auth", "token", "--hostname", "github.com"]
    assert kwargs["shell"] is False
    assert kwargs["capture_output"] is True
    failed = subprocess.CompletedProcess(args=["gh"], returncode=1, stdout="", stderr="not logged in")
    assert resolve_token({}, runner=lambda *args, **kwargs: failed) is None

    def missing(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("gh")

    assert resolve_token({}, runner=missing) is None


# --------------------------------------------------------------------------
# repository / ref / commit identity
# --------------------------------------------------------------------------
def test_u02_get_repo_uses_canonical_api_casing() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Example")
    client = _client(fake)

    info = client.get_repo("octo/example")

    assert info.full_name == "Octo/Example"
    assert info.visibility == "public"
    assert info.default_branch == "main"
    assert info.is_fork is False
    assert info.parent_full_name is None
    assert fake.requests[0].path == "/repos/octo/example"


def test_u02_get_repo_reports_fork_parent() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Fork", parent_full_name="Octo/Upstream")
    info = _client(fake).get_repo("Octo/Fork")
    assert info.is_fork is True
    assert info.parent_full_name == "Octo/Upstream"


def test_u02_get_ref_default_resolves_default_branch() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example", default_branch="trunk")
    client = _client(fake)

    ref = client.get_ref("Octo/Example", "default")

    assert ref.ref == "refs/heads/trunk"
    assert ref.object_type == "commit"
    assert ref.sha == ref.commit_sha == repo.head
    paths = [request.path for request in fake.requests]
    assert paths == ["/repos/Octo/Example", "/repos/Octo/Example/git/ref/heads/trunk"]


def test_u02_get_ref_annotated_tag_is_peeled_to_commit() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    tag_sha = repo.add_annotated_tag("v1.0.0")
    client = _client(fake)

    ref = client.get_ref("Octo/Example", "refs/tags/v1.0.0")

    assert ref.object_type == "tag"
    assert ref.sha == tag_sha
    assert ref.commit_sha == repo.head
    assert ref.ref == "refs/tags/v1.0.0"


def test_u02_get_commit_validates_input_and_returns_metadata() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    client = _client(fake)

    commit = client.get_commit("Octo/Example", repo.head)
    assert commit.sha == repo.head
    assert commit.message_first_line == "initial commit"
    assert commit.parents == ()
    assert commit.author_login == "octocat"

    with pytest.raises(ConfigError):
        client.get_commit("Octo/Example", "HEAD")
    with pytest.raises(ConfigError):
        client.get_commit("Octo/Example", "../main")


def test_u02_malformed_repository_names_are_rejected() -> None:
    fake = FakeGitHub()
    client = _client(fake)
    for bad in ["Octo", "Octo/Example/extra", "Octo/Exa mple", "", "../../etc/passwd"]:
        with pytest.raises(ConfigError):
            client.get_repo(bad)
    assert fake.requests == []


def test_u02_release_and_tag_parsing() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Example")
    repo.add_release("v1.0.0", release_id=7, name="Release one", draft=True, prerelease=True, body="notes")
    repo.add_tag("v1.0.0")
    client = _client(fake)

    release = next(client.iter_releases("Octo/Example"))
    assert release.id == 7
    assert release.tag_name == "v1.0.0"
    assert release.name == "Release one"
    assert release.draft is True
    assert release.prerelease is True
    assert release.body == "notes"

    tag = next(client.iter_tags("Octo/Example"))
    assert tag.name == "v1.0.0"
    assert tag.commit_sha == repo.head


def test_u02_repo_payload_without_full_name_fails_closed() -> None:
    fake = FakeGitHub()
    fake.queue("GET", "/repos/Octo/Example", (200, {"default_branch": "main"}))
    with pytest.raises(NetworkError, match="full_name"):
        _client(fake).get_repo("Octo/Example")


# --------------------------------------------------------------------------
# advisories / issues
# --------------------------------------------------------------------------
def test_u02_advisory_404_is_a_typed_error_not_an_empty_list() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Private", visibility="private")
    fake.queue("GET", "/repos/Octo/Private/security-advisories", (404, {"message": "Not Found"}))
    client = _client(fake)

    with pytest.raises(AdvisoryAccessError, match="not accessible") as excinfo:
        list(client.iter_advisories("Octo/Private"))

    assert isinstance(excinfo.value, AuthError)
    assert excinfo.value.exit_code == 5


def test_u02_advisories_empty_when_endpoint_works() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Example")
    client = _client(fake)
    assert list(client.iter_advisories("Octo/Example")) == []


def test_u02_advisories_are_paginated() -> None:
    fake = FakeGitHub(page_size=2)
    repo = fake.add_repo("Octo/Example")
    for index in range(1, 4):
        repo.add_advisory(f"GHSA-{index:04d}-aaaa-bbbb")
    client = _client(fake)

    advisories = list(client.iter_advisories("Octo/Example"))

    assert [advisory.ghsa_id for advisory in advisories] == [
        "GHSA-0001-aaaa-bbbb",
        "GHSA-0002-aaaa-bbbb",
        "GHSA-0003-aaaa-bbbb",
    ]
    assert len(fake.requests) == 2


def test_u02_issues_are_paginated_and_pull_requests_are_visible() -> None:
    fake = FakeGitHub(page_size=2)
    repo = fake.add_repo("Octo/Example")
    repo.add_issue(number=1, title="open issue", state="open")
    repo.add_issue(number=2, title="closed issue", state="closed", closed_at="2024-02-01T00:00:00Z")
    repo.add_issue(number=3, title="a pull request", state="open", pull_request=True)
    client = _client(fake)

    everything = list(client.iter_issues("Octo/Example"))
    assert [issue.number for issue in everything] == [1, 2, 3]
    assert [issue.is_pull_request for issue in everything] == [False, False, True]
    assert len(fake.requests) == 2
    assert fake.requests[0].param("state") == "all"
    assert fake.requests[0].param("per_page") == "100"

    closed = list(client.iter_issues("Octo/Example", "closed"))
    assert [issue.number for issue in closed] == [2]
    assert fake.requests[-1].param("state") == "closed"

    with pytest.raises(ConfigError):
        client.iter_issues("Octo/Example", "archived")


# --------------------------------------------------------------------------
# labels / issues writes
# --------------------------------------------------------------------------
def test_u02_ensure_labels_is_idempotent() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Target")
    repo.add_label("existing")
    client = _client(fake)

    created = client.ensure_labels("Octo/Target", ["existing", "new-label"])
    assert created == ("new-label",)
    assert {label["name"] for label in repo.labels} == {"existing", "new-label"}

    assert client.ensure_labels("Octo/Target", ["existing", "new-label"]) == ()
    posts = [request for request in fake.requests if request.method == "POST"]
    assert len(posts) == 1
    assert posts[0].json()["name"] == "new-label"
    assert posts[0].json()["color"] == posts[0].json()["color"].lower()


def test_u02_ensure_labels_treats_concurrent_create_as_reused() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    fake.queue(
        "POST",
        "/repos/Octo/Target/labels",
        (
            422,
            {
                "message": "Validation Failed",
                "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
            },
        ),
    )
    client = _client(fake)

    assert client.ensure_labels("Octo/Target", ["race"]) == ()


def test_u02_create_issue_posts_explicit_target() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/A")
    fake.add_repo("Octo/B")
    client = _client(fake)

    first = client.create_issue("Octo/A", title="for A", labels=[])
    second = client.create_issue("Octo/B", title="for B", labels=[])

    assert (first.number, second.number) == (1, 1)
    posts = [request.path for request in fake.requests if request.method == "POST"]
    assert posts == ["/repos/Octo/A/issues", "/repos/Octo/B/issues"]


def test_u02_create_issue_rejects_bad_input_before_sending() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)

    with pytest.raises(ConfigError):
        client.create_issue("Octo/Target", title="   ", labels=[])
    with pytest.raises(ConfigError):
        client.create_issue("Octo/Target", title="t" * 300, labels=[])
    with pytest.raises(ConfigError):
        client.create_issue("Octo/Target", title="t", labels=["bad,label"])
    assert fake.requests == []


def test_u02_422_from_create_issue_is_a_config_error() -> None:
    fake = FakeGitHub()
    fake.queue(
        "POST",
        "/repos/Octo/Target/issues",
        (422, {"message": "Validation Failed", "errors": [{"code": "invalid"}]}),
    )
    client = _client(fake)

    with pytest.raises(ConfigError, match="payload"):
        client.create_issue("Octo/Target", title="t", labels=[])


# --------------------------------------------------------------------------
# state ledger CAS (acceptance: create / update / conflict)
# --------------------------------------------------------------------------
def _ledger_payload(document: bytes) -> str:
    return base64.b64encode(document).decode("ascii")


def test_u02_state_ledger_cas_create_update_and_conflict() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)
    assert client.read_state_ledger("Octo/Target") is None

    created = client.write_state_ledger(
        "Octo/Target",
        content_b64=_ledger_payload(b'{"cursor": null}'),
        expected_sha=None,
        message="ledger: create",
    )
    assert created.ref == "upstream-state"
    assert created.content == b'{"cursor": null}'
    # Creating a second time with expected_sha=None must not overwrite.
    with pytest.raises(StateError, match="already exists"):
        client.write_state_ledger(
            "Octo/Target",
            content_b64=_ledger_payload(b"{}"),
            expected_sha=None,
            message="ledger: duplicate create",
        )

    current = client.read_state_ledger("Octo/Target")
    assert current is not None
    assert current.sha == created.sha

    updated = client.write_state_ledger(
        "Octo/Target",
        content_b64=_ledger_payload(b'{"cursor": "abc"}'),
        expected_sha=current.sha,
        message="ledger: advance cursor",
    )
    assert updated.content == b'{"cursor": "abc"}'
    reread = client.read_state_ledger("Octo/Target")
    assert reread is not None
    assert reread.content == b'{"cursor": "abc"}'
    assert reread.sha == updated.sha

    # A stale SHA must raise, never force the update.
    with pytest.raises(StateError, match="CAS conflict"):
        client.write_state_ledger(
            "Octo/Target",
            content_b64=_ledger_payload(b'{"cursor": "stale"}'),
            expected_sha=current.sha,
            message="ledger: stale write",
        )
    final = client.read_state_ledger("Octo/Target")
    assert final is not None
    assert final.content == b'{"cursor": "abc"}'
    puts = [request for request in fake.requests if request.method == "PUT"]
    assert len(puts) == 2  # stale update never reached the network
    # The state branch was created off the target's default branch head.
    assert "upstream-state" in fake.repo("Octo/Target").branches


def test_u02_state_ledger_create_when_state_branch_exists_but_file_is_missing() -> None:
    fake = FakeGitHub()
    repo = fake.add_repo("Octo/Target")
    repo.create_branch("upstream-state")
    client = _client(fake)
    assert client.read_state_ledger("Octo/Target") is None

    created = client.write_state_ledger(
        "Octo/Target",
        content_b64=_ledger_payload(b'{"cursor": 1}'),
        expected_sha=None,
        message="ledger: create on existing branch",
    )

    assert created.content == b'{"cursor": 1}'
    stored = fake.repo("Octo/Target").files["upstream-state"][STATE_LEDGER_PATH]
    assert stored.content == b'{"cursor": 1}'


def test_u02_state_ledger_update_without_existing_document_fails() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)

    with pytest.raises(StateError, match="does not exist"):
        client.write_state_ledger(
            "Octo/Target",
            content_b64=_ledger_payload(b"{}"),
            expected_sha=fake_sha("missing-blob"),
            message="ledger: update",
        )
    # Contents 404 (absent ledger), the repository visibility check and the contents-root
    # readability probe.
    assert [request.method for request in fake.requests] == ["GET", "GET", "GET"]


def test_u02_state_ledger_absent_but_repo_missing_is_not_empty_state() -> None:
    fake = FakeGitHub()
    client = _client(fake)

    with pytest.raises(NotFoundError):
        client.read_state_ledger("Octo/Missing")
    assert fake.requests[0].path == "/repos/Octo/Missing/contents/.upstream-sync/state.json"


def test_u02_state_ledger_unreadable_contents_404_is_an_auth_error() -> None:
    """A visible repo whose contents this token cannot read must never look like "no ledger"."""
    fake = FakeGitHub()
    fake.add_repo("Octo/Private", visibility="private")
    fake.queue("GET", "/repos/Octo/Private/contents", (404, {"message": "Not Found"}))
    client = _client(fake)

    with pytest.raises(AuthError, match="cannot read this repository's contents") as excinfo:
        client.read_state_ledger("Octo/Private")
    assert "Contents: read" in str(excinfo.value.detail)
    assert [request.method for request in fake.requests] == ["GET", "GET", "GET"]


def test_u02_state_ledger_unreadable_contents_403_is_an_auth_error() -> None:
    """GitHub may answer 403 *or* 404 here depending on the token type; both mean "cannot read"."""
    fake = FakeGitHub()
    fake.add_repo("Octo/Private", visibility="private")
    fake.queue(
        "GET",
        "/repos/Octo/Private/contents",
        (403, {"message": "Resource not accessible by integration"}),
    )
    client = _client(fake)

    with pytest.raises(AuthError, match="cannot read this repository's contents"):
        client.read_state_ledger("Octo/Private")


def test_u02_state_ledger_absent_on_empty_repository_is_none() -> None:
    """An empty repository has no commits and therefore no state ref: "no ledger yet" is true."""
    fake = FakeGitHub()
    fake.add_repo("Octo/Empty", with_initial_commit=False)
    client = _client(fake)

    assert client.read_state_ledger("Octo/Empty") is None
    # The readability probe is unnecessary here: size 0 already proves there can be no ref.
    assert [request.path for request in fake.requests] == [
        "/repos/Octo/Empty/contents/.upstream-sync/state.json",
        "/repos/Octo/Empty",
    ]


def test_u02_state_ledger_absent_on_readable_repository_is_none() -> None:
    """A readable non-empty repository with no document is "no ledger yet" (one extra read)."""
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)

    assert client.read_state_ledger("Octo/Target") is None
    assert [request.path for request in fake.requests] == [
        "/repos/Octo/Target/contents/.upstream-sync/state.json",
        "/repos/Octo/Target",
        "/repos/Octo/Target/contents",
    ]
    assert {request.method for request in fake.requests} == {"GET"}


def test_u02_state_ledger_rejects_bad_base64() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Target")
    client = _client(fake)
    with pytest.raises(ConfigError, match="base64"):
        client.write_state_ledger("Octo/Target", content_b64="not base64!!", expected_sha=None, message="m")


# --------------------------------------------------------------------------
# client configuration
# --------------------------------------------------------------------------
def test_u02_client_rejects_bad_retry_configuration() -> None:
    with pytest.raises(ConfigError):
        _client(FakeGitHub(), max_attempts=0)
    with pytest.raises(ConfigError):
        _client(FakeGitHub(), base_backoff=-1)
    with pytest.raises(PolicyError):
        _client(FakeGitHub(), api_base="https://ghe.example.com")


def test_u02_client_is_constructed_without_a_token_for_public_reads() -> None:
    fake = FakeGitHub()
    fake.add_repo("Octo/Public")
    client = _client(fake, token=None, token_resolver=lambda: None)
    assert client.has_token is False
    assert client.get_repo("Octo/Public").full_name == "Octo/Public"
    assert fake.requests[0].header("Authorization") is None


def test_u02_get_repo_success_path_does_not_sleep() -> None:
    # A deterministic sanity check that the retry loop is a no-op on first success.
    fake = FakeGitHub()
    fake.add_repo("Octo/Example")
    sleeps: list[float] = []
    started = time.monotonic()
    info = _client(fake, sleeps=sleeps).get_repo("Octo/Example")
    assert info.full_name == "Octo/Example"
    assert sleeps == []
    assert time.monotonic() - started < 5.0


# --------------------------------------------------------------------------
# hardening pinned by review: token scrubbing and the pagination page cap
# --------------------------------------------------------------------------
def _assert_token_absent_from_every_channel(exc: UpstreamSyncError) -> None:
    """The token must not appear in any rendered form of the error, including its traceback."""
    channels = {
        "message": exc.message,
        "detail": exc.detail or "",
        "str": str(exc),
        "repr": repr(exc),
        "to_dict": " ".join(str(value) for value in exc.to_dict().values()),
        "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
    }
    for channel, text in channels.items():
        assert TOKEN not in text, f"token leaked in {channel}: {text!r}"
    # The placeholder proves scrubbing actually happened rather than the text
    # merely never containing the token by accident.
    assert "***" in (exc.detail or ""), f"scrubbed placeholder missing: {exc.detail!r}"


def test_u02_token_is_scrubbed_from_every_error_channel() -> None:
    # (a) A transport that echoes the Authorization header value and a URL query.
    class EchoingTransport:
        def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
            authorization = headers.get("Authorization", "")
            raise NetworkError(f"transport failed sending {authorization} to {url}?access_token={TOKEN}")

    client = GitHubClient(
        TOKEN,
        transport=EchoingTransport(),
        max_attempts=2,
        sleep=lambda _delay: None,
        rand=lambda: 1.0,
    )
    with pytest.raises(NetworkError) as excinfo:
        client.get_repo("Octo/Example")
    _assert_token_absent_from_every_channel(excinfo.value)

    # (b) A server that echoes the Authorization header in a 429 body.
    fake = FakeGitHub()

    def rate_limit_echo(request: Any) -> tuple[int, Any]:
        return (429, {"message": f"bad credentials: {request.header('Authorization')}"})

    fake.route("GET", "/repos/Octo/Example", rate_limit_echo)
    client = _client(fake, max_attempts=3)
    with pytest.raises(NetworkError) as excinfo:
        client.get_repo("Octo/Example")
    _assert_token_absent_from_every_channel(excinfo.value)

    # (c) A server that echoes it in a body the client cannot parse as an object.
    fake = FakeGitHub()

    def body_echo(request: Any) -> Response:
        return Response(
            status=200,
            headers={},
            payload=None,
            text=f"this is not JSON; observed header {request.header('Authorization')}",
        )

    fake.route("GET", "/repos/Octo/Example", body_echo)
    client = _client(fake)
    with pytest.raises(NetworkError) as excinfo:
        client.get_repo("Octo/Example")
    _assert_token_absent_from_every_channel(excinfo.value)


def test_u02_timeout_and_oserror_causes_are_scrubbed() -> None:
    # The retry loop has a separate catch for transport timeouts and OS errors;
    # that call site chains its own sanitised cause, which must be pinned too.
    class TokenEchoErrorTransport:
        def __init__(self, error: BaseException) -> None:
            self._error = error

        def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Response:
            raise self._error

    errors = [
        TimeoutError(f"read timed out after sending Authorization: Bearer {TOKEN}"),
        OSError(13, f"permission denied while sending Authorization: Bearer {TOKEN}"),
        PermissionError(13, f"denied for request carrying {TOKEN}"),
    ]
    for error in errors:
        client = GitHubClient(
            TOKEN,
            transport=TokenEchoErrorTransport(error),
            max_attempts=2,
            sleep=lambda _delay: None,
            rand=lambda: 1.0,
        )
        with pytest.raises(NetworkError) as excinfo:
            client.get_repo("Octo/Example")
        raised = excinfo.value
        assert "after 2 attempt(s)" in raised.message
        assert raised.__cause__ is not None
        assert type(raised.__cause__) is type(error)
        _assert_token_absent_from_every_channel(raised)


def test_u02_pagination_stops_at_page_cap() -> None:
    # Pin the literal cap as well as the behaviour: growing the bound silently
    # would otherwise keep both the request-count and message assertions green.
    assert MAX_PAGINATION_PAGES == 1000
    # Every page advertises a brand-new next URL, so loop detection can never
    # fire; only the hard page cap prevents an unbounded walk.
    fake = FakeGitHub()

    def endless_pages(request: Any) -> Response:
        page = int(request.param("page") or "1")
        next_url = f"{fake.base_url}/repos/Octo/Example/releases?page={page + 1}"
        return Response(
            status=200,
            headers={"Link": f'<{next_url}>; rel="next"'},
            payload=[],
        )

    fake.route("GET", "/repos/Octo/Example/releases", endless_pages)
    client = _client(fake)

    with pytest.raises(NetworkError, match="did not terminate") as excinfo:
        list(client.iter_releases("Octo/Example"))

    assert len(fake.requests) == MAX_PAGINATION_PAGES
    assert excinfo.value.message.endswith("pagination did not terminate")

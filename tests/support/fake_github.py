"""In-memory GitHub REST simulator for the U02 tests (no sockets).

``FakeGitHub`` records every request and answers from either an in-memory
repository model (the built-in routes for repos, refs, commits, compare,
releases, tags, advisories, issues, labels and contents) or a handler registered
with :meth:`FakeGitHub.route`.  :class:`FakeTransport` adapts it to the
``Transport`` protocol so the production client can be exercised end to end.

The point of the fake is to model the parts of GitHub that the adapter must get
right — pagination with ``Link`` headers, 429/secondary-rate-limit responses,
flaky 5xx sequences, the 250-commit compare cap, and contents-API CAS semantics —
without ever opening a connection.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import inspect
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from upstream_sync.github.transport import GITHUB_API_BASE_URL, Headers, Response

#: A handler either returns a response-ish value or raises to simulate failure.
HandlerResult = Any
Handler = Callable[..., HandlerResult]


def fake_sha(seed: object) -> str:
    """Deterministic 40-hex SHA for fixtures (never a real object id)."""
    return hashlib.sha256(f"fake-github:{seed}".encode()).hexdigest()[:40]


def _blob_sha(content: bytes) -> str:
    return hashlib.sha256(b"blob:" + content).hexdigest()[:40]


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """One request as the fake saw it, with query and headers parsed."""

    method: str
    url: str
    path: str
    query: Mapping[str, list[str]]
    headers: Mapping[str, str]
    body: bytes | None

    def header(self, name: str, default: str | None = None) -> str | None:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return default

    def param(self, name: str, default: str | None = None) -> str | None:
        values = self.query.get(name)
        if not values:
            return default
        return values[-1]

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8"))


@dataclass(frozen=True, slots=True)
class FakeCommit:
    sha: str
    message: str
    parents: tuple[str, ...]
    author_login: str | None = "octocat"
    committed_at: str = "2024-01-01T00:00:00Z"

    def api_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sha": self.sha,
            "commit": {
                "message": self.message,
                "author": {"name": self.author_login or "Ghost", "date": self.committed_at},
                "committer": {"name": self.author_login or "Ghost", "date": self.committed_at},
            },
            "parents": [{"sha": parent} for parent in self.parents],
        }
        if self.author_login:
            payload["author"] = {"login": self.author_login}
        return payload


@dataclass(frozen=True, slots=True)
class FakeContent:
    sha: str
    content: bytes


@dataclass
class FakeRepo:
    """A mutable in-memory repository the fake serves."""

    full_name: str
    visibility: str | None = "public"
    default_branch: str = "main"
    fork: bool = False
    parent_full_name: str | None = None
    #: GitHub reports the repository size in KiB; only ``0`` (an empty repository) matters here.
    #: ``None`` derives it from the commit graph so a normal fake repo is non-empty.
    size: int | None = None
    commits: dict[str, FakeCommit] = field(default_factory=dict)
    branches: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    annotated_tags: dict[str, tuple[str, str]] = field(default_factory=dict)
    releases: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    labels: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, dict[str, FakeContent]] = field(default_factory=dict)

    # -- construction helpers --------------------------------------------
    @property
    def head(self) -> str | None:
        return self.branches.get(self.default_branch)

    def add_commit(
        self,
        *,
        message: str = "commit",
        parents: Sequence[str] | None = None,
        sha: str | None = None,
        author_login: str | None = "octocat",
        committed_at: str = "2024-01-01T00:00:00Z",
        branch: str | None = None,
    ) -> FakeCommit:
        """Append a commit; defaults to a child of the current default branch head."""
        if parents is None:
            head = self.head
            parent_tuple: tuple[str, ...] = (head,) if head else ()
        else:
            parent_tuple = tuple(parents)
        for parent in parent_tuple:
            if parent not in self.commits:
                raise KeyError(f"parent {parent!r} is not a known fake commit")
        commit_sha = sha if sha is not None else fake_sha(f"{self.full_name}:{len(self.commits)}:{message}")
        commit = FakeCommit(
            sha=commit_sha,
            message=message,
            parents=parent_tuple,
            author_login=author_login,
            committed_at=committed_at,
        )
        self.commits[commit_sha] = commit
        branch_name = branch or self.default_branch
        self.branches[branch_name] = commit_sha
        self.files.setdefault(branch_name, {})
        return commit

    def add_chain(self, count: int, *, prefix: str = "commit", branch: str | None = None) -> list[FakeCommit]:
        """Append ``count`` linear commits (each the child of the previous one)."""
        return [self.add_commit(message=f"{prefix} {index}", branch=branch) for index in range(1, count + 1)]

    def create_branch(self, name: str, sha: str | None = None) -> str:
        target = sha if sha is not None else self.head
        if target is None:
            raise KeyError("cannot create a branch without a commit")
        if target not in self.commits:
            raise KeyError(f"commit {target!r} is not known")
        self.branches[name] = target
        self.files.setdefault(name, dict(self.files.get(self.default_branch, {})))
        return target

    def add_tag(self, name: str, sha: str | None = None) -> str:
        target = sha if sha is not None else self.head
        if target is None:
            raise KeyError("cannot tag without a commit")
        self.tags[name] = target
        return target

    def add_annotated_tag(self, name: str, commit_sha: str | None = None) -> str:
        target = commit_sha if commit_sha is not None else self.head
        if target is None:
            raise KeyError("cannot tag without a commit")
        tag_sha = fake_sha(f"tag:{self.full_name}:{name}:{target}")
        self.annotated_tags[name] = (tag_sha, target)
        return tag_sha

    def add_release(
        self,
        tag_name: str,
        *,
        release_id: int | None = None,
        name: str | None = None,
        draft: bool = False,
        prerelease: bool = False,
        published_at: str = "2024-01-01T00:00:00Z",
        body: str = "",
    ) -> dict[str, Any]:
        identifier = release_id if release_id is not None else len(self.releases) + 1
        payload = {
            "id": identifier,
            "tag_name": tag_name,
            "name": tag_name if name is None else name,
            "draft": draft,
            "prerelease": prerelease,
            "published_at": published_at,
            "html_url": f"https://github.com/{self.full_name}/releases/tag/{tag_name}",
            "body": body,
        }
        self.releases.append(payload)
        return payload

    def add_advisory(
        self,
        ghsa_id: str,
        *,
        cve_id: str | None = None,
        summary: str = "Synthetic advisory",
        severity: str = "high",
        published_at: str | None = "2024-01-01T00:00:00Z",
        updated_at: str = "2024-01-02T00:00:00Z",
        withdrawn_at: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "ghsa_id": ghsa_id,
            "cve_id": cve_id,
            "summary": summary,
            "severity": severity,
            "published_at": published_at,
            "updated_at": updated_at,
            "html_url": f"https://github.com/{self.full_name}/security/advisories/{ghsa_id}",
            "withdrawn_at": withdrawn_at,
        }
        self.advisories.append(payload)
        return payload

    def add_issue(
        self,
        *,
        number: int | None = None,
        title: str = "issue",
        state: str = "open",
        labels: Sequence[str] = (),
        pull_request: bool = False,
        body: str = "",
        closed_at: str | None = None,
    ) -> dict[str, Any]:
        identifier = number if number is not None else (self.issues[-1]["number"] + 1 if self.issues else 1)
        payload: dict[str, Any] = {
            "number": identifier,
            "title": title,
            "state": state,
            "labels": [{"name": name} for name in labels],
            "body": body,
            "html_url": f"https://github.com/{self.full_name}/issues/{identifier}",
            "created_at": "2024-01-01T00:00:00Z",
            "updated_at": "2024-01-01T00:00:00Z",
            "closed_at": closed_at,
            "user": {"login": "upstream-sync[bot]"},
        }
        if pull_request:
            payload["pull_request"] = {
                "url": f"https://api.github.com/repos/{self.full_name}/pulls/{identifier}"
            }
        self.issues.append(payload)
        return payload

    def add_label(self, name: str, color: str = "ededed", description: str = "") -> dict[str, Any]:
        payload = {"name": name, "color": color, "description": description}
        self.labels.append(payload)
        return payload

    def add_file(self, path: str, content: bytes | str, *, branch: str | None = None) -> FakeContent:
        target = branch or self.default_branch
        data = content.encode("utf-8") if isinstance(content, str) else content
        entry = FakeContent(sha=_blob_sha(data), content=data)
        self.files.setdefault(target, {})[path] = entry
        return entry

    def api_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "full_name": self.full_name,
            "default_branch": self.default_branch,
            "fork": self.fork or self.parent_full_name is not None,
            "size": self.size if self.size is not None else (1 if self.commits else 0),
        }
        if self.visibility is not None:
            payload["visibility"] = self.visibility
            payload["private"] = self.visibility == "private"
        if self.parent_full_name is not None:
            payload["parent"] = {"full_name": self.parent_full_name}
        return payload


# --------------------------------------------------------------------------
# the simulator
# --------------------------------------------------------------------------
class FakeGitHub:
    """A tiny GitHub REST server: registered handlers first, model routes second."""

    def __init__(
        self,
        *,
        base_url: str = GITHUB_API_BASE_URL,
        page_size: int = 100,
        compare_cap: int = 250,
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        self.base_url = base_url.rstrip("/")
        self.page_size = page_size
        self.compare_cap = compare_cap
        self.requests: list[RecordedRequest] = []
        self.repos: dict[str, FakeRepo] = {}
        self._custom: list[tuple[re.Pattern[str], str, Handler]] = []
        self._builtin: list[
            tuple[re.Pattern[str], str, Callable[[RecordedRequest, dict[str, str]], Any]]
        ] = []
        self._install_builtin_routes()

    # -- model management -------------------------------------------------
    def add_repo(
        self,
        full_name: str,
        *,
        visibility: str | None = "public",
        default_branch: str = "main",
        fork: bool = False,
        parent_full_name: str | None = None,
        with_initial_commit: bool = True,
        size: int | None = None,
    ) -> FakeRepo:
        repo = FakeRepo(
            full_name=full_name,
            visibility=visibility,
            default_branch=default_branch,
            fork=fork,
            parent_full_name=parent_full_name,
            size=size,
        )
        self.repos[full_name.casefold()] = repo
        if with_initial_commit:
            repo.add_commit(message="initial commit")
        return repo

    def repo(self, full_name: str) -> FakeRepo:
        return self.repos[full_name.casefold()]

    def set_visibility(self, full_name: str, visibility: str | None) -> None:
        self.repo(full_name).visibility = visibility

    # -- custom routes ----------------------------------------------------
    def route(self, method: str, path: str, handler: Handler) -> None:
        """Register (or override) a handler for one method+path template.

        ``path`` supports ``{name}`` (one segment) and ``{name:path}`` (greedy).
        The handler is called as ``handler(request)`` when the template has no
        placeholders, otherwise as ``handler(request, **placeholders)``.
        """
        self._custom.append((_compile_path(path), method.upper(), handler))

    def queue(self, method: str, path: str, *entries: HandlerResult | Exception) -> None:
        """Answer successive calls with ``entries``; the last entry repeats.

        Entries may be ``Response`` objects, ``(status, payload[, headers])``
        tuples, or exceptions (which are raised, simulating a transport failure).
        This models 500-then-200 flakiness and permanent failure.
        """
        if not entries:
            raise ValueError("queue() needs at least one entry")
        remaining = list(entries)

        def handler(request: RecordedRequest) -> HandlerResult:
            entry = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if isinstance(entry, Exception):
                raise entry
            return entry

        self.route(method, path, handler)

    def link_loop(self, method: str, path: str, items: Sequence[Mapping[str, Any]]) -> None:
        """Answer every page with a ``Link: rel="next"`` pointing at page 1 forever."""
        payload = list(items)

        def handler(request: RecordedRequest) -> Response:
            loop_url = f"{self.base_url}{path}?page=1"
            return Response(
                status=200, headers=Headers({"Link": f'<{loop_url}>; rel="next"'}), payload=payload
            )

        self.route(method, path, handler)

    def paginate_pages(
        self,
        method: str,
        path: str,
        pages: Sequence[Sequence[Mapping[str, Any]]],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Serve an explicit page list (including empty pages) with ``Link`` headers."""
        page_list = [list(page) for page in pages]

        def handler(request: RecordedRequest) -> Response:
            page = max(1, int(request.param("page", "1")))
            index = min(page, len(page_list)) - 1
            response_headers = dict(headers or {})
            if index + 1 < len(page_list):
                response_headers["Link"] = f'<{self._page_url(request, index + 2)}>; rel="next"'
            return Response(
                status=200,
                headers=Headers(response_headers),
                payload=page_list[index],
            )

        self.route(method, path, handler)

    def reset_requests(self) -> None:
        self.requests.clear()

    # -- dispatch ---------------------------------------------------------
    def handle(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> Response:
        parsed = urlsplit(url)
        request = RecordedRequest(
            method=method.upper(),
            url=url,
            path=parsed.path or "/",
            query=parse_qs(parsed.query, keep_blank_values=True),
            headers={str(name): str(value) for name, value in headers.items()},
            body=body,
        )
        self.requests.append(request)
        for pattern, route_method, handler in reversed(self._custom):
            if route_method != request.method:
                continue
            match = pattern.match(request.path)
            if match is None:
                continue
            return self._response(self._invoke(handler, request, match.groupdict()), request)
        for pattern, route_method, handler in self._builtin:
            if route_method != request.method:
                continue
            match = pattern.match(request.path)
            if match is not None:
                return self._response(handler(request, match.groupdict()), request)
        return self.not_found()

    @staticmethod
    def _invoke(handler: Handler, request: RecordedRequest, params: dict[str, str]) -> HandlerResult:
        """Call a custom handler, passing only the path parameters it accepts."""
        if not params:
            return handler(request)
        try:
            signature = inspect.signature(handler)
        except (TypeError, ValueError):  # pragma: no cover - builtins/partials
            return handler(request)
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()
        ):
            return handler(request, **params)
        accepted = {name: value for name, value in params.items() if name in signature.parameters}
        return handler(request, **accepted)

    def not_found(self) -> Response:
        return Response(status=404, headers=Headers(), payload={"message": "Not Found"})

    def _response(self, result: Any, request: RecordedRequest) -> Response:
        if isinstance(result, Response):
            response = result
        elif isinstance(result, tuple):
            status = int(result[0])
            payload = result[1] if len(result) > 1 else None
            headers = result[2] if len(result) > 2 else {}
            response = Response(
                status=status,
                headers=Headers(headers),
                payload=payload,
                text="" if payload is None else json.dumps(payload),
            )
        else:
            raise TypeError(f"unsupported fake response {result!r} for {request.method} {request.path}")
        defaults = {
            "x-github-api-version-selected": "2022-11-28",
            "x-ratelimit-remaining": "4999",
        }
        merged = {**defaults, **{name: value for name, value in response.headers.items()}}
        return Response(
            status=response.status,
            headers=Headers(merged),
            payload=response.payload,
            text=response.text,
        )

    @staticmethod
    def _page_url(request: RecordedRequest, page: int) -> str:
        parsed = urlsplit(request.url)
        query = {name: values[-1] for name, values in request.query.items()}
        query["page"] = str(page)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{urlencode(query)}"

    # -- builtin routes ---------------------------------------------------
    def _install_builtin_routes(self) -> None:
        routes: list[tuple[str, str, Callable[[RecordedRequest, dict[str, str]], Any]]] = [
            ("GET", "/repos/{owner}/{repo}", self._get_repo),
            ("GET", "/repos/{owner}/{repo}/git/ref/{ref:path}", self._get_ref),
            ("POST", "/repos/{owner}/{repo}/git/refs", self._post_refs),
            ("GET", "/repos/{owner}/{repo}/git/tags/{sha}", self._get_tag_object),
            ("GET", "/repos/{owner}/{repo}/commits/{sha}", self._get_commit),
            ("GET", "/repos/{owner}/{repo}/compare/{spec:path}", self._get_compare),
            ("GET", "/repos/{owner}/{repo}/releases", self._get_releases),
            ("GET", "/repos/{owner}/{repo}/tags", self._get_tags),
            ("GET", "/repos/{owner}/{repo}/security-advisories", self._get_advisories),
            ("GET", "/repos/{owner}/{repo}/issues", self._get_issues),
            ("POST", "/repos/{owner}/{repo}/issues", self._post_issues),
            ("GET", "/repos/{owner}/{repo}/labels", self._get_labels),
            ("POST", "/repos/{owner}/{repo}/labels", self._post_labels),
            ("GET", "/repos/{owner}/{repo}/contents", self._get_contents_root),
            ("GET", "/repos/{owner}/{repo}/contents/{path:path}", self._get_contents),
            ("PUT", "/repos/{owner}/{repo}/contents/{path:path}", self._put_contents),
        ]
        for method, template, handler in routes:
            self._builtin.append((_compile_path(template), method, handler))

    def _lookup(self, owner: str, name: str) -> FakeRepo | None:
        return self.repos.get(f"{owner}/{name}".casefold())

    def _paginated(self, request: RecordedRequest, items: Sequence[Any]) -> Response:
        page = max(1, int(request.param("page", "1")))
        per_page = int(request.param("per_page", str(self.page_size)))
        per_page = max(1, min(per_page, self.page_size))
        start = (page - 1) * per_page
        chunk = list(items[start : start + per_page])
        headers: dict[str, str] = {}
        if start + per_page < len(items):
            headers["Link"] = f'<{self._page_url(request, page + 1)}>; rel="next"'
        return Response(status=200, headers=Headers(headers), payload=chunk)

    def _get_repo(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        return Response(status=200, headers=Headers(), payload=repo.api_payload())

    def _get_ref(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        ref = params["ref"]
        if ref.startswith("heads/"):
            name = ref[len("heads/") :]
            sha = repo.branches.get(name)
            if sha is None:
                return self.not_found()
            return Response(
                status=200,
                headers=Headers(),
                payload={"ref": f"refs/heads/{name}", "object": {"sha": sha, "type": "commit"}},
            )
        if ref.startswith("tags/"):
            name = ref[len("tags/") :]
            annotated = repo.annotated_tags.get(name)
            if annotated is not None:
                tag_sha, _commit_sha = annotated
                return Response(
                    status=200,
                    headers=Headers(),
                    payload={"ref": f"refs/tags/{name}", "object": {"sha": tag_sha, "type": "tag"}},
                )
            sha = repo.tags.get(name)
            if sha is None:
                return self.not_found()
            return Response(
                status=200,
                headers=Headers(),
                payload={"ref": f"refs/tags/{name}", "object": {"sha": sha, "type": "commit"}},
            )
        return self.not_found()

    def _post_refs(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        data = request.json() or {}
        ref = data.get("ref")
        sha = data.get("sha")
        if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
            return (422, {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "ref"}]})
        name = ref[len("refs/heads/") :]
        if not isinstance(sha, str) or sha not in repo.commits:
            return (422, {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "sha"}]})
        if name in repo.branches:
            return (422, {"message": "Reference already exists", "errors": [{"code": "already_exists"}]})
        repo.branches[name] = sha
        source = next(
            (branch for branch, head in repo.branches.items() if head == sha and branch != name), None
        )
        repo.files.setdefault(name, dict(repo.files.get(source, {})) if source else {})
        return (201, {"ref": ref, "object": {"sha": sha, "type": "commit"}})

    def _get_tag_object(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        sha = params["sha"]
        for tag_sha, commit_sha in repo.annotated_tags.values():
            if tag_sha == sha:
                return Response(
                    status=200,
                    headers=Headers(),
                    payload={
                        "sha": tag_sha,
                        "tag": "annotated",
                        "object": {"sha": commit_sha, "type": "commit"},
                    },
                )
        return self.not_found()

    def _resolve_commit(self, repo: FakeRepo, revision: str) -> str | None:
        if revision in repo.commits:
            return revision
        if revision in repo.branches:
            return repo.branches[revision]
        matches = [sha for sha in repo.commits if sha.startswith(revision)]
        if len(matches) == 1:
            return matches[0]
        return None

    def _get_commit(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        sha = self._resolve_commit(repo, params["sha"])
        if sha is None:
            return self.not_found()
        return Response(status=200, headers=Headers(), payload=repo.commits[sha].api_payload())

    def _reachable(self, repo: FakeRepo, start: str) -> set[str]:
        seen: set[str] = set()
        stack = [start]
        while stack:
            sha = stack.pop()
            if sha in seen:
                continue
            seen.add(sha)
            commit = repo.commits.get(sha)
            if commit is not None:
                stack.extend(commit.parents)
        return seen

    def _get_compare(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        base_rev, separator, head_rev = params["spec"].partition("...")
        if not separator:
            return self.not_found()
        base = self._resolve_commit(repo, base_rev)
        head = self._resolve_commit(repo, head_rev)
        if base is None or head is None:
            return self.not_found()
        base_reachable = self._reachable(repo, base)
        head_reachable = self._reachable(repo, head)
        head_only = [sha for sha in repo.commits if sha in head_reachable and sha not in base_reachable]
        base_only = [sha for sha in repo.commits if sha in base_reachable and sha not in head_reachable]
        if head_only and base_only:
            status = "diverged"
        elif head_only:
            status = "ahead"
        elif base_only:
            status = "behind"
        else:
            status = "identical"
        shown = head_only[: self.compare_cap]
        payload = {
            "status": status,
            "ahead_by": len(head_only),
            "behind_by": len(base_only),
            "total_commits": len(head_only),
            "commits": [repo.commits[sha].api_payload() for sha in shown],
            "files": [],
        }
        return Response(status=200, headers=Headers(), payload=payload)

    def _get_releases(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        return self._paginated(request, repo.releases)

    def _get_tags(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        items = [{"name": name, "commit": {"sha": sha}} for name, sha in repo.tags.items()]
        items.extend(
            {"name": name, "commit": {"sha": commit}} for name, (_tag, commit) in repo.annotated_tags.items()
        )
        return self._paginated(request, items)

    def _get_advisories(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        return self._paginated(request, repo.advisories)

    def _get_issues(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        state = request.param("state", "open")
        items = [issue for issue in repo.issues if state == "all" or issue.get("state") == state]
        return self._paginated(request, items)

    def _post_issues(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        data = request.json() or {}
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            return (422, {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "title"}]})
        labels = data.get("labels") or []
        issue = repo.add_issue(
            title=title, body=data.get("body") or "", labels=[str(name) for name in labels]
        )
        return (201, issue)

    def _get_labels(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        return self._paginated(request, repo.labels)

    def _post_labels(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        data = request.json() or {}
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            return (422, {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "name"}]})
        if any(label["name"].casefold() == name.casefold() for label in repo.labels):
            return (
                422,
                {
                    "message": "Validation Failed",
                    "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
                },
            )
        label = repo.add_label(name, str(data.get("color") or "ededed"), str(data.get("description") or ""))
        return (201, label)

    def _branch_for(
        self, repo: FakeRepo, request: RecordedRequest, body: Mapping[str, Any] | None = None
    ) -> str | None:
        if body is not None and isinstance(body.get("branch"), str):
            candidate = body["branch"]
            return candidate if candidate in repo.branches else None
        ref = request.param("ref")
        if ref:
            return ref if ref in repo.branches else None
        return repo.default_branch if repo.default_branch in repo.branches else None

    def _get_contents_root(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        """The root listing of the default branch: only the *readability* probe uses it."""
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        branch = self._branch_for(repo, request)
        if branch is None:
            # Real GitHub answers 404 "This repository is empty." for an empty repository.
            return (404, {"message": "This repository is empty."})
        names = sorted(name for name in repo.files.get(branch, {}) if "/" not in name)
        return self._paginated(request, [{"type": "file", "name": name, "path": name} for name in names])

    def _get_contents(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        branch = self._branch_for(repo, request)
        if branch is None:
            return self.not_found()
        entry = repo.files.get(branch, {}).get(params["path"])
        if entry is None:
            return self.not_found()
        return Response(
            status=200,
            headers=Headers(),
            payload={
                "type": "file",
                "encoding": "base64",
                "size": len(entry.content),
                "name": params["path"].rsplit("/", 1)[-1],
                "path": params["path"],
                "sha": entry.sha,
                "content": base64.b64encode(entry.content).decode("ascii"),
            },
        )

    def _put_contents(self, request: RecordedRequest, params: dict[str, str]) -> Any:
        repo = self._lookup(params["owner"], params["repo"])
        if repo is None:
            return self.not_found()
        data = request.json() or {}
        branch = self._branch_for(repo, request, data)
        if branch is None:
            # Real GitHub answers 404 "Branch not found" when the branch is missing.
            return self.not_found()
        try:
            content = base64.b64decode(str(data.get("content") or ""), validate=True)
        except (binascii.Error, ValueError):
            return (
                422,
                {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "content"}]},
            )
        branch_files = repo.files.setdefault(branch, {})
        current = branch_files.get(params["path"])
        supplied_sha = data.get("sha")
        if supplied_sha is None:
            if current is not None:
                return (
                    422,
                    {"message": "Validation Failed", "errors": [{"code": "invalid", "field": "sha"}]},
                )
            status = 201
        else:
            if current is None or current.sha != supplied_sha:
                return (409, {"message": "Conflict", "errors": [{"code": "conflict", "field": "sha"}]})
            status = 200
        entry = FakeContent(sha=_blob_sha(content), content=content)
        branch_files[params["path"]] = entry
        return (
            status,
            {
                "content": {
                    "type": "file",
                    "encoding": "base64",
                    "path": params["path"],
                    "sha": entry.sha,
                    "content": base64.b64encode(content).decode("ascii"),
                },
                "commit": {"sha": fake_sha(f"commit:{branch}:{params['path']}:{entry.sha}")},
            },
        )


class FakeTransport:
    """``Transport`` implementation dispatching to :class:`FakeGitHub`."""

    def __init__(self, github: FakeGitHub) -> None:
        self.github = github

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> Response:
        return self.github.handle(method, url, headers, body)


def _compile_path(template: str) -> re.Pattern[str]:
    """Compile ``/repos/{owner}/{repo}/{path:path}`` into a matching regex."""
    segments: list[str] = []
    for segment in template.strip("/").split("/"):
        if segment.startswith("{") and segment.endswith("}"):
            name = segment[1:-1]
            if ":" in name:
                name, kind = name.split(":", 1)
                if kind != "path":
                    raise ValueError(f"unsupported path parameter kind {kind!r}")
                segments.append(f"(?P<{name}>.+)")
            else:
                segments.append(f"(?P<{name}>[^/]+)")
        else:
            segments.append(re.escape(segment))
    return re.compile("^/" + "/".join(segments) + "$")


__all__ = [
    "FakeCommit",
    "FakeContent",
    "FakeGitHub",
    "FakeRepo",
    "FakeTransport",
    "RecordedRequest",
    "fake_sha",
]

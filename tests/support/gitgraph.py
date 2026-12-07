"""Synthetic in-memory commit graphs for the U03 tests (no git, no sockets).

``SyntheticGraph`` models just enough of git to exercise ``history.py``: linear
chains, branches, merges with two or more parents, root commits, commits that no
branch reaches (orphans) and tags.  Every commit gets a *deterministic* 40-hex
lower-case SHA derived from a counter, so the fixtures contain no real object id
and the same graph always produces the same bytes.

Two ways to use a graph:

* :meth:`SyntheticGraph.serve` materialises it into
  :class:`~support.fake_github.FakeRepo` and returns ``(FakeGitHub, FakeTransport)``,
  so the production :class:`~upstream_sync.github.api.GitHubClient` can be driven
  against it unchanged.  The commits are inserted in topological (parents-first)
  order, which is what the fake uses to order a compare result.
* :func:`materialise_with_git` writes the same graph into a throw-away *real*
  repository with ``git commit-tree`` + ``git update-ref``, so tests can compare
  :func:`upstream_sync.history.is_ancestor` with ``git merge-base --is-ancestor``.
  That proves the synthetic graph is a faithful model instead of just an
  agreement between two in-memory implementations.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from support.fake_github import FakeCommit, FakeGitHub, FakeRepo, FakeTransport
from upstream_sync.github.api import GitHubClient

#: Default commit timestamp used by the fixtures (GitHub's ISO-8601 UTC shape).
DEFAULT_COMMITTED_AT = "2024-01-01T00:00:00Z"

#: The only timestamp shape the fixtures use: ``YYYY-MM-DDTHH:MM:SSZ``.
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _shift(iso: str, seconds: int) -> str:
    """Shift a fixture timestamp by ``seconds`` (unchanged when the shift is zero)."""
    if not seconds:
        return iso
    try:
        moment = datetime.strptime(iso, _TIMESTAMP_FORMAT)  # noqa: DTZ007 - UTC by construction
    except ValueError:  # pragma: no cover - fixtures always use the supported shape
        return iso
    return (moment + timedelta(seconds=seconds)).strftime(_TIMESTAMP_FORMAT)


@dataclass(frozen=True, slots=True)
class GraphCommit:
    """One synthetic commit: a SHA, its parents and display data."""

    sha: str
    parents: tuple[str, ...]
    message: str
    committed_at: str = DEFAULT_COMMITTED_AT

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1

    @property
    def is_root(self) -> bool:
        return not self.parents


class SyntheticGraph:
    """A deterministic commit graph that can be served through the GitHub fake."""

    def __init__(
        self,
        *,
        full_name: str = "Owner/Upstream",
        seed: str = "gitgraph",
        default_branch: str = "main",
    ) -> None:
        if not full_name or "/" not in full_name:
            raise ValueError("full_name must look like 'Owner/Name'")
        self.full_name = full_name
        self.seed = seed
        self.default_branch = default_branch
        self.commits: dict[str, GraphCommit] = {}
        #: Creation order, which is always topological because parents must exist.
        self.creation_order: list[str] = []
        self.branches: dict[str, str] = {}
        self.tags: dict[str, str] = {}
        self._counter = 0

    # -- construction -----------------------------------------------------
    def _next_sha(self, label: str) -> str:
        """Counter-based 40-hex SHA; deterministic, unique and obviously synthetic."""
        while True:
            self._counter += 1
            # Mix the seed and label into the high bits so a stray fixture cannot be
            # mistaken for a real object id, while the low bits stay a plain counter.
            digest = hashlib.sha256(f"{self.seed}:{label}:{self._counter}".encode()).hexdigest()
            sha = f"{digest[:8]}{self._counter:032x}"
            if sha not in self.commits:
                return sha

    def add(
        self,
        *,
        parents: Iterable[str] = (),
        message: str | None = None,
        at: str = DEFAULT_COMMITTED_AT,
        branch: str | None = None,
    ) -> str:
        """Create one commit; ``branch`` (when given) is moved to it."""
        parent_tuple = tuple(parents)
        if len(set(parent_tuple)) != len(parent_tuple):
            raise ValueError(f"a commit cannot repeat a parent: {parent_tuple}")
        for parent in parent_tuple:
            if parent not in self.commits:
                raise KeyError(f"unknown parent {parent!r}; parents must be created first")
        label = "root" if not parent_tuple else "commit"
        sha = self._next_sha(label)
        self.commits[sha] = GraphCommit(
            sha=sha,
            parents=parent_tuple,
            message=message if message is not None else f"{label} {self._counter}",
            committed_at=at,
        )
        self.creation_order.append(sha)
        if branch is not None:
            self.branches[branch] = sha
        return sha

    def resolve(self, ref: str) -> str:
        """Resolve a branch name, tag name or SHA to a commit SHA."""
        if ref in self.commits:
            return ref
        if ref in self.branches:
            return self.branches[ref]
        if ref in self.tags:
            return self.tags[ref]
        raise KeyError(f"unknown ref {ref!r}")

    def head(self, branch: str | None = None) -> str | None:
        name = self.default_branch if branch is None else branch
        return self.branches.get(name)

    def require_head(self, branch: str | None = None) -> str:
        sha = self.head(branch)
        if sha is None:
            raise KeyError(f"branch {branch or self.default_branch!r} has no commits")
        return sha

    def linear(
        self,
        count: int,
        *,
        branch: str | None = None,
        prefix: str = "commit",
        at: str = DEFAULT_COMMITTED_AT,
        step_seconds: int = 0,
    ) -> list[str]:
        """Append ``count`` commits on ``branch`` (creating a root when it is empty).

        Returns the created SHAs, oldest first.  ``step_seconds`` makes each
        commit's timestamp advance, which is what the advisory-overlap tests need.
        """
        if count < 1:
            raise ValueError("count must be >= 1")
        name = self.default_branch if branch is None else branch
        parent = self.branches.get(name)
        created: list[str] = []
        index = 0
        if parent is None:
            parent = self.add(message=f"{prefix} root", at=at, branch=name)
            created.append(parent)
            index = 1
        while len(created) < count:
            parent = self.add(
                parents=(parent,),
                message=f"{prefix} {index}",
                at=_shift(at, step_seconds * index),
                branch=name,
            )
            created.append(parent)
            index += 1
        return created

    def fork(self, name: str, *, from_ref: str | None = None) -> str:
        """Create ``name`` pointing at an existing commit (the default branch head by default)."""
        sha = self.resolve(from_ref) if from_ref is not None else self.require_head()
        self.branches[name] = sha
        return sha

    def merge(
        self,
        *refs: str,
        message: str | None = None,
        at: str = DEFAULT_COMMITTED_AT,
        into: str | None = None,
    ) -> str:
        """Create a merge commit with the given parents and record it on ``into``."""
        if len(refs) < 2:
            raise ValueError("a merge needs at least two parents")
        name = self.default_branch if into is None else into
        parents = tuple(self.resolve(ref) for ref in refs)
        return self.add(
            parents=parents,
            message=message or f"merge {' + '.join(refs)}",
            at=at,
            branch=name,
        )

    def tag(self, name: str, *, at: str | None = None) -> str:
        """Create (or move) a lightweight tag; ``at`` is a SHA, branch or tag name."""
        sha = self.resolve(at) if at is not None else self.require_head()
        self.tags[name] = sha
        return sha

    def orphan(self, *, message: str | None = None, at: str = DEFAULT_COMMITTED_AT) -> str:
        """Create a root commit that no branch reaches."""
        return self.add(message=message or "orphan root", at=at)

    # -- queries ----------------------------------------------------------
    def parents(self, sha: str) -> tuple[str, ...]:
        return self.commits[self.resolve(sha)].parents

    def reachable(self, ref: str) -> set[str]:
        """Every commit reachable from ``ref``, including ``ref`` itself."""
        seen: set[str] = set()
        stack = [self.resolve(ref)]
        while stack:
            sha = stack.pop()
            if sha in seen:
                continue
            seen.add(sha)
            stack.extend(self.commits[sha].parents)
        return seen

    def range_set(self, base: str | None, head: str) -> set[str]:
        """The ``git rev-list base..head`` commit set (independent of the module under test)."""
        members = self.reachable(head)
        if base is not None:
            members -= self.reachable(base)
        return members

    def rev_list(self, head: str, base: str | None = None) -> list[str]:
        """Topologically ordered (oldest first) ``base..head``; mirrors ``git rev-list``.

        Uses Kahn's algorithm on the in-memory graph, i.e. a deliberately
        different implementation from the DFS in ``history.py``, so it is a
        usable oracle in tests.
        """
        members = self.range_set(base, head)
        creation_index = {sha: index for index, sha in enumerate(self.creation_order)}
        indegree = dict.fromkeys(members, 0)
        children: dict[str, list[str]] = {sha: [] for sha in members}
        for sha in members:
            for parent in self.commits[sha].parents:
                if parent in members:
                    indegree[sha] += 1
                    children[parent].append(sha)
        ready = sorted((sha for sha in members if indegree[sha] == 0), key=creation_index.__getitem__)
        order: list[str] = []
        while ready:
            sha = ready.pop(0)
            order.append(sha)
            for child in children[sha]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    ready.append(child)
            ready.sort(key=creation_index.__getitem__)
        if len(order) != len(members):  # pragma: no cover - fixtures are acyclic
            raise RuntimeError("synthetic graph contains a cycle")
        return order

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Ground truth from the graph itself."""
        return self.resolve(ancestor) in self.reachable(descendant)

    def topological(self) -> list[str]:
        """All commits, parents before children (creation order already satisfies this)."""
        return list(self.creation_order)

    # -- serving ----------------------------------------------------------
    def install(self, fake: FakeGitHub) -> FakeRepo:
        """Materialise the graph as a :class:`FakeRepo` served by ``fake``."""
        repo = FakeRepo(full_name=self.full_name, default_branch=self.default_branch)
        for sha in self.creation_order:
            commit = self.commits[sha]
            repo.commits[sha] = FakeCommit(
                sha=sha,
                message=commit.message,
                parents=commit.parents,
                committed_at=commit.committed_at,
            )
        repo.branches.update(self.branches)
        repo.tags.update(self.tags)
        fake.repos[self.full_name.casefold()] = repo
        return repo

    def serve(self, **fake_options: Any) -> tuple[FakeGitHub, FakeTransport]:
        """Install the graph into a fresh :class:`FakeGitHub` and wrap its transport."""
        fake = FakeGitHub(**fake_options)
        self.install(fake)
        return fake, FakeTransport(fake)


# --------------------------------------------------------------------------
# client helper
# --------------------------------------------------------------------------
#: A clearly synthetic token.  It never leaves the process: no socket is opened.
FAKE_TOKEN = "fake-token-for-tests"


def make_client(transport: FakeTransport | None = None, **options: Any) -> GitHubClient:
    """Build a :class:`GitHubClient` on the fake transport with no sleeping/randomness."""
    defaults: dict[str, Any] = {
        "sleep": lambda _delay: None,
        "clock": lambda: 0.0,
        "rand": lambda: 1.0,
        "max_attempts": 1,
    }
    defaults.update(options)
    return GitHubClient(FAKE_TOKEN, transport=transport, **defaults)


# --------------------------------------------------------------------------
# optional cross-check against a real git binary
# --------------------------------------------------------------------------
#: The empty tree object id shared by every git repository (SHA-1 object format).
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def git_available() -> bool:
    """Whether a ``git`` executable is on ``PATH`` (tests skip cleanly when not)."""
    return shutil.which("git") is not None


def _git_env(home: Path) -> dict[str, str]:
    """A hermetic environment: no user/system config, no prompts, fixed identity."""
    return {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "UpstreamSync Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "UpstreamSync Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


def _git(args: Iterable[str], *, cwd: Path, env: Mapping[str, str], stdin: str | None = None) -> str:
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, no network
        ["git", *args],
        cwd=str(cwd),
        env=dict(env),
        input="" if stdin is None else stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed with {completed.returncode}: {completed.stderr.strip()}"
        )
    return completed.stdout


def _git_date(iso: str) -> str:
    """Convert ``2024-01-01T00:00:00Z`` into the git "internal" date form."""
    if iso.endswith("Z"):
        return iso[:-1] + " +0000"
    return iso


def materialise_with_git(graph: SyntheticGraph, directory: Path) -> dict[str, str]:
    """Create a real repository matching ``graph``; return ``{synthetic sha: real sha}``.

    Commits are built with ``git commit-tree`` against the empty tree and then
    attached to real refs with ``git update-ref``, so ``git merge-base
    --is-ancestor`` can answer the same ancestry questions the synthetic graph
    answers.  Nothing is fetched and nothing is pushed.
    """
    directory.mkdir(parents=True, exist_ok=True)
    env = _git_env(directory)
    _git(["init", "--quiet"], cwd=directory, env=env)
    tree = _git(["mktree"], cwd=directory, env=env).strip()
    if tree != EMPTY_TREE_SHA:  # pragma: no cover - depends on the object format
        raise RuntimeError(f"unexpected empty tree id {tree!r}")

    mapping: dict[str, str] = {}
    for sha in graph.creation_order:
        commit = graph.commits[sha]
        args = ["commit-tree", tree]
        for parent in commit.parents:
            args.extend(["-p", mapping[parent]])
        args.extend(["-m", commit.message])
        commit_env = {
            **env,
            "GIT_AUTHOR_DATE": _git_date(commit.committed_at),
            "GIT_COMMITTER_DATE": _git_date(commit.committed_at),
        }
        mapping[sha] = _git(args, cwd=directory, env=commit_env).strip()
    if len(set(mapping.values())) != len(mapping):
        raise RuntimeError("two synthetic commits produced the same real object id")
    for branch, sha in graph.branches.items():
        _git(["update-ref", f"refs/heads/{branch}", mapping[sha]], cwd=directory, env=env)
    for tag, sha in graph.tags.items():
        _git(["update-ref", f"refs/tags/{tag}", mapping[sha]], cwd=directory, env=env)
    return mapping


def git_is_ancestor(directory: Path, ancestor: str, descendant: str) -> bool:
    """Ask real git whether ``ancestor`` is an ancestor of ``descendant``."""
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, no network
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=str(directory),
        env=_git_env(directory),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    raise RuntimeError(
        f"git merge-base --is-ancestor failed with {completed.returncode}: {completed.stderr.strip()}"
    )


def read_git_parents(directory: Path, commits: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Read the real parent links of ``commits`` from git in one call.

    ``git rev-list --parents`` prints ``<commit> <parent>...`` per line, so the
    whole materialised graph can be compared with the synthetic one without one
    process per commit.
    """
    output = _git(
        ["rev-list", "--parents", *sorted(set(commits))],
        cwd=directory,
        env=_git_env(directory),
    )
    parents: dict[str, tuple[str, ...]] = {}
    for line in output.splitlines():
        fields = line.split()
        if fields:
            parents[fields[0]] = tuple(fields[1:])
    return parents


__all__ = [
    "DEFAULT_COMMITTED_AT",
    "EMPTY_TREE_SHA",
    "FAKE_TOKEN",
    "GraphCommit",
    "SyntheticGraph",
    "git_available",
    "git_is_ancestor",
    "make_client",
    "materialise_with_git",
    "read_git_parents",
]

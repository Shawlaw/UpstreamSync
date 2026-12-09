"""Commit-graph reasoning: ancestry, range fragmentation, anomalies (task U03).

This module answers four questions about an upstream branch, using only the
injected :class:`~upstream_sync.github.api.GitHubClient` (no sockets, no clock,
no git binary):

* is commit ``A`` an ancestor of commit ``B``?
* which commits did ``B`` gain on top of ``A``, and how do they split into
  contract-legal chunks of at most :data:`MAX_FRAGMENT` commits?
* did the ref move in a way that needs a ``history-reset`` task?
* which coarse area does a changed path belong to (a *hint*, never a
  permission)?

Decisions recorded here
-----------------------
Merge commits are part of the range
    ``commits`` contains **every** commit in ``baseline..head``, merge commits
    included, exactly once.  Nothing is filtered, so a consumer can always
    account for every upstream commit; a merge is not "double counting" its
    parents because the range is a *set* of commits, and each commit is emitted
    once.  Filtering merges is a presentation decision for ``taskgen.py``, not a
    reason to lose them here (no commit may be missed: see ``docs/design.md``).  Coverage is proved
    in the tests against a ``git rev-list``-equivalent walk of the same graph.

Range order is topological, never by date
    ``commits`` is ordered parents-before-children (``git rev-list
    --topo-order --reverse``-style), derived from the parent links the API
    returns.  Commit dates are forgeable and skew across forks, so they are
    never used for ordering (ordering is topological, not by date: see ``docs/design.md``).

Fragment rule: consecutive greedy chunks
    The ordered commit list is cut into consecutive chunks of at most
    ``max_fragment`` (default :data:`MAX_FRAGMENT` = 250, the frozen contract's
    ``task.commits ``maxItems``).  Chunk ``k`` covers positions
    ``[k * n, (k + 1) * n)`` and its ``base_sha`` is the previous chunk's
    ``head_sha``, so a cursor can advance monotonically.  The commit list is the
    authoritative coverage record; ``base_sha``/``head_sha`` are a scheduling
    anchor, and on a branch with merged side lines the ``base..head`` range of a
    later chunk can be wider than the chunk itself — consumers must use
    ``commits``.

Truncation is repaired, never ignored
    ``GET /compare`` caps its commit list at 250.  When that happens the range
    is rebuilt from the commit graph (parent walk from ``head_sha``, cut at
    ``baseline_sha``) and the result is *proved* exact against the API's own
    ``total_commits``: the walk is a superset of the range, so an equal size
    means equality, and a larger walk is reduced by the set reachable from the
    baseline.  If the proof fails — a step bound, a missing commit, a
    contradictory count — :class:`HistoryIncompleteError` is raised instead of
    returning a short range (``AGENTS.md`` §Failure handling: fail closed).

``history-reset`` is a typed error, not a bool
    :func:`plan_fragments` refuses to invent a range when the stored baseline is
    not an ancestor of the head; it raises :class:`HistoryResetRequiredError`
    (an :class:`~upstream_sync.errors.StateError`, exit code 6) so the caller can
    open a ``history-reset`` task instead of silently rewinding a cursor.

Tags move differently from branches
    A branch that is only fast-forwarded is ``fast-forward``; a branch whose new
    head is an ancestor of the old head is ``history-reset``; a diverged branch
    is ``force-push``.  A tag that moves at all is suspicious: a descendant move
    is a ``fast-forward`` (still reported), and any non-descendant move —
    backwards or sideways — is ``tag-move`` (a moved tag requires a history-reset task;
    see ``docs/design.md``).  A brand new ref is ``first-baseline`` and must be
    confirmed by the configured baseline policy; it is never treated as a
    fast-forward.

Path classification is a hint
    :func:`classify_paths` only groups paths for a priority hint.  Unknown paths
    are reported as ``unknown`` rather than dropped.  No category grants
    authorization and no path is executed (``AGENTS.md`` §Untrusted input).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from .errors import ConfigError, StateError
from .github.api import AdvisoryInfo, CommitInfo, GitHubClient, ReleaseInfo
from .github.transport import NotFoundError

#: Hard cap on commits per fragment: the frozen contract's ``task.commits``
#: ``maxItems`` is 250 (``contracts/issue-task/v1/task.schema.json``).
MAX_FRAGMENT = 250

#: Hard cap on how many commits one repair walk may fetch before failing closed.
#: A truncated compare forces one ``GET /commits/{sha}`` per replayed commit; the
#: bound turns "this repository is much larger than the range" into an explicit
#: error instead of an unbounded crawl.
MAX_WALK_COMMITS = 10_000

#: Label used for a missing baseline inside an event key (``commit-range:null..<head>``).
NULL_BASELINE = "null"

#: Event kinds the issue-task protocol defines (PROTOCOL.md §幂等键).
EventKind = Literal["commit-range", "release", "security", "history-reset"]

#: Outcomes of comparing two ref snapshots.
AnomalyKind = Literal[
    "none",
    "first-baseline",
    "fast-forward",
    "force-push",
    "history-reset",
    "tag-move",
    "ref-deleted",
    "ref-missing",
    "unreachable",
]

#: Every legal :data:`AnomalyKind` value (used for validation and tests).
ANOMALY_KINDS = frozenset(
    {
        "none",
        "first-baseline",
        "fast-forward",
        "force-push",
        "history-reset",
        "tag-move",
        "ref-deleted",
        "ref-missing",
        "unreachable",
    }
)

#: Anomalies that require a ``history-reset`` issue instead of advancing a cursor.
_HISTORY_RESET_KINDS = frozenset({"force-push", "history-reset", "tag-move", "ref-deleted"})
#: Anomalies that must stop the scan and surface a BLOCKED / degraded state.
_BLOCKING_KINDS = _HISTORY_RESET_KINDS | {"ref-missing", "unreachable"}
#: Anomalies that mean "nothing moved".
_QUIET_KINDS = frozenset({"none", "first-baseline", "fast-forward"})

_REF_KINDS = frozenset({"branch", "tag"})

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
#: The single ISO-8601 UTC shape GitHub uses; ``_at_or_after`` relies on it.
_CANONICAL_INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
class HistoryError(StateError):
    """Base class for failures raised while reasoning about commit history.

    Kept as a :class:`~upstream_sync.errors.StateError` (exit code 6) because the
    remedy is always "stop and repair the recorded state", never "retry the
    request".
    """


class HistoryIncompleteError(HistoryError):
    """The commit graph could not be reconstructed exactly.

    Raised for a missing commit, a walk that exceeded :data:`MAX_WALK_COMMITS`
    or a response that contradicts itself.  It is *never* downgraded to "no
    updates" or to a partial range.
    """


class HistoryResetRequiredError(HistoryError):
    """The stored baseline is not an ancestor of the new head.

    Callers must open a ``history-reset`` task (or BLOCK) instead of advancing
    the cursor past history that was rewritten (see ``docs/design.md``).
    """


# --------------------------------------------------------------------------
# value objects
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RangeFragment:
    """One contract-sized slice of an upstream range, or one release/security event.

    ``base_sha`` is the previous fragment's ``head_sha`` (``baseline_sha`` for
    the first fragment); ``None`` is only used for a first baseline, which
    :func:`plan_fragments` never emits by itself.

    ``commits`` is the authoritative, ordered (oldest → newest) coverage record:
    it holds every commit of the slice exactly once, merge commits included, and
    is always between 1 and :data:`MAX_FRAGMENT` entries for a ``commit-range``
    fragment.  ``release`` and ``security`` fragments carry ``commits == ()``
    because they are events, not ranges; their ``head_sha`` is the commit the
    event is anchored to, or ``""`` when it has no commit anchor (``detail``
    then says why).

    ``total_commits`` is the size of the **whole planned range**, not of this
    fragment, so a consumer can assert that the fragments add up.  A fragment's
    own size is ``len(fragment.commits)`` (see :attr:`size`).
    """

    base_sha: str | None
    head_sha: str
    commits: tuple[str, ...]
    total_commits: int
    truncated_source: bool
    event_kind: str = "commit-range"
    event_key: str | None = None
    related_event_keys: tuple[str, ...] = ()
    detail: str | None = None

    @property
    def size(self) -> int:
        """Number of commits carried by this fragment."""
        return len(self.commits)

    @property
    def is_commit_range(self) -> bool:
        return self.event_kind == "commit-range"

    @property
    def event_id(self) -> str:
        """``event_kind`` + ``:`` + ``event_key`` (PROTOCOL.md §幂等键).

        ``commit-range`` fragments derive ``<from>..<to>`` from
        ``base_sha``/``head_sha`` (a ``None`` baseline renders as ``null``);
        release/security fragments carry their own key.
        """
        if self.event_key is not None:
            return f"{self.event_kind}:{self.event_key}"
        if not self.is_commit_range:  # pragma: no cover - guarded by construction
            raise ConfigError(
                f"{self.event_kind} fragment has no event_key",
                detail="only commit-range fragments derive their key from the shas",
            )
        return f"commit-range:{self.base_sha or NULL_BASELINE}..{self.head_sha}"


@dataclass(frozen=True, slots=True)
class RefSnapshot:
    """One observation of a ref, as recorded in the ledger.

    ``sha`` is ``None`` when the ref could not be found (deleted or invisible).
    ``ref_name`` is the fully qualified ref (``refs/heads/main``).
    """

    sha: str | None
    ref_name: str
    kind: Literal["branch", "tag"]

    def __post_init__(self) -> None:
        if not isinstance(self.ref_name, str) or not self.ref_name.strip():
            raise ConfigError("RefSnapshot.ref_name must be a non-empty string")
        if self.kind not in _REF_KINDS:
            raise ConfigError(
                f"RefSnapshot.kind must be 'branch' or 'tag'; got {self.kind!r}",
            )
        if self.sha is not None:
            object.__setattr__(self, "sha", _normalise_sha(self.sha, "RefSnapshot.sha"))


@dataclass(frozen=True, slots=True)
class Anomaly:
    """The verdict of comparing a previous ref snapshot with the current one.

    ``detail`` is human readable and carries the old and new SHA plus the
    reasoning, so the caller can build a ``history-reset`` event without
    re-deriving anything; the same values are also available structurally.
    """

    kind: AnomalyKind
    detail: str
    previous_sha: str | None = None
    current_sha: str | None = None
    ref_name: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ANOMALY_KINDS:
            raise ConfigError(f"unknown anomaly kind {self.kind!r}")

    @property
    def is_anomaly(self) -> bool:
        """True when the move is neither quiet nor a plain fast-forward."""
        return self.kind not in _QUIET_KINDS

    @property
    def needs_history_reset(self) -> bool:
        """True when the caller must open a ``history-reset`` task."""
        return self.kind in _HISTORY_RESET_KINDS

    @property
    def is_blocking(self) -> bool:
        """True when the scan must stop (``history-reset`` or BLOCKED)."""
        return self.kind in _BLOCKING_KINDS

    @property
    def history_reset_key(self) -> str | None:
        """``history-reset:<sha>`` event key, or ``None`` when not applicable.

        The *new* SHA is used when there is one (the head that must be
        re-baselined), otherwise the old SHA (a deleted ref).
        """
        if not self.needs_history_reset:
            return None
        return f"history-reset:{self.current_sha or self.previous_sha or NULL_BASELINE}"

    def to_dict(self) -> dict[str, str | None]:
        return {
            "kind": self.kind,
            "ref_name": self.ref_name,
            "previous_sha": self.previous_sha,
            "current_sha": self.current_sha,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class Classification:
    """Coarse grouping of changed paths — a priority *hint only*.

    ``groups`` always contains every category in :data:`PATH_CATEGORIES`, in
    that order, including empty ones, so ``unknown`` is never implicit.  Every
    input path appears in exactly one group (``paths`` keeps the input order),
    so nothing can be dropped by accident.
    """

    groups: tuple[tuple[str, tuple[str, ...]], ...]
    paths: tuple[str, ...]

    def group(self, category: str) -> tuple[str, ...]:
        """Paths in ``category`` (``()`` when the category is empty)."""
        for name, members in self.groups:
            if name == category:
                return members
        raise ConfigError(
            f"unknown path category {category!r}",
            detail=f"known categories: {', '.join(PATH_CATEGORIES)}",
        )

    @property
    def unknown(self) -> tuple[str, ...]:
        """Paths that matched no rule; explicitly reported, never ignored."""
        return self.group("unknown")

    @property
    def categories(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.groups)

    @property
    def total(self) -> int:
        return len(self.paths)

    @property
    def is_empty(self) -> bool:
        return not self.paths

    def as_dict(self) -> dict[str, list[str]]:
        """JSON-friendly projection for reports."""
        return {name: list(members) for name, members in self.groups}


# --------------------------------------------------------------------------
# path classification (hint only)
# --------------------------------------------------------------------------
#: Categories produced by :func:`classify_paths`, in display order.
#: ``unknown`` is a first-class outcome, not a failure.
PATH_CATEGORIES = ("tests", "docs", "ci", "deps", "source", "unknown")


def _lowered(values: Iterable[str]) -> frozenset[str]:
    """Normalise a rule table to lower case (paths are matched case-insensitively)."""
    return frozenset(value.lower() for value in values)


# Every table below is compared against the lower-cased path, so a file such as
# ``Pipfile`` or ``Jenkinsfile`` must be spelled in lower case in the table.
_CI_PREFIXES = (".github/", ".circleci/", ".buildkite/", "ci/", ".ci/")
_CI_FILES = _lowered(
    {
        ".gitlab-ci.yml",
        ".travis.yml",
        ".appveyor.yml",
        "appveyor.yml",
        "azure-pipelines.yml",
        "Jenkinsfile",
        "cloudbuild.yaml",
    }
)
_TEST_DIRS = _lowered({"tests", "test", "spec", "specs", "__tests__", "testdata"})
_TEST_FILE_RE = re.compile(r"^(?:test_.*\.py|.*_test\.(?:py|go|rb|js|ts|tsx|java|kt)|conftest\.py)$")
_TEST_SUFFIX_RE = re.compile(r".*\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$")
_DEP_FILES = _lowered(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "poetry.lock",
        "uv.lock",
        "Pipfile",
        "Pipfile.lock",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "go.mod",
        "go.sum",
        "Cargo.toml",
        "Cargo.lock",
        "Gemfile",
        "Gemfile.lock",
        "composer.json",
        "composer.lock",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "gradle.properties",
        "gradle.lockfile",
        "requirements.txt",
        "environment.yml",
    }
)
_DEP_FILE_RE = re.compile(r"^(?:requirements.*\.txt|constraints.*\.txt)$")
_DOC_DIRS = _lowered({"docs", "doc", "documentation", "website"})
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")
_SOURCE_DIRS = _lowered({"src", "lib", "pkg", "internal", "cmd", "app", "packages", "source"})
_SOURCE_SUFFIXES = (
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".vue",
    ".svelte",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".kts",
    ".scala",
    ".rb",
    ".php",
    ".cs",
    ".fs",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hpp",
    ".m",
    ".mm",
    ".swift",
    ".dart",
    ".ex",
    ".exs",
    ".erl",
    ".hs",
    ".lua",
    ".pl",
    ".sh",
    ".bash",
    ".ps1",
    ".bat",
    ".sql",
    ".proto",
    ".graphql",
    ".html",
    ".css",
    ".scss",
)


def classify_paths(paths: Iterable[str]) -> Classification:
    """Group ``paths`` into coarse categories for a priority hint.

    The result is **not** an authorization decision: a path in ``"ci"`` is not
    allowed to change CI configuration and a path in ``"deps"`` is not allowed to
    bump dependencies.  Categories only inform which task gets looked at first.

    Every input path is reported exactly once; ``unknown`` lists everything that
    matched no rule (classification is a hint only; an unknown path is never silently ignored:
    see ``docs/design.md``).
    """
    if isinstance(paths, str):
        raise ConfigError("classify_paths expects an iterable of paths, not a single string")
    buckets: dict[str, list[str]] = {category: [] for category in PATH_CATEGORIES}
    ordered: list[str] = []
    for raw in paths:
        if not isinstance(raw, str):
            raise ConfigError(f"paths must be strings; got {type(raw).__name__}")
        path = _clean_path(raw)
        ordered.append(path)
        buckets[_categorise(path)].append(path)
    groups = tuple((category, tuple(buckets[category])) for category in PATH_CATEGORIES)
    return Classification(groups=groups, paths=tuple(ordered))


def _clean_path(raw: str) -> str:
    """Reject the unusable and normalise the harmless (input is untrusted data)."""
    path = raw.strip()
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    if not path or "\x00" in path:
        raise ConfigError(
            "unusable changed path",
            detail=f"path={raw!r}; a path must be non-empty and must not contain NUL",
        )
    return path


def _categorise(path: str) -> str:
    """Return the category for one cleaned path (first matching rule wins)."""
    lowered = path.lower()
    filename = lowered.rpartition("/")[2]
    segments = lowered.split("/")
    if lowered.startswith(_CI_PREFIXES) or filename in _CI_FILES:
        return "ci"
    if any(segment in _TEST_DIRS for segment in segments[:-1]) or _TEST_FILE_RE.match(filename):
        return "tests"
    if _TEST_SUFFIX_RE.match(filename):
        return "tests"
    if filename in _DEP_FILES or _DEP_FILE_RE.match(filename):
        return "deps"
    if any(segment in _DOC_DIRS for segment in segments[:-1]) or lowered.endswith(_DOC_SUFFIXES):
        return "docs"
    if segments[0] in _SOURCE_DIRS or lowered.endswith(_SOURCE_SUFFIXES):
        return "source"
    return "unknown"


# --------------------------------------------------------------------------
# validation helpers
# --------------------------------------------------------------------------
def _normalise_sha(value: object, label: str) -> str:
    """Validate a full 40-hex SHA and lower-case it (never accept a guess)."""
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a 40-hex commit SHA; got {type(value).__name__}")
    candidate = value.strip().lower()
    if _FULL_SHA_RE.fullmatch(candidate) is None:
        raise ConfigError(f"{label} must be a full 40-hex commit SHA; got {value!r}")
    return candidate


def _validate_max_fragment(max_fragment: int) -> None:
    if isinstance(max_fragment, bool) or not isinstance(max_fragment, int):
        raise ConfigError(f"max_fragment must be an integer; got {max_fragment!r}")
    if max_fragment < 1:
        raise ConfigError(f"max_fragment must be >= 1; got {max_fragment}")
    if max_fragment > MAX_FRAGMENT:
        raise ConfigError(
            f"max_fragment must not exceed {MAX_FRAGMENT}",
            detail="the frozen contract caps task.commits at 250 items",
        )


# --------------------------------------------------------------------------
# commit graph access (one bounded, memoised reader per operation)
# --------------------------------------------------------------------------
class _CommitGraph:
    """Memoised, bounded reader over the commit parent graph of one repository."""

    __slots__ = ("_client", "_repo", "_limit", "_cache", "_fetches")

    def __init__(self, client: GitHubClient, repo: str, *, limit: int | None = None) -> None:
        self._client = client
        self._repo = repo
        # Resolved at call time (not as a default argument) so the bound can be
        # tightened in a test; the module constant stays the production value.
        self._limit = MAX_WALK_COMMITS if limit is None else limit
        self._cache: dict[str, CommitInfo] = {}
        self._fetches = 0

    def seed(self, commit: CommitInfo) -> None:
        """Record a commit the caller already has (e.g. from ``GET /compare``)."""
        self._cache.setdefault(commit.sha, commit)

    def get(self, sha: str) -> CommitInfo:
        """Return ``sha``'s commit, fetching it at most once.

        Raises :class:`HistoryIncompleteError` when the commit cannot be read or
        the bounded walk is exhausted: an unreadable parent is *unknown*, never
        "the end of history".
        """
        cached = self._cache.get(sha)
        if cached is not None:
            return cached
        if self._fetches >= self._limit:
            raise HistoryIncompleteError(
                f"refusing to reconstruct history beyond {self._limit} commits",
                detail=f"next commit to fetch: {sha}",
            )
        try:
            commit = self._client.get_commit(self._repo, sha)
        except NotFoundError as exc:
            raise HistoryIncompleteError(
                f"commit {sha} is not readable while reconstructing history",
                detail=(
                    "a missing parent makes the range unverifiable; the repository may be "
                    "incomplete (shallow clone / rewritten history) or not visible to this token"
                ),
            ) from exc
        self._fetches += 1
        self._cache[sha] = commit
        self._cache.setdefault(commit.sha, commit)
        return commit

    def closure(self, start: str) -> set[str]:
        """Return every commit reachable from ``start``, including ``start``."""
        seen: set[str] = set()
        stack = [start]
        while stack:
            sha = stack.pop()
            if sha in seen:
                continue
            seen.add(sha)
            stack.extend(self.get(sha).parents)
        return seen

    def topological_order(self, head: str, members: Iterable[str]) -> list[str]:
        """Order ``members`` oldest → newest (parents always precede children).

        The result is derived from the parent links only, so it is independent of
        the order the API happened to return commits in and never looks at
        timestamps.  ``head`` must be the newest member.
        """
        member_set = set(members)
        if head not in member_set:
            raise HistoryIncompleteError(
                f"head {head} is not part of the reconstructed range",
                detail=f"range members: {len(member_set)}",
            )
        order: list[str] = []
        done: set[str] = set()
        on_stack = {head}
        stack: list[tuple[str, Iterator[str]]] = [(head, iter(self.get(head).parents))]
        while stack:
            sha, parents = stack[-1]
            advanced = False
            for parent in parents:
                if parent not in member_set or parent in done:
                    continue
                if parent in on_stack:  # pragma: no cover - git graphs are acyclic
                    raise HistoryIncompleteError(
                        f"commit graph contains a cycle at {parent}",
                        detail="a cycle makes ancestry undecidable; refusing to guess",
                    )
                on_stack.add(parent)
                stack.append((parent, iter(self.get(parent).parents)))
                advanced = True
                break
            if not advanced:
                stack.pop()
                on_stack.discard(sha)
                done.add(sha)
                order.append(sha)
        if len(order) != len(member_set):
            raise HistoryIncompleteError(
                "reconstructed range is not connected to its head",
                detail=(
                    f"{len(order)} of {len(member_set)} commits are reachable from {head}; "
                    "the API returned commits that do not form a range"
                ),
            )
        return order


# --------------------------------------------------------------------------
# ancestry
# --------------------------------------------------------------------------
def is_ancestor(
    client: GitHubClient,
    *,
    repo: str,
    ancestor_sha: str,
    descendant_sha: str,
) -> bool:
    """Whether ``ancestor_sha`` is an ancestor of (or equal to) ``descendant_sha``.

    The answer is exact for the shapes GitHub produces — linear history, merge
    commits with two or more parents, and root commits — because it is computed
    from the parent links.  A commit is reachable from itself, so equal SHAs
    return ``True``.

    "Unreachable" is not "False": if a commit cannot be read, or the walk is
    longer than :data:`MAX_WALK_COMMITS`, :class:`HistoryIncompleteError` is
    raised so the caller cannot mistake an unknown for a rewound branch.
    """
    ancestor = _normalise_sha(ancestor_sha, "ancestor_sha")
    descendant = _normalise_sha(descendant_sha, "descendant_sha")
    graph = _CommitGraph(client, repo)
    # Validate both ends: a SHA nobody can read must fail closed, not silently
    # answer "not an ancestor" (a 404 can mean "not visible to this token").
    graph.get(ancestor)
    if ancestor == descendant:
        return True
    return ancestor in graph.closure(descendant)


# --------------------------------------------------------------------------
# range planning
# --------------------------------------------------------------------------
@dataclass(slots=True)
class _Plan:
    """Internal result of a range plan: fragments plus the data needed to relate events."""

    fragments: tuple[RangeFragment, ...] = ()
    order: tuple[str, ...] = ()
    dates: Mapping[str, str | None] = field(default_factory=dict)
    truncated: bool = False
    head_sha: str = ""


def plan_fragments(
    client: GitHubClient,
    *,
    repo: str,
    ref: str,
    baseline_sha: str | None,
    head_sha: str,
    max_fragment: int = MAX_FRAGMENT,
) -> list[RangeFragment]:
    """Split ``baseline..head`` into contiguous, contract-legal fragments.

    Returns fragments ordered oldest → newest; their commit tuples are
    contiguous, non-overlapping and together cover the range exactly once.  A
    baseline equal to the head yields ``[]``.

    ``baseline_sha=None`` also yields ``[]``: a first baseline is an explicit
    configuration decision (``baseline = "head"``), and this function never
    defaults to scanning the whole history (a first baseline is an explicit policy, never a
    full-history scan: see ``docs/design.md``).

    Raises :class:`HistoryResetRequiredError` when ``baseline_sha`` is not an
    ancestor of ``head_sha`` (rewritten or diverged history) and
    :class:`HistoryIncompleteError` when the range cannot be reconstructed
    exactly.  ``max_fragment`` may only lower the contract limit of 250.
    """
    return list(
        _plan_range(
            client,
            repo=repo,
            ref=ref,
            baseline_sha=baseline_sha,
            head_sha=head_sha,
            max_fragment=max_fragment,
        ).fragments
    )


def _plan_range(
    client: GitHubClient,
    *,
    repo: str,
    ref: str,
    baseline_sha: str | None,
    head_sha: str,
    max_fragment: int = MAX_FRAGMENT,
) -> _Plan:
    _validate_max_fragment(max_fragment)
    head = _normalise_sha(head_sha, "head_sha")
    if baseline_sha is None:
        # No recorded baseline: plan nothing.  detect_anomaly() reports
        # ``first-baseline`` and the caller applies the configured policy.
        return _Plan(head_sha=head)
    base = _normalise_sha(baseline_sha, "baseline_sha")
    if base == head:
        return _Plan(head_sha=head)

    comparison = client.compare(repo, base, head)
    if comparison.behind_by > 0 or comparison.status in {"behind", "diverged"}:
        raise HistoryResetRequiredError(
            f"{ref}: baseline {base} is not an ancestor of {head}",
            detail=(
                f"compare says status={comparison.status!r} with {comparison.behind_by} "
                "commit(s) on the baseline side; the upstream history was rewritten, so a "
                "history-reset task is required instead of a commit range"
            ),
        )

    graph = _CommitGraph(client, repo)
    if comparison.truncated:
        members = _rebuild_range(
            graph,
            base=base,
            head=head,
            ref=ref,
            expected=comparison.total_commits,
        )
        truncated = True
    else:
        if comparison.status not in {"ahead", "identical"}:  # pragma: no cover - GitHub's set
            raise HistoryIncompleteError(
                f"{ref}: compare returned an unusable status {comparison.status!r}",
                detail=f"baseline {base} head {head}",
            )
        members = _members_from_compare(
            graph,
            comparison_commits=comparison.commits,
            total=comparison.total_commits,
            base=base,
            head=head,
            ref=ref,
        )
        truncated = False

    order = graph.topological_order(head, members)
    fragments = _build_fragments(
        order,
        base=base,
        total=len(order),
        max_fragment=max_fragment,
        truncated=truncated,
    )
    dates = {sha: graph.get(sha).committed_at for sha in order}
    return _Plan(
        fragments=tuple(fragments),
        order=tuple(order),
        dates=dates,
        truncated=truncated,
        head_sha=head,
    )


def _members_from_compare(
    graph: _CommitGraph,
    *,
    comparison_commits: Sequence[CommitInfo],
    total: int,
    base: str,
    head: str,
    ref: str,
) -> set[str]:
    """Trust the untruncated compare result, but check it is self-consistent."""
    members = [commit.sha for commit in comparison_commits]
    if len(members) != total:
        raise HistoryIncompleteError(
            f"{ref}: compare reported {total} commit(s) but returned {len(members)}",
            detail=f"baseline {base} head {head}",
        )
    if len(set(members)) != len(members):
        raise HistoryIncompleteError(
            f"{ref}: compare returned the same commit twice",
            detail="a duplicate would double-count a commit in the range",
        )
    if not members:
        raise HistoryIncompleteError(
            f"{ref}: compare found no commits between {base} and {head}",
            detail="two different commits must differ by at least one commit",
        )
    if head not in members:
        raise HistoryIncompleteError(
            f"{ref}: compare did not include the head commit {head}",
            detail="the range would not cover the head, so it cannot be complete",
        )
    for commit in comparison_commits:
        graph.seed(commit)
    return set(members)


def _rebuild_range(
    graph: _CommitGraph,
    *,
    base: str,
    head: str,
    ref: str,
    expected: int,
) -> set[str]:
    """Reconstruct a truncated range from the parent graph, or fail closed.

    The parent walk from ``head`` (cut at ``base``) yields a superset of the
    range: every commit of ``base..head`` is reachable from ``head`` without
    passing through ``base``, so it is visited.  That makes the API's own
    ``total_commits`` a usable proof: equal sizes mean the walk *is* the range.
    When the walk is larger (a merged side line reaches past the baseline) the
    commits reachable from the baseline are subtracted, and the count is checked
    again.
    """
    if expected < 1:  # pragma: no cover - truncated implies total_commits >= 1
        raise HistoryIncompleteError(
            f"{ref}: truncated compare reported {expected} commit(s)",
            detail=f"baseline {base} head {head}; a truncated range must be non-empty",
        )
    collected: set[str] = set()
    found_base = False
    stack = [head]
    while stack:
        sha = stack.pop()
        if sha == base:
            found_base = True
            continue
        if sha in collected:
            continue
        commit = graph.get(sha)
        collected.add(sha)
        stack.extend(commit.parents)
    if not found_base:
        raise HistoryResetRequiredError(
            f"{ref}: baseline {base} is not reachable from {head}",
            detail=(
                f"walked {len(collected)} commit(s) from {head} to the roots without meeting "
                "the baseline; the upstream history was rewritten"
            ),
        )
    if len(collected) < expected:
        raise HistoryIncompleteError(
            f"{ref}: reconstructed {len(collected)} commit(s) but the API reported {expected}",
            detail=(
                "the walk is a superset of the range, so it can never be smaller: the commit "
                "graph and the compare result contradict each other"
            ),
        )
    if len(collected) > expected:
        reachable_from_base = graph.closure(base)
        collected -= reachable_from_base
        if len(collected) != expected:
            raise HistoryIncompleteError(
                f"{ref}: reconstructed {len(collected)} commit(s) but the API reported {expected}",
                detail=(
                    "commits reachable from the baseline were removed, but the remainder still "
                    "does not match the reported range size"
                ),
            )
    return collected


def _build_fragments(
    order: Sequence[str],
    *,
    base: str,
    total: int,
    max_fragment: int,
    truncated: bool,
) -> list[RangeFragment]:
    """Cut the ordered commit list into consecutive chunks of at most ``max_fragment``."""
    fragments: list[RangeFragment] = []
    previous_head: str = base
    for start in range(0, len(order), max_fragment):
        chunk = tuple(order[start : start + max_fragment])
        fragments.append(
            RangeFragment(
                base_sha=previous_head,
                head_sha=chunk[-1],
                commits=chunk,
                total_commits=total,
                truncated_source=truncated,
            )
        )
        previous_head = chunk[-1]
    return fragments


# --------------------------------------------------------------------------
# anomalies
# --------------------------------------------------------------------------
def detect_anomaly(
    client: GitHubClient,
    *,
    repo: str,
    ref: str,
    previous: RefSnapshot | None,
    current: RefSnapshot,
) -> Anomaly:
    """Compare the recorded ref snapshot with the current one.

    ``previous is None`` → ``first-baseline`` (or ``ref-missing`` when the ref
    does not exist at all).  ``current.sha is None`` → ``ref-deleted``.  A
    descendant move is ``fast-forward``; a move to an ancestor is
    ``history-reset``; a diverged move is ``force-push``; a tag that moves
    sideways or backwards is ``tag-move``.

    "Never fast-forward past unverified history": when ancestry cannot be
    decided (a missing commit, a walk that is too long) the result is
    ``unreachable``, which is blocking, rather than ``fast-forward``.
    """
    ref_name = current.ref_name or ref
    if previous is None:
        if current.sha is None:
            return Anomaly(
                kind="ref-missing",
                detail=(
                    f"{ref_name}: the ref does not exist and no baseline was recorded; "
                    "nothing can be scanned until it reappears or the configuration changes"
                ),
                ref_name=ref_name,
            )
        if not _commit_exists(client, repo, current.sha):
            return Anomaly(
                kind="unreachable",
                detail=(
                    f"{ref_name}: first observation is {current.sha} but that commit is not "
                    "readable with the current credentials; refusing to baseline blind"
                ),
                current_sha=current.sha,
                ref_name=ref_name,
            )
        return Anomaly(
            kind="first-baseline",
            detail=(
                f"{ref_name}: no baseline recorded, first observed sha {current.sha}; "
                "the configured baseline policy decides whether to scan history or start here"
            ),
            current_sha=current.sha,
            ref_name=ref_name,
        )

    if previous.ref_name != current.ref_name or previous.kind != current.kind:
        return Anomaly(
            kind="history-reset",
            detail=(
                f"{previous.ref_name} ({previous.kind}) is now {current.ref_name} "
                f"({current.kind}); a renamed or re-kinded ref invalidates the recorded cursor, "
                "so the old baseline can no longer be trusted"
            ),
            previous_sha=previous.sha,
            current_sha=current.sha,
            ref_name=ref_name,
        )

    if current.sha is None:
        return Anomaly(
            kind="ref-deleted",
            detail=(
                f"{ref_name} previously pointed at {previous.sha} and has been deleted; "
                "history cannot be advanced or discarded automatically"
            ),
            previous_sha=previous.sha,
            current_sha=None,
            ref_name=ref_name,
        )

    if previous.sha is None:
        return Anomaly(
            kind="first-baseline",
            detail=(f"{ref_name}: the recorded baseline holds no sha, first observed sha {current.sha}"),
            current_sha=current.sha,
            ref_name=ref_name,
        )

    if previous.sha == current.sha:
        return Anomaly(
            kind="none",
            detail=f"{ref_name} is unchanged at {current.sha}",
            previous_sha=previous.sha,
            current_sha=current.sha,
            ref_name=ref_name,
        )

    try:
        if is_ancestor(client, repo=repo, ancestor_sha=previous.sha, descendant_sha=current.sha):
            return Anomaly(
                kind="fast-forward",
                detail=(
                    f"{ref_name} advanced from {previous.sha} to {current.sha}; "
                    f"{previous.sha} is an ancestor of {current.sha}"
                ),
                previous_sha=previous.sha,
                current_sha=current.sha,
                ref_name=ref_name,
            )
        rewound = is_ancestor(client, repo=repo, ancestor_sha=current.sha, descendant_sha=previous.sha)
    except HistoryIncompleteError as exc:
        return Anomaly(
            kind="unreachable",
            detail=(f"{ref_name}: cannot decide between {previous.sha} and {current.sha}: {exc.message}"),
            previous_sha=previous.sha,
            current_sha=current.sha,
            ref_name=ref_name,
        )

    if current.kind == "tag":
        direction = "an ancestor of" if rewound else "not a descendant of"
        return Anomaly(
            kind="tag-move",
            detail=(
                f"{ref_name} was retargeted from {previous.sha} to {current.sha}; "
                f"{current.sha} is {direction} {previous.sha}, so this is a tag move"
            ),
            previous_sha=previous.sha,
            current_sha=current.sha,
            ref_name=ref_name,
        )
    if rewound:
        return Anomaly(
            kind="history-reset",
            detail=(
                f"{ref_name} was rewound from {previous.sha} to {current.sha}; the new head is "
                "an ancestor of the recorded head, so history was rewritten"
            ),
            previous_sha=previous.sha,
            current_sha=current.sha,
            ref_name=ref_name,
        )
    return Anomaly(
        kind="force-push",
        detail=(
            f"{ref_name} moved from {previous.sha} to {current.sha}; neither commit is an "
            "ancestor of the other, so the history diverged and cannot be fast-forwarded"
        ),
        previous_sha=previous.sha,
        current_sha=current.sha,
        ref_name=ref_name,
    )


def _commit_exists(client: GitHubClient, repo: str, sha: str) -> bool:
    """Whether ``sha`` is readable (an unreadable commit is never a baseline)."""
    try:
        client.get_commit(repo, sha)
    except NotFoundError:
        return False
    return True


# --------------------------------------------------------------------------
# event planning
# --------------------------------------------------------------------------
def plan_events(
    client: GitHubClient,
    *,
    repo: str,
    ref: str,
    baseline_sha: str | None,
    head_sha: str,
    releases: Iterable[ReleaseInfo] = (),
    advisories: Iterable[AdvisoryInfo] = (),
    max_fragment: int = MAX_FRAGMENT,
) -> list[RangeFragment]:
    """Combine commit-range fragments with release and security events.

    The commit-range fragments come from :func:`plan_fragments` unchanged.  Each
    release becomes its own ``release:<id>`` event and each advisory its own
    ``security:<GHSA>@<updated_at>`` event, because the protocol gives every kind
    its own identity (``PROTOCOL.md`` §幂等键).  When a release's tag points inside
    a commit-range fragment, or an advisory was published after one of the
    fragment's commits, **both** events are kept and the overlap is recorded on
    each side via ``related_event_keys`` — overlaps are reported, never
    deduplicated away (cross-type duplicates are allowed as independent events, with the
    association recorded on both: see ``docs/design.md``).

    Ordering is deterministic: commit ranges oldest → newest, then releases
    (anchor position, then release id), then advisories (GHSA id, then
    ``updated_at``).
    """
    plan = _plan_range(
        client,
        repo=repo,
        ref=ref,
        baseline_sha=baseline_sha,
        head_sha=head_sha,
        max_fragment=max_fragment,
    )
    fragments = list(plan.fragments)
    positions = {sha: index for index, sha in enumerate(plan.order)}
    chunk_of = {sha: index // max_fragment for index, sha in enumerate(plan.order)}
    extra_relations: dict[int, set[str]] = {}

    release_rows: list[tuple[tuple[int, int], RangeFragment]] = []
    for release in releases:
        event_key = str(release.id)
        event_id = f"release:{event_key}"
        anchor, note = _resolve_tag(client, repo, release.tag_name)
        related: list[str] = []
        chunk_index: int | None = None
        if anchor is not None and anchor in positions:
            chunk_index = chunk_of[anchor]
            fragment = fragments[chunk_index]
            related.append(fragment.event_id)
            extra_relations.setdefault(chunk_index, set()).add(event_id)
            note = (
                f"tag {release.tag_name} targets {anchor}, which is inside "
                f"{fragment.event_id} (position {positions[anchor] + 1} of {len(plan.order)})"
            )
        elif anchor is not None:
            note = (
                f"tag {release.tag_name} targets {anchor}, which is not part of the scanned "
                "range; the release is still its own event"
            )
        detail = f"release {release.id} ({release.tag_name}): {note}"
        row = RangeFragment(
            base_sha=None,
            head_sha=anchor or "",
            commits=(),
            total_commits=len(plan.order),
            truncated_source=False,
            event_kind="release",
            event_key=event_key,
            related_event_keys=tuple(related),
            detail=detail,
        )
        sort_key = (chunk_index if chunk_index is not None else len(fragments), release.id)
        release_rows.append((sort_key, row))

    advisory_rows: list[tuple[tuple[str, str], RangeFragment]] = []
    for advisory in advisories:
        event_key = f"{advisory.ghsa_id}@{advisory.updated_at}"
        event_id = f"security:{event_key}"
        since = advisory.published_at or advisory.updated_at
        related: list[str] = []
        for index, fragment in enumerate(fragments):
            if any(_at_or_after(plan.dates.get(sha), since) for sha in fragment.commits):
                related.append(fragment.event_id)
                extra_relations.setdefault(index, set()).add(event_id)
        if related:
            detail = (
                f"advisory {advisory.ghsa_id} ({advisory.severity or 'unknown severity'}) "
                f"published {since}; it overlaps {len(related)} commit-range fragment(s)"
            )
        elif not _canonical_instant(since):
            detail = (
                f"advisory {advisory.ghsa_id} ({advisory.severity or 'unknown severity'}) "
                f"publication time {since!r} is not a canonical ISO-8601 UTC instant, so no "
                "fragment overlap was recorded"
            )
        else:
            detail = (
                f"advisory {advisory.ghsa_id} ({advisory.severity or 'unknown severity'}) "
                f"published {since}; no commit in the scanned range is at or after it, so no "
                "fragment overlap was recorded"
            )
        advisory_rows.append(
            (
                (advisory.ghsa_id, advisory.updated_at),
                RangeFragment(
                    base_sha=None,
                    head_sha="",
                    commits=(),
                    total_commits=len(plan.order),
                    truncated_source=False,
                    event_kind="security",
                    event_key=event_key,
                    related_event_keys=tuple(related),
                    detail=detail,
                ),
            )
        )

    for index, related in extra_relations.items():
        fragment = fragments[index]
        fragments[index] = _replace_relations(fragment, related)

    release_rows.sort(key=lambda row: row[0])
    advisory_rows.sort(key=lambda row: row[0])
    return [
        *fragments,
        *(row for _, row in release_rows),
        *(row for _, row in advisory_rows),
    ]


def _replace_relations(fragment: RangeFragment, extra: set[str]) -> RangeFragment:
    merged = tuple(sorted(set(fragment.related_event_keys) | extra))
    return RangeFragment(
        base_sha=fragment.base_sha,
        head_sha=fragment.head_sha,
        commits=fragment.commits,
        total_commits=fragment.total_commits,
        truncated_source=fragment.truncated_source,
        event_kind=fragment.event_kind,
        event_key=fragment.event_key,
        related_event_keys=merged,
        detail=fragment.detail,
    )


def _resolve_tag(client: GitHubClient, repo: str, tag_name: str) -> tuple[str | None, str]:
    """Resolve a release's tag to a commit SHA, reporting why it may not resolve.

    A release can outlive its tag; that is reported as an unresolved anchor
    rather than raised, because the release id is still a valid event.
    """
    if not isinstance(tag_name, str) or not tag_name.strip():
        return None, "the release has no usable tag name, so it has no commit anchor"
    try:
        info = client.get_ref(repo, f"refs/tags/{tag_name}")
    except NotFoundError:
        return None, f"tag {tag_name} no longer exists, so the release has no commit anchor"
    if info.commit_sha is None:
        return None, f"tag {tag_name} does not peel to a commit, so it has no commit anchor"
    return info.commit_sha, f"resolved tag {tag_name}"


def _canonical_instant(value: str | None) -> bool:
    """Whether ``value`` is the one ISO-8601 shape GitHub emits for timestamps."""
    return value is not None and _CANONICAL_INSTANT_RE.fullmatch(value) is not None


def _at_or_after(value: str | None, since: str | None) -> bool:
    """Whether an ISO-8601 timestamp is at or after ``since``.

    GitHub returns UTC timestamps in one fixed shape, which is lexicographically
    ordered.  Anything else is treated as "unknown" and never creates a relation,
    so an odd value cannot invent an overlap.
    """
    if not _canonical_instant(value) or not _canonical_instant(since):
        return False
    return value >= since


__all__ = [
    "ANOMALY_KINDS",
    "MAX_FRAGMENT",
    "MAX_WALK_COMMITS",
    "NULL_BASELINE",
    "PATH_CATEGORIES",
    "Anomaly",
    "AnomalyKind",
    "Classification",
    "EventKind",
    "HistoryError",
    "HistoryIncompleteError",
    "HistoryResetRequiredError",
    "RangeFragment",
    "RefSnapshot",
    "classify_paths",
    "detect_anomaly",
    "is_ancestor",
    "plan_events",
    "plan_fragments",
]

"""Tests for :mod:`upstream_sync.history` (task U03).

Every test is named ``test_u03_*`` so the acceptance evidence is greppable
(``docs/architecture.md`` §Testing conventions).  Nothing opens a socket: the
commit graphs are synthetic, and the only external process is ``git`` — used by
one test that cross-checks :func:`is_ancestor` against
``git merge-base --is-ancestor`` and skips cleanly when git is absent.

The U03 acceptance criteria are covered by
:func:`test_u03_linear_range_is_one_fragment` (small range),
:func:`test_u03_truncated_range_splits_into_contiguous_fragments` (>250 commits),
:func:`test_u03_merge_commit_inside_range_counts_once` (merge commit),
:func:`test_u03_force_push_detected` (force push), and
:func:`test_u03_release_overlap_is_reported_on_both_sides` (release overlap).
"""

from __future__ import annotations

import pytest
from support.gitgraph import (
    SyntheticGraph,
    git_available,
    git_is_ancestor,
    make_client,
    materialise_with_git,
    read_git_parents,
)

from upstream_sync.errors import ConfigError, StateError
from upstream_sync.github.api import AdvisoryInfo, ReleaseInfo
from upstream_sync.github.transport import Headers, Response
from upstream_sync.history import (
    ANOMALY_KINDS,
    MAX_FRAGMENT,
    MAX_WALK_COMMITS,
    PATH_CATEGORIES,
    Anomaly,
    Classification,
    HistoryError,
    HistoryIncompleteError,
    HistoryResetRequiredError,
    RangeFragment,
    RefSnapshot,
    classify_paths,
    detect_anomaly,
    is_ancestor,
    plan_events,
    plan_fragments,
)

GIT_SHA = "a" * 40


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------
def _serve(graph: SyntheticGraph, **fake_options):
    """Return ``(fake, client)`` for ``graph``; client retries are disabled."""
    fake, transport = graph.serve(**fake_options)
    return fake, make_client(transport)


def _plan(graph: SyntheticGraph, client, base: str | None, head: str, **options):
    return plan_fragments(
        client,
        repo=graph.full_name,
        ref=f"refs/heads/{graph.default_branch}",
        baseline_sha=base,
        head_sha=head,
        **options,
    )


def _snapshot(sha: str | None, kind: str = "branch", name: str = "refs/heads/main") -> RefSnapshot:
    return RefSnapshot(sha=sha, ref_name=name, kind=kind)  # type: ignore[arg-type]


def _anomaly(graph: SyntheticGraph, client, previous, current) -> Anomaly:
    return detect_anomaly(
        client,
        repo=graph.full_name,
        ref=current.ref_name,
        previous=previous,
        current=current,
    )


def _release(release_id: int = 1, tag: str = "v1.0.0", **options) -> ReleaseInfo:
    return ReleaseInfo(
        id=release_id,
        tag_name=tag,
        name=options.pop("name", tag),
        draft=options.pop("draft", False),
        prerelease=options.pop("prerelease", False),
        published_at=options.pop("published_at", "2024-01-01T00:00:00Z"),
        html_url=f"https://github.com/Owner/Upstream/releases/tag/{tag}",
        body=options.pop("body", ""),
    )


def _advisory(ghsa: str = "GHSA-aaaa-bbbb-cccc", **options) -> AdvisoryInfo:
    return AdvisoryInfo(
        ghsa_id=ghsa,
        cve_id=options.pop("cve_id", None),
        summary=options.pop("summary", "synthetic advisory"),
        severity=options.pop("severity", "high"),
        published_at=options.pop("published_at", "2024-01-01T00:00:00Z"),
        updated_at=options.pop("updated_at", "2024-01-02T00:00:00Z"),
        html_url=None,
        withdrawn_at=None,
    )


def _flat(fragments) -> list[str]:
    return [sha for fragment in fragments for sha in fragment.commits]


def _assert_parents_first(graph: SyntheticGraph, commits) -> None:
    """Every commit appears after all of its parents that are in the same list."""
    position = {sha: index for index, sha in enumerate(commits)}
    for sha in commits:
        for parent in graph.commits[sha].parents:
            if parent in position:
                assert position[parent] < position[sha], f"parent {parent} came after child {sha}"


def _assert_fragments_cover(graph: SyntheticGraph, fragments, base: str | None, head: str) -> None:
    """Contiguous, non-overlapping, complete, ordered and contract-legal coverage."""
    assert fragments, "a non-empty range must produce at least one fragment"
    flat = _flat(fragments)
    expected = graph.range_set(base, head)
    assert len(flat) == len(set(flat)), "a commit was emitted twice"
    assert set(flat) == expected, "the fragments do not cover the range exactly"
    _assert_parents_first(graph, flat)
    if _is_linear_range(graph, expected):
        # Only a chain has one canonical oldest-first order; a DAG has many.
        assert flat == graph.rev_list(head, base), "the flat order is not the topological order"
    for fragment in fragments:
        assert 1 <= fragment.size <= MAX_FRAGMENT
        assert fragment.size == len(fragment.commits)
        assert fragment.event_kind == "commit-range"
        assert len(set(fragment.commits)) == fragment.size
        _assert_parents_first(graph, fragment.commits)
        assert fragment.commits[-1] == fragment.head_sha
        assert fragment.total_commits == len(expected)
    assert fragments[0].base_sha == base
    for previous, fragment in zip(fragments, fragments[1:], strict=False):
        assert fragment.base_sha == previous.head_sha


def _is_linear_range(graph: SyntheticGraph, members) -> bool:
    """Whether the commit set is a single chain (so its topological order is unique).

    Two parentless members, or any fork/join, admit more than one valid
    parents-first order, so only a strict chain can be compared position by
    position.
    """
    children: dict[str, int] = dict.fromkeys(members, 0)
    parents_inside: dict[str, int] = dict.fromkeys(members, 0)
    for sha in members:
        for parent in graph.commits[sha].parents:
            if parent in children:
                children[parent] += 1
                parents_inside[sha] += 1
    sources = sum(1 for count in parents_inside.values() if count == 0)
    return (
        sources == 1
        and all(count <= 1 for count in children.values())
        and all(count <= 1 for count in parents_inside.values())
    )


# --------------------------------------------------------------------------
# plan_fragments: linear history
# --------------------------------------------------------------------------
def test_u03_linear_range_is_one_fragment():
    """A range smaller than the cap is a single fragment with the exact commit list."""
    graph = SyntheticGraph()
    chain = graph.linear(12)
    _, client = _serve(graph)
    base, head = chain[2], chain[-1]

    fragments = _plan(graph, client, base, head)

    assert len(fragments) == 1
    fragment = fragments[0]
    assert isinstance(fragment, RangeFragment)
    # chain[2] is the baseline, so the range is chain[3:] — exact order, oldest first.
    assert fragment.commits == tuple(chain[3:])
    assert fragment.base_sha == base
    assert fragment.head_sha == head
    assert fragment.event_kind == "commit-range"
    assert fragment.event_id == f"commit-range:{base}..{head}"
    assert fragment.total_commits == 9
    assert fragment.truncated_source is False
    assert fragment.related_event_keys == ()
    _assert_fragments_cover(graph, fragments, base, head)


def test_u03_first_baseline_plans_nothing():
    """No recorded baseline plans no range: history is never scanned by default."""
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)

    assert _plan(graph, client, None, chain[-1]) == []


def test_u03_identical_baseline_and_head_plans_nothing():
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)

    assert _plan(graph, client, chain[-1], chain[-1]) == []


def test_u03_single_commit_range_is_one_fragment():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    fragments = _plan(graph, client, chain[-2], chain[-1])

    assert _flat(fragments) == [chain[-1]]
    assert fragments[0].size == 1


def test_u03_fragment_size_honours_a_lower_cap():
    """``max_fragment`` may only lower the contract cap; coverage stays exact."""
    graph = SyntheticGraph()
    chain = graph.linear(11)
    _, client = _serve(graph)
    base, head = chain[0], chain[-1]

    fragments = _plan(graph, client, base, head, max_fragment=3)

    assert [fragment.size for fragment in fragments] == [3, 3, 3, 1]
    _assert_fragments_cover(graph, fragments, base, head)


@pytest.mark.parametrize("bad_cap", [0, -1, MAX_FRAGMENT + 1, 10_000])
def test_u03_max_fragment_above_the_contract_cap_is_rejected(bad_cap):
    graph = SyntheticGraph()
    chain = graph.linear(4)
    _, client = _serve(graph)

    with pytest.raises(ConfigError):
        _plan(graph, client, chain[0], chain[-1], max_fragment=bad_cap)


def test_u03_range_order_is_topological_not_by_date():
    """Timestamps are forged/irrelevant: ordering comes from the parent links only."""
    graph = SyntheticGraph()
    root = graph.add(message="root", at="2024-06-01T00:00:00Z")
    newer = graph.add(parents=(root,), message="newer", at="2024-05-01T00:00:00Z")
    newest = graph.add(parents=(newer,), message="newest", at="2024-04-01T00:00:00Z")
    graph.branches["main"] = newest
    _, client = _serve(graph)

    fragments = _plan(graph, client, root, newest)

    # A date sort would produce newest, newer, root; the parent graph wins.
    assert _flat(fragments) == [newer, newest]


# --------------------------------------------------------------------------
# plan_fragments: > 250 commits, truncated compare
# --------------------------------------------------------------------------
def test_u03_truncated_range_splits_into_contiguous_fragments():
    """600 commits behind a 250-commit compare cap: 250 + 250 + 100, exact coverage."""
    graph = SyntheticGraph()
    chain = graph.linear(601)  # 601 commits so the range itself is exactly 600
    base, head = chain[0], chain[-1]
    fake, client = _serve(graph)

    comparison = client.compare(graph.full_name, base, head)
    assert comparison.truncated is True, "the fixture must exercise the truncated path"
    assert comparison.total_commits == 600

    fragments = _plan(graph, client, base, head)

    assert [fragment.size for fragment in fragments] == [250, 250, 100]
    assert [fragment.head_sha for fragment in fragments] == [
        chain[250],
        chain[500],
        chain[600],
    ]
    assert all(fragment.truncated_source is True for fragment in fragments)
    assert all(fragment.total_commits == 600 for fragment in fragments)
    _assert_fragments_cover(graph, fragments, base, head)

    # No gap and no duplicate at the seams, regardless of how the cap fell.
    seams = [
        (fragments[0].commits[-1], fragments[1].commits[0]),
        (fragments[1].commits[-1], fragments[2].commits[0]),
    ]
    for previous, following in seams:
        assert graph.commits[following].parents == (previous,)
    # The rebuild must be request-driven, not silently reuse the capped list.
    assert fake.requests, "the fake must have been used"


def test_u03_truncated_range_rebuilds_from_graph_not_from_the_capped_list():
    """A truncated compare whose commit list is useless must not shorten the range."""
    graph = SyntheticGraph()
    chain = graph.linear(601)
    base, head = chain[0], chain[-1]
    fake, client = _serve(graph)

    def lying_compare(request, spec):  # noqa: ARG001 - the handler signature is fixed
        # GitHub caps the list at 250; a hostile/buggy server might return even less.
        payload = {
            "status": "ahead",
            "ahead_by": 600,
            "behind_by": 0,
            "total_commits": 600,
            "commits": [fake.repo(graph.full_name).commits[head].api_payload()],
            "files": [],
        }
        return Response(status=200, headers=Headers({}), payload=payload)

    fake.route("GET", "/repos/{owner}/{repo}/compare/{spec:path}", lying_compare)

    fragments = _plan(graph, client, base, head)

    assert [fragment.size for fragment in fragments] == [250, 250, 100]
    _assert_fragments_cover(graph, fragments, base, head)


def test_u03_truncated_range_with_a_merged_side_line_subtracts_baseline_history():
    """A merge can drag commits older than the baseline into the walk; they are removed."""
    graph = SyntheticGraph()
    root = graph.add(message="root", branch="main")
    main = graph.linear(400, branch="main")
    base = main[99]
    graph.fork("side", from_ref=root)
    graph.linear(10, branch="side", prefix="side")
    head = graph.merge("main", "side")
    _, client = _serve(graph)

    assert len(graph.range_set(base, head)) == 311
    comparison = client.compare(graph.full_name, base, head)
    assert comparison.truncated is True

    fragments = _plan(graph, client, base, head)

    assert sum(fragment.size for fragment in fragments) == 311
    assert [fragment.size for fragment in fragments] == [250, 61]
    _assert_fragments_cover(graph, fragments, base, head)
    # root is reachable from the baseline, so it must not be reported as upstream work.
    assert root not in set(_flat(fragments))


def test_u03_truncated_rebuild_beyond_the_walk_bound_fails_closed(monkeypatch):
    graph = SyntheticGraph()
    chain = graph.linear(601)
    _, client = _serve(graph)
    monkeypatch.setattr("upstream_sync.history.MAX_WALK_COMMITS", 25)

    with pytest.raises(HistoryIncompleteError) as caught:
        _plan(graph, client, chain[0], chain[-1])

    assert "25 commits" in caught.value.message
    assert isinstance(caught.value, StateError)


def test_u03_truncated_rebuild_with_a_missing_commit_fails_closed():
    """An unreadable parent is "unknown", never "end of history" and never a short range."""
    graph = SyntheticGraph()
    chain = graph.linear(601)
    fake, client = _serve(graph)
    del fake.repo(graph.full_name).commits[chain[400]]

    def truncated_compare(request, spec):  # noqa: ARG001 - fixed handler signature
        # Report the range the branch really has; the rebuild must still fail.
        payload = {
            "status": "ahead",
            "ahead_by": 600,
            "behind_by": 0,
            "total_commits": 600,
            "commits": [],
            "files": [],
        }
        return Response(status=200, headers=Headers({}), payload=payload)

    fake.route("GET", "/repos/{owner}/{repo}/compare/{spec:path}", truncated_compare)

    with pytest.raises(HistoryIncompleteError) as caught:
        _plan(graph, client, chain[0], chain[-1])

    assert chain[400] in caught.value.message


def test_u03_truncated_rebuild_with_a_contradictory_count_fails_closed():
    graph = SyntheticGraph()
    chain = graph.linear(301)
    base, head = chain[0], chain[-1]
    fake, client = _serve(graph)

    def over_reporting_compare(request, spec):  # noqa: ARG001 - fixed handler signature
        payload = {
            "status": "ahead",
            "ahead_by": 900,
            "behind_by": 0,
            "total_commits": 900,  # the graph only has 300 commits in this range
            "commits": [],
            "files": [],
        }
        return Response(status=200, headers=Headers({}), payload=payload)

    fake.route("GET", "/repos/{owner}/{repo}/compare/{spec:path}", over_reporting_compare)

    with pytest.raises(HistoryIncompleteError):
        _plan(graph, client, base, head)


# --------------------------------------------------------------------------
# plan_fragments: merge commits
# --------------------------------------------------------------------------
def test_u03_merge_commit_inside_range_counts_once():
    """A merge is part of the range exactly once; its parents are not re-counted."""
    graph = SyntheticGraph()
    trunk = graph.linear(4, prefix="trunk")
    graph.fork("feature", from_ref=trunk[1])
    feature = graph.linear(3, branch="feature", prefix="feature")
    merge = graph.merge("main", "feature")
    tail = graph.linear(2, prefix="tail")
    base, head = trunk[0], tail[-1]
    _, client = _serve(graph)

    fragments = _plan(graph, client, base, head)

    flat = _flat(fragments)
    assert merge in flat
    assert graph.commits[merge].parents == (trunk[-1], feature[-1])
    assert len(flat) == len(set(flat))
    assert set(flat) == graph.range_set(base, head)
    assert flat.count(trunk[-1]) == 1
    assert flat.count(feature[-1]) == 1
    _assert_fragments_cover(graph, fragments, base, head)


def test_u03_merge_commit_as_range_head():
    """The head itself may be the merge; coverage must still be exact."""
    graph = SyntheticGraph()
    trunk = graph.linear(5, prefix="trunk")
    graph.fork("feature", from_ref=trunk[2])
    feature = graph.linear(2, branch="feature", prefix="feature")
    merge = graph.merge("main", "feature")
    _, client = _serve(graph)

    fragments = _plan(graph, client, trunk[0], merge)

    flat = _flat(fragments)
    assert flat[-1] == merge, "the merge must be the newest commit"
    assert graph.commits[flat[-2]].sha in graph.commits[merge].parents
    assert set(flat) == graph.range_set(trunk[0], merge)
    _assert_fragments_cover(graph, fragments, trunk[0], merge)
    assert feature[-1] in flat


def test_u03_merge_of_two_roots_is_covered():
    """An octopus-free but rootless-ancestry merge still looks like a normal range."""
    graph = SyntheticGraph()
    left = graph.add(message="left root", branch="left")
    right = graph.add(message="right root")
    graph.branches["right"] = right
    graph.linear(2, branch="left", prefix="left")
    graph.linear(2, branch="right", prefix="right")
    merge = graph.merge("left", "right")
    _, client = _serve(graph)

    fragments = _plan(graph, client, left, merge)

    flat = _flat(fragments)
    assert set(flat) == graph.range_set(left, merge)
    # The right root is not an ancestor of the left root but is part of head's range.
    assert right in flat
    _assert_fragments_cover(graph, fragments, left, merge)


# --------------------------------------------------------------------------
# plan_fragments: refusals
# --------------------------------------------------------------------------
def test_u03_plan_fragments_refuses_a_diverged_baseline():
    """A force-pushed baseline must become a history-reset task, not a fake range."""
    graph = SyntheticGraph()
    trunk = graph.linear(3, prefix="trunk")
    graph.fork("rewritten", from_ref=trunk[0])
    graph.linear(3, branch="rewritten", prefix="rewritten")
    _, client = _serve(graph)

    with pytest.raises(HistoryResetRequiredError) as caught:
        _plan(graph, client, trunk[-1], graph.branches["rewritten"])

    assert "not an ancestor" in caught.value.message
    assert isinstance(caught.value, HistoryError)
    assert caught.value.exit_code == StateError.exit_code


def test_u03_plan_fragments_refuses_a_rewound_baseline():
    """A baseline that is newer than the head means the ref was rewound."""
    graph = SyntheticGraph()
    chain = graph.linear(6)
    _, client = _serve(graph)

    with pytest.raises(HistoryResetRequiredError):
        _plan(graph, client, chain[-1], chain[-4])


def test_u03_plan_fragments_rejects_a_malformed_sha():
    graph = SyntheticGraph()
    chain = graph.linear(2)
    _, client = _serve(graph)

    with pytest.raises(ConfigError):
        _plan(graph, client, "nope", chain[-1])
    with pytest.raises(ConfigError):
        _plan(graph, client, chain[0], chain[-1].upper() + "0")


# --------------------------------------------------------------------------
# is_ancestor
# --------------------------------------------------------------------------
def test_u03_is_ancestor_same_commit():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[1], descendant_sha=chain[1])


def test_u03_is_ancestor_linear_ancestor():
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)

    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[0], descendant_sha=chain[-1])
    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[2], descendant_sha=chain[3])


def test_u03_is_ancestor_linear_non_ancestor():
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)

    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[-1], descendant_sha=chain[0])
    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[3], descendant_sha=chain[2])


def test_u03_is_ancestor_merge_parents():
    graph = SyntheticGraph()
    trunk = graph.linear(3, prefix="trunk")
    graph.fork("feature", from_ref=trunk[1])
    feature = graph.linear(2, branch="feature", prefix="feature")
    merge = graph.merge("main", "feature")
    _, client = _serve(graph)

    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=feature[-1], descendant_sha=merge)
    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=trunk[-1], descendant_sha=merge)
    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=trunk[1], descendant_sha=feature[-1])
    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=merge, descendant_sha=feature[-1])


def test_u03_is_ancestor_root_commit():
    graph = SyntheticGraph()
    root = graph.add(message="root")
    graph.branches["main"] = root
    chain = graph.linear(4)
    _, client = _serve(graph)

    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=root, descendant_sha=chain[-1])
    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[-1], descendant_sha=root)


def test_u03_is_ancestor_unreachable_pair_is_false():
    """Two disconnected root commits: neither is an ancestor of the other."""
    graph = SyntheticGraph()
    graph.linear(3)
    orphan = graph.orphan()
    _, client = _serve(graph)
    head = graph.require_head()

    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=orphan, descendant_sha=head)
    assert not is_ancestor(client, repo=graph.full_name, ancestor_sha=head, descendant_sha=orphan)


def test_u03_is_ancestor_unknown_sha_is_an_error_not_false():
    """A 404 can mean "not visible to this token"; that is unknown, not non-ancestry."""
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    with pytest.raises(HistoryIncompleteError):
        is_ancestor(client, repo=graph.full_name, ancestor_sha=GIT_SHA, descendant_sha=chain[-1])
    with pytest.raises(HistoryIncompleteError):
        is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[0], descendant_sha=GIT_SHA)


def test_u03_is_ancestor_incomplete_history_is_an_error():
    graph = SyntheticGraph()
    chain = graph.linear(5)
    fake, client = _serve(graph)
    del fake.repo(graph.full_name).commits[chain[2]]

    with pytest.raises(HistoryIncompleteError):
        is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[0], descendant_sha=chain[-1])


def test_u03_is_ancestor_walk_bound_is_an_error(monkeypatch):
    graph = SyntheticGraph()
    chain = graph.linear(30)
    _, client = _serve(graph)
    monkeypatch.setattr("upstream_sync.history.MAX_WALK_COMMITS", 5)

    with pytest.raises(HistoryIncompleteError):
        is_ancestor(client, repo=graph.full_name, ancestor_sha=chain[0], descendant_sha=chain[-1])


def test_u03_walk_bound_default_is_documented():
    assert MAX_WALK_COMMITS >= MAX_FRAGMENT


@pytest.mark.skipif(not git_available(), reason="git is not installed")
def test_u03_is_ancestor_matches_real_git(tmp_path):
    """Materialise the graph into a real repository and agree with git.

    Two independent checks: the real repository must contain *exactly* the
    synthetic parent links (proving the in-memory model is faithful), and
    :func:`is_ancestor` must agree with ``git merge-base --is-ancestor`` on every
    shape that matters.  One ``git`` process is spawned per checked pair, so the
    pair list is curated rather than quadratic.
    """
    graph = SyntheticGraph()
    root = graph.add(message="root")
    graph.branches["main"] = root
    main = graph.linear(4)
    graph.fork("feature", from_ref=root)
    feature = graph.linear(2, branch="feature", prefix="feature")
    merge = graph.merge("main", "feature")
    graph.linear(2, prefix="tail")
    orphan = graph.orphan(message="detached root")
    head = graph.require_head()
    _, client = _serve(graph)

    repo_dir = tmp_path / "real-repo"
    mapping = materialise_with_git(graph, repo_dir)
    assert len(set(mapping.values())) == len(mapping), "real object ids must be distinct"

    # 1. The materialised repository is the synthetic graph, edge for edge.
    real_parents = read_git_parents(repo_dir, list(mapping.values()))
    assert set(real_parents) == set(mapping.values())
    for synthetic_sha, commit in graph.commits.items():
        expected = tuple(mapping[parent] for parent in commit.parents)
        assert real_parents[mapping[synthetic_sha]] == expected

    # 2. merge-base agrees with is_ancestor on every interesting pair.
    pairs = [
        (root, root),  # same commit
        (root, head),  # linear ancestor
        (head, root),  # linear non-ancestor
        (main[1], main[-1]),  # chain interior
        (main[-1], main[1]),  # reversed
        (feature[-1], merge),  # second parent of a merge
        (main[-1], merge),  # first parent of a merge
        (merge, feature[-1]),  # merge is nobody's ancestor
        (root, feature[-1]),  # ancestor through a side branch
        (orphan, head),  # disconnected: not an ancestor
        (head, orphan),  # disconnected: the other way
        (orphan, orphan),  # a commit is its own ancestor
        (feature[-1], feature[0]),  # side-branch non-ancestor
    ]
    for ancestor, descendant in pairs:
        expected = git_is_ancestor(repo_dir, mapping[ancestor], mapping[descendant])
        actual = is_ancestor(
            client,
            repo=graph.full_name,
            ancestor_sha=ancestor,
            descendant_sha=descendant,
        )
        assert actual is expected, f"is_ancestor({ancestor}, {descendant}) = {actual} but git says {expected}"
    assert len({pair for pair in pairs}) == len(pairs), "the pair list must not repeat"
    assert is_ancestor(client, repo=graph.full_name, ancestor_sha=root, descendant_sha=merge)


# --------------------------------------------------------------------------
# detect_anomaly
# --------------------------------------------------------------------------
def test_u03_first_scan_is_first_baseline():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)
    head = chain[-1]

    anomaly = _anomaly(graph, client, None, _snapshot(head))

    assert anomaly.kind == "first-baseline"
    assert anomaly.current_sha == head
    assert anomaly.previous_sha is None
    assert anomaly.is_anomaly is False
    assert anomaly.needs_history_reset is False
    assert head in anomaly.detail


def test_u03_first_baseline_is_not_fast_forward():
    """A first observation must never be reported as "nothing to do" in a way that skips it."""
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, None, _snapshot(chain[0]))

    assert anomaly.kind not in {"fast-forward", "none"}


def test_u03_ref_missing_when_never_seen():
    graph = SyntheticGraph()
    graph.linear(2)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, None, _snapshot(None))

    assert anomaly.kind == "ref-missing"
    assert anomaly.is_blocking is True


def test_u03_fast_forward_detected():
    graph = SyntheticGraph()
    chain = graph.linear(6)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(chain[1]), _snapshot(chain[5]))

    assert anomaly.kind == "fast-forward"
    assert anomaly.previous_sha == chain[1]
    assert anomaly.current_sha == chain[5]
    assert anomaly.is_anomaly is False
    assert anomaly.needs_history_reset is False
    assert anomaly.history_reset_key is None


def test_u03_unchanged_ref_is_none():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(chain[-1]), _snapshot(chain[-1]))

    assert anomaly.kind == "none"
    assert anomaly.is_anomaly is False


def test_u03_force_push_detected():
    """Diverged refs are a force push — never a fast-forward."""
    graph = SyntheticGraph()
    trunk = graph.linear(3, prefix="trunk")
    graph.fork("rewritten", from_ref=trunk[0])
    rewritten = graph.linear(3, branch="rewritten", prefix="rewritten")
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(trunk[-1]), _snapshot(rewritten[-1]))

    assert anomaly.kind == "force-push"
    assert anomaly.is_anomaly is True
    assert anomaly.needs_history_reset is True
    assert anomaly.is_blocking is True
    assert anomaly.previous_sha == trunk[-1]
    assert anomaly.current_sha == rewritten[-1]
    assert anomaly.history_reset_key == f"history-reset:{rewritten[-1]}"
    assert trunk[-1] in anomaly.detail and rewritten[-1] in anomaly.detail


def test_u03_force_push_plan_fragments_refuses_to_invent_a_range():
    """The two functions agree: a force push yields an anomaly *and* no range."""
    graph = SyntheticGraph()
    trunk = graph.linear(3, prefix="trunk")
    graph.fork("rewritten", from_ref=trunk[0])
    rewritten = graph.linear(3, branch="rewritten", prefix="rewritten")
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(trunk[-1]), _snapshot(rewritten[-1]))
    assert anomaly.kind == "force-push"
    with pytest.raises(HistoryResetRequiredError):
        _plan(graph, client, trunk[-1], rewritten[-1])


def test_u03_history_reset_detected_with_old_and_new_shas():
    """A rewound head is a history reset carrying both SHAs for the event body."""
    graph = SyntheticGraph()
    chain = graph.linear(8)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(chain[-1]), _snapshot(chain[3]))

    assert anomaly.kind == "history-reset"
    assert anomaly.needs_history_reset is True
    assert anomaly.previous_sha == chain[-1]
    assert anomaly.current_sha == chain[3]
    assert anomaly.history_reset_key == f"history-reset:{chain[3]}"
    assert f"from {chain[-1]} to {chain[3]}" in anomaly.detail
    assert "rewound" in anomaly.detail


def test_u03_ref_identity_change_is_a_history_reset():
    """A renamed or re-kinded ref invalidates the recorded cursor."""
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    renamed = _anomaly(
        graph,
        client,
        _snapshot(chain[0], name="refs/heads/main"),
        _snapshot(chain[-1], name="refs/heads/trunk"),
    )
    rekinded = _anomaly(
        graph,
        client,
        _snapshot(chain[0], name="refs/heads/main"),
        _snapshot(chain[-1], name="refs/tags/main", kind="tag"),
    )

    assert renamed.kind == "history-reset"
    assert rekinded.kind == "history-reset"
    assert renamed.previous_sha == chain[0]
    assert renamed.current_sha == chain[-1]


def test_u03_tag_fast_forward_detected():
    """A tag moved forward along history is still reported as a (tag) fast-forward."""
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)
    graph.tag("v1", at=chain[2])

    anomaly = _anomaly(
        graph,
        client,
        _snapshot(chain[2], kind="tag", name="refs/tags/v1"),
        _snapshot(chain[4], kind="tag", name="refs/tags/v1"),
    )

    assert anomaly.kind == "fast-forward"
    assert anomaly.needs_history_reset is False


def test_u03_tag_move_detected():
    """A tag retargeted sideways (or backwards) is an anomaly, not a fast-forward."""
    graph = SyntheticGraph()
    trunk = graph.linear(3, prefix="trunk")
    graph.fork("side", from_ref=trunk[0])
    side = graph.linear(2, branch="side", prefix="side")
    _, client = _serve(graph)

    sideways = _anomaly(
        graph,
        client,
        _snapshot(trunk[-1], kind="tag", name="refs/tags/v1"),
        _snapshot(side[-1], kind="tag", name="refs/tags/v1"),
    )
    backwards = _anomaly(
        graph,
        client,
        _snapshot(trunk[-1], kind="tag", name="refs/tags/v1"),
        _snapshot(trunk[0], kind="tag", name="refs/tags/v1"),
    )

    assert sideways.kind == "tag-move"
    assert sideways.needs_history_reset is True
    assert sideways.history_reset_key == f"history-reset:{side[-1]}"
    assert backwards.kind == "tag-move"
    assert backwards.needs_history_reset is True


def test_u03_new_tag_is_first_baseline_not_fast_forward():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, None, _snapshot(chain[-1], kind="tag", name="refs/tags/v1"))

    assert anomaly.kind == "first-baseline"


def test_u03_ref_deleted_detected():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(chain[-1]), _snapshot(None))

    assert anomaly.kind == "ref-deleted"
    assert anomaly.previous_sha == chain[-1]
    assert anomaly.current_sha is None
    assert anomaly.needs_history_reset is True
    assert anomaly.is_blocking is True
    # The old SHA is the only anchor left for the history-reset event.
    assert anomaly.history_reset_key == f"history-reset:{chain[-1]}"


def test_u03_unreachable_anomaly_when_ancestry_cannot_be_decided():
    """Incomplete history blocks the scan instead of producing a fast-forward."""
    graph = SyntheticGraph()
    chain = graph.linear(6)
    fake, client = _serve(graph)
    del fake.repo(graph.full_name).commits[chain[3]]

    anomaly = _anomaly(graph, client, _snapshot(chain[0]), _snapshot(chain[-1]))

    assert anomaly.kind == "unreachable"
    assert anomaly.is_blocking is True
    assert anomaly.needs_history_reset is False
    assert anomaly.previous_sha == chain[0]
    assert anomaly.current_sha == chain[-1]


def test_u03_first_baseline_on_an_unreadable_commit_is_unreachable():
    graph = SyntheticGraph()
    graph.linear(2)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, None, _snapshot(GIT_SHA))

    assert anomaly.kind == "unreachable"
    assert anomaly.is_blocking is True


def test_u03_anomaly_kinds_are_the_documented_set():
    assert {
        "none",
        "first-baseline",
        "fast-forward",
        "force-push",
        "history-reset",
        "tag-move",
        "ref-deleted",
        "ref-missing",
        "unreachable",
    } == set(ANOMALY_KINDS)


def test_u03_anomaly_to_dict_is_serialisable():
    anomaly = Anomaly(kind="force-push", detail="why", previous_sha="a" * 40, current_sha="b" * 40)
    payload = anomaly.to_dict()
    assert payload["kind"] == "force-push"
    assert payload["previous_sha"] == "a" * 40
    assert payload["current_sha"] == "b" * 40
    assert payload["detail"] == "why"


def test_u03_snapshot_rejects_a_non_full_sha():
    with pytest.raises(ConfigError):
        RefSnapshot(sha="abc", ref_name="refs/heads/main", kind="branch")
    with pytest.raises(ConfigError):
        RefSnapshot(sha=None, ref_name="", kind="branch")
    with pytest.raises(ConfigError):
        RefSnapshot(sha=None, ref_name="refs/heads/main", kind="unknown")  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# classify_paths
# --------------------------------------------------------------------------
def test_u03_classify_paths_groups_and_reports_unknown():
    paths = [
        "src/upstream_sync/history.py",
        "tests/test_history.py",
        "docs/architecture.md",
        "README.md",
        ".github/workflows/ci.yml",
        "pyproject.toml",
        "assets/logo.bin",
    ]

    result = classify_paths(paths)

    assert isinstance(result, Classification)
    assert result.group("source") == ("src/upstream_sync/history.py",)
    assert result.group("tests") == ("tests/test_history.py",)
    assert result.group("docs") == ("docs/architecture.md", "README.md")
    assert result.group("ci") == (".github/workflows/ci.yml",)
    assert result.group("deps") == ("pyproject.toml",)
    assert result.unknown == ("assets/logo.bin",)
    assert result.total == len(paths)


def test_u03_classify_paths_never_drops_a_path():
    """Union of the groups must be exactly the input: nothing is silently ignored."""
    paths = [
        "docs/a.md",
        "docs/a.md",  # a duplicate is still reported twice
        "unknown/thing.zzz",
        "./src/x.py",
        "/absolute/path.py",
        "CI/Jenkinsfile",
    ]

    result = classify_paths(iter(paths))

    grouped = [path for _, members in result.groups for path in members]
    expected = [
        "docs/a.md",
        "docs/a.md",
        "unknown/thing.zzz",
        "src/x.py",
        "absolute/path.py",
        "CI/Jenkinsfile",
    ]
    assert sorted(grouped) == sorted(expected)
    assert result.categories == PATH_CATEGORIES
    assert "unknown" in result.categories, "unknown must be explicit even when empty"
    assert classify_paths([]).unknown == ()
    assert classify_paths([]).is_empty is True


def test_u03_classify_paths_is_explicitly_a_hint():
    """The categories are only a hint; the module documents that they never authorize."""
    assert "hint" in classify_paths.__doc__.lower()
    result = classify_paths(["src/app.py", ".github/workflows/publish.yml"])
    payload = result.as_dict()
    assert set(payload) == set(PATH_CATEGORIES)
    assert payload["ci"] == [".github/workflows/publish.yml"]
    # Nothing records an "allowed"/"permitted" verdict.
    assert not any("allow" in key or "permit" in key for key in payload)


def test_u03_classify_paths_rejects_unusable_input():
    with pytest.raises(ConfigError):
        classify_paths("src/app.py")  # a bare string is a bug, not a path list
    with pytest.raises(ConfigError):
        classify_paths(["ok.py", ""])
    with pytest.raises(ConfigError):
        classify_paths(["ok.py", None])  # type: ignore[list-item]


def test_u03_classify_paths_categorises_common_shapes():
    cases = {
        "packages/ui/Button.test.tsx": "tests",
        "internal/foo/foo_test.go": "tests",
        ".circleci/config.yml": "ci",
        "Jenkinsfile": "ci",
        "requirements-dev.txt": "deps",
        "Pipfile": "deps",
        "Pipfile.lock": "deps",
        "yarn.lock": "deps",
        "CHANGELOG.md": "docs",
        "docs/guide/intro.rst": "docs",
        "lib/core.c": "source",
        "cmd/server/main.go": "source",
        "LICENSE": "unknown",
    }
    for path, expected in cases.items():
        assert classify_paths([path]).group(expected) == (path,), path


# --------------------------------------------------------------------------
# plan_events
# --------------------------------------------------------------------------
def test_u03_release_overlap_is_reported_on_both_sides():
    """A release inside the range is its own event *and* records the overlap."""
    graph = SyntheticGraph()
    chain = graph.linear(601)
    graph.tag("v2.0.0", at=chain[300])
    base, head = chain[0], chain[-1]
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=base,
        head_sha=head,
        releases=[_release(7, "v2.0.0")],
    )

    ranges = [fragment for fragment in fragments if fragment.is_commit_range]
    releases = [fragment for fragment in fragments if fragment.event_kind == "release"]
    assert [fragment.size for fragment in ranges] == [250, 250, 100]
    assert len(releases) == 1, "the release must not be deduplicated away"
    release = releases[0]
    assert release.event_key == "7"
    assert release.event_id == "release:7"
    assert release.head_sha == chain[300]
    assert release.commits == ()
    assert release.related_event_keys == (ranges[1].event_id,)

    # The overlap is recorded on the commit-range side too.
    assert ranges[1].related_event_keys == ("release:7",)
    assert ranges[0].related_event_keys == ()
    assert "inside" in (release.detail or "")
    _assert_fragments_cover(graph, ranges, base, head)


def test_u03_release_outside_the_range_is_still_its_own_event():
    graph = SyntheticGraph()
    chain = graph.linear(10)
    graph.tag("v1.0.0", at=chain[0])
    base, head = chain[5], chain[-1]
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=base,
        head_sha=head,
        releases=[_release(2, "v1.0.0")],
    )

    release = [fragment for fragment in fragments if fragment.event_kind == "release"][0]
    assert release.event_id == "release:2"
    assert release.related_event_keys == ()
    assert "not part of the scanned range" in (release.detail or "")


def test_u03_release_with_a_missing_tag_is_reported_not_raised():
    graph = SyntheticGraph()
    chain = graph.linear(5)
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=chain[0],
        head_sha=chain[-1],
        releases=[_release(3, "v9.9.9")],
    )

    release = [fragment for fragment in fragments if fragment.event_kind == "release"][0]
    assert release.event_id == "release:3"
    assert release.head_sha == ""
    assert "no longer exists" in (release.detail or "")


def test_u03_security_event_overlaps_by_publication_time():
    graph = SyntheticGraph()
    chain = graph.linear(601, at="2024-01-01T00:00:00Z", step_seconds=86_400)
    base, head = chain[0], chain[-1]
    _, client = _serve(graph)

    # The range spans 600 days: fragment 1 ends in 2024-09, so a 2025 advisory
    # overlaps only the two newer fragments.
    advisory = _advisory(published_at="2025-01-01T00:00:00Z", updated_at="2025-01-02T00:00:00Z")
    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=base,
        head_sha=head,
        advisories=[advisory],
    )

    ranges = [fragment for fragment in fragments if fragment.is_commit_range]
    security = [fragment for fragment in fragments if fragment.event_kind == "security"]
    assert len(security) == 1
    event = security[0]
    assert event.event_key == "GHSA-aaaa-bbbb-cccc@2025-01-02T00:00:00Z"
    assert event.event_id == "security:GHSA-aaaa-bbbb-cccc@2025-01-02T00:00:00Z"
    assert event.related_event_keys == (ranges[1].event_id, ranges[2].event_id)
    # Both sides of the relation are recorded; the event is not deduplicated away.
    assert event.event_id in ranges[1].related_event_keys
    assert event.event_id in ranges[2].related_event_keys
    assert len(ranges) == 3


def test_u03_security_event_without_overlap_records_no_relation():
    graph = SyntheticGraph()
    chain = graph.linear(6, at="2024-01-01T00:00:00Z", step_seconds=60)
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=chain[0],
        head_sha=chain[-1],
        advisories=[_advisory(published_at="2030-01-01T00:00:00Z")],
    )

    security = [fragment for fragment in fragments if fragment.event_kind == "security"][0]
    assert security.related_event_keys == ()
    assert "no fragment overlap was recorded" in (security.detail or "")
    assert all(fragment.related_event_keys == () for fragment in fragments if fragment.is_commit_range)


def test_u03_security_event_with_an_odd_timestamp_records_no_relation():
    """An unparseable publication time must not invent an overlap."""
    graph = SyntheticGraph()
    chain = graph.linear(6, at="2024-01-01T00:00:00Z", step_seconds=60)
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=chain[0],
        head_sha=chain[-1],
        advisories=[_advisory(published_at="last tuesday", updated_at="sometime")],
    )

    security = [fragment for fragment in fragments if fragment.event_kind == "security"][0]
    assert security.related_event_keys == ()
    assert "not a canonical ISO-8601 UTC instant" in (security.detail or "")


def test_u03_plan_events_without_a_range_still_reports_releases():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    graph.tag("v0.1.0", at=chain[-1])
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=None,
        head_sha=chain[-1],
        releases=[_release(5, "v0.1.0")],
    )

    assert [fragment.event_kind for fragment in fragments] == ["release"]
    assert fragments[0].event_id == "release:5"
    assert fragments[0].related_event_keys == ()


def test_u03_plan_events_is_deterministic():
    graph = SyntheticGraph()
    chain = graph.linear(40)
    graph.tag("v1.0.0", at=chain[10])
    graph.tag("v1.1.0", at=chain[30])
    _, client = _serve(graph)
    options = dict(
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=chain[0],
        head_sha=chain[-1],
        releases=[_release(2, "v1.1.0"), _release(1, "v1.0.0")],
        advisories=[_advisory("GHSA-zzzz"), _advisory("GHSA-aaaa")],
    )

    first = plan_events(client, **options)
    second = plan_events(client, **options)

    assert first == second
    kinds = [fragment.event_kind for fragment in first]
    assert kinds == ["commit-range", "release", "release", "security", "security"]
    releases = [fragment.event_id for fragment in first if fragment.event_kind == "release"]
    assert releases == ["release:1", "release:2"], "releases are ordered by anchor position"
    advisories = [fragment.event_id for fragment in first if fragment.event_kind == "security"]
    assert advisories == sorted(advisories)


def _override_compare(fake, *, status="ahead", ahead_by=0, behind_by=0, total=0, commits=()):
    """Serve a hand-written compare payload (for hostile or buggy upstream responses)."""

    def handler(request, spec):  # noqa: ARG001 - the route supplies the path parameters
        payload = {
            "status": status,
            "ahead_by": ahead_by,
            "behind_by": behind_by,
            "total_commits": total,
            "commits": list(commits),
            "files": [],
        }
        return Response(status=200, headers=Headers({}), payload=payload)

    fake.route("GET", "/repos/{owner}/{repo}/compare/{spec:path}", handler)


# --------------------------------------------------------------------------
# fail-closed behaviour against inconsistent responses
# --------------------------------------------------------------------------
def test_u03_compare_reporting_more_commits_than_its_total_fails_closed():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)

    _override_compare(
        fake,
        total=1,
        ahead_by=1,
        commits=[repo.commits[chain[1]].api_payload(), repo.commits[chain[2]].api_payload()],
    )

    with pytest.raises(HistoryIncompleteError):
        _plan(graph, client, chain[0], chain[-1])


def test_u03_compare_returning_a_duplicate_commit_fails_closed():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)
    payload = repo.commits[chain[1]].api_payload()

    _override_compare(fake, total=2, ahead_by=2, commits=[payload, payload])

    with pytest.raises(HistoryIncompleteError) as caught:
        _plan(graph, client, chain[0], chain[-1])
    assert "twice" in caught.value.message


def test_u03_compare_returning_no_commits_fails_closed():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    fake, client = _serve(graph)

    _override_compare(fake, total=0, ahead_by=0, commits=[])

    with pytest.raises(HistoryIncompleteError):
        _plan(graph, client, chain[0], chain[-1])


def test_u03_compare_without_the_head_commit_fails_closed():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)

    _override_compare(
        fake,
        total=2,
        ahead_by=2,
        commits=[repo.commits[chain[1]].api_payload(), repo.commits[chain[2]].api_payload()],
    )

    with pytest.raises(HistoryIncompleteError) as caught:
        _plan(graph, client, chain[0], chain[-1])
    assert chain[-1] in caught.value.message


def test_u03_truncated_claim_over_diverged_history_requires_a_reset():
    """A lying "ahead + truncated" compare cannot talk the walk out of a rewrite."""
    graph = SyntheticGraph()
    root = graph.add(message="root", branch="main")
    left = graph.linear(400, branch="main", prefix="left")
    graph.fork("orphan-history", from_ref=root)
    right = graph.linear(400, branch="orphan-history", prefix="right")
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)

    _override_compare(
        fake,
        status="ahead",
        ahead_by=600,
        total=600,
        commits=[repo.commits[right[-1]].api_payload()],
    )

    with pytest.raises(HistoryResetRequiredError) as caught:
        _plan(graph, client, left[-1], right[-1])
    assert "not reachable from" in caught.value.message


def test_u03_truncated_rebuild_handles_merge_paths_and_duplicate_visits():
    """An octopus merge makes the walk reach the same commit twice; it is added once."""
    graph = SyntheticGraph()
    root = graph.add(message="root", branch="main")
    main = graph.linear(2, branch="main", prefix="main")
    base = main[-1]
    side = graph.add(parents=(root,), message="branch point")
    first = graph.add(parents=(side,), message="first")
    second = graph.add(parents=(side,), message="second")
    head = graph.add(parents=(base, first, second), message="three-parent merge")
    graph.branches["main"] = head
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)

    assert graph.range_set(base, head) == {head, first, second, side}
    _override_compare(
        fake,
        status="ahead",
        ahead_by=4,
        total=4,
        commits=[repo.commits[side].api_payload()],
    )

    fragments = _plan(graph, client, base, head)

    assert [sha for fragment in fragments for sha in fragment.commits] == [side, first, second, head]
    _assert_fragments_cover(graph, fragments, base, head)


def test_u03_compare_with_a_disconnected_commit_fails_closed():
    """A response listing a commit that is not reachable from the head is not a range."""
    graph = SyntheticGraph()
    chain = graph.linear(4)
    graph.fork("other", from_ref=chain[0])
    other = graph.linear(2, branch="other", prefix="other")
    fake, client = _serve(graph)
    repo = fake.repo(graph.full_name)

    _override_compare(
        fake,
        total=3,
        ahead_by=3,
        commits=[
            repo.commits[chain[-1]].api_payload(),
            repo.commits[other[-1]].api_payload(),
            repo.commits[other[-2]].api_payload(),
        ],
    )

    with pytest.raises(HistoryIncompleteError):
        _plan(graph, client, chain[0], chain[-1])


# --------------------------------------------------------------------------
# input validation on the value objects
# --------------------------------------------------------------------------
def test_u03_anomaly_rejects_an_unknown_kind():
    with pytest.raises(ConfigError):
        Anomaly(kind="bad-kind", detail="x")  # type: ignore[arg-type]


def test_u03_classification_rejects_an_unknown_category():
    with pytest.raises(ConfigError):
        classify_paths(["src/a.py"]).group("bogus")


def test_u03_snapshot_rejects_a_non_string_sha():
    with pytest.raises(ConfigError):
        RefSnapshot(sha=1234, ref_name="refs/heads/main", kind="branch")  # type: ignore[arg-type]


def test_u03_max_fragment_rejects_a_bool():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    with pytest.raises(ConfigError):
        _plan(graph, client, chain[0], chain[-1], max_fragment=True)  # type: ignore[arg-type]


def test_u03_recorded_baseline_without_a_sha_is_first_baseline():
    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)

    anomaly = _anomaly(graph, client, _snapshot(None), _snapshot(chain[-1]))

    assert anomaly.kind == "first-baseline"
    assert anomaly.current_sha == chain[-1]
    assert anomaly.previous_sha is None


def test_u03_release_without_a_tag_name_has_no_anchor():
    graph = SyntheticGraph()
    chain = graph.linear(4)
    _, client = _serve(graph)

    fragments = plan_events(
        client,
        repo=graph.full_name,
        ref="refs/heads/main",
        baseline_sha=chain[0],
        head_sha=chain[-1],
        releases=[_release(11, "")],
    )

    release = [fragment for fragment in fragments if fragment.event_kind == "release"][0]
    assert release.event_id == "release:11"
    assert release.head_sha == ""
    assert "no usable tag name" in (release.detail or "")


# --------------------------------------------------------------------------
# structural invariants
# --------------------------------------------------------------------------
def test_u03_fragments_are_frozen_value_objects():
    import dataclasses

    graph = SyntheticGraph()
    chain = graph.linear(3)
    _, client = _serve(graph)
    fragment = _plan(graph, client, chain[0], chain[-1])[0]

    with pytest.raises(dataclasses.FrozenInstanceError):
        fragment.head_sha = chain[0]  # type: ignore[misc]
    assert dataclasses.fields(RangeFragment)[0].name == "base_sha"
    assert {field.name for field in dataclasses.fields(RangeFragment)} >= {
        "base_sha",
        "head_sha",
        "commits",
        "event_kind",
        "total_commits",
        "truncated_source",
    }
    assert repr(fragment).startswith("RangeFragment(")


def test_u03_commit_range_event_id_handles_a_missing_baseline():
    graph = SyntheticGraph()
    chain = graph.linear(2)
    _, client = _serve(graph)
    fragment = _plan(graph, client, chain[0], chain[-1])[0]

    first_baseline = RangeFragment(
        base_sha=None,
        head_sha=fragment.head_sha,
        commits=fragment.commits,
        total_commits=fragment.total_commits,
        truncated_source=False,
    )

    assert first_baseline.event_id == f"commit-range:null..{fragment.head_sha}"

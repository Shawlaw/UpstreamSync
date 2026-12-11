"""Tests for the scan pipeline (the integration of history/ledger/issue-writer).

Every test runs on :class:`~support.fake_github.FakeGitHub`; nothing opens a socket,
no real token exists anywhere, and the durable state is the real
``LocalLedger``/``RemoteLedger`` so the ordered scan protocol is exercised end to end.

The acceptance list of the brief maps onto ``test_scan_*`` names:

* first dry run (reads only, writes nothing) and the report shape;
* first apply with ``baseline = "head"``, with ``--baseline id=sha`` and with
  ``baseline = "explicit"`` and no flag (refused, exit 7, nothing written);
* the second scan after two commits (exactly one range issue, envelope parses,
  identity verifies) and the identical third scan (nothing created, zero PUTs on the
  remote ledger, byte-identical state document);
* a >250-commit catch-up (contiguous fragments, one issue each);
* a force push (one ``history-reset`` issue, cursor sha unchanged, exit 6, not
  duplicated), the explicit re-baseline and the fast-forward that follows it;
* a tag move and a deleted ref;
* releases (floor pinned at the newest, one ``release:<id>`` issue per new release,
  drafts skipped, pre-releases included) and advisories (one
  ``security:<GHSA>@<instant>`` issue, an edited advisory becomes a new task, a 404
  is BLOCKED and never "no advisories");
* private upstream -> public target refused before any write;
* the ``scan_owner`` policy gate;
* a BLOCKED ledger stream reported while the other streams continue;
* the token never appearing in the report or in an exception;
* malformed ``--baseline`` usage;
* the lease owner being legal for the ledger's ``validate_owner`` shape.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeRepo, FakeTransport
from support.gitgraph import FAKE_TOKEN, SyntheticGraph, make_client

from upstream_sync import runtime
from upstream_sync.config import Config, UpstreamConfig, WatchConfig
from upstream_sync.contracts import verify_task_identity
from upstream_sync.errors import (
    EXIT_POLICY,
    EXIT_STATE,
    ConfigError,
    PolicyError,
    StateError,
    UsageError,
)
from upstream_sync.github.api import (
    STATE_LEDGER_PATH,
    STATE_REF,
    GitHubClient,
)
from upstream_sync.github.transport import NotFoundError
from upstream_sync.ledger import LocalLedger, PlannedEvent, RemoteLedger, ScanDriver
from upstream_sync.ledger.records import validate_owner
from upstream_sync.scan import _default_owner, run_scan
from upstream_sync.taskgen import parse_issue_body, point_event_anchor

TARGET = "Example/Consumer"
UPSTREAM = "Example/Upstream"
BRANCH_REF = "refs/heads/main"
TAG_REF = "refs/tags/v1"
UPSTREAM_ID = "up"


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
def _config(
    *,
    track: tuple[str, ...] = ("commits",),
    baseline: str = "explicit",
    state_mode: str = "local",
    scan_owner: str = "local",
    execution_owner: str = "disabled",
    upstream_ref: str = "default",
    upstream_repository: str = UPSTREAM,
) -> Config:
    return Config(
        schema_version="1.0.0",
        repository=TARGET,
        scan_owner=scan_owner,
        execution_owner=execution_owner,
        priority="P2",
        state_mode=state_mode,
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id=UPSTREAM_ID,
                repository=upstream_repository,
                ref=upstream_ref,
                track=track,
                baseline=baseline,
            ),
        ),
    )


@dataclass
class Harness:
    """One fake GitHub plus the configuration and local state path under test."""

    fake: FakeGitHub
    upstream: FakeRepo
    target: FakeRepo
    client: GitHubClient
    config: Config
    state_path: Path
    extra: dict[str, Any] = field(default_factory=dict)

    def run(self, *, apply: bool, **options: Any) -> Any:
        options.setdefault("in_actions", False)
        if self.config.state_mode == "local":
            options.setdefault("state_path", self.state_path)
        elif options.get("state_path") is None:
            options.pop("state_path", None)
        options.setdefault(
            "driver_options",
            {
                "retry_delay": 0.0,
                "retry_jitter": 0.0,
                "lookup_attempts": 1,
                "verify_attempts": 1,
            },
        )
        return run_scan(self.config, apply=apply, client=self.client, **options)

    def issues(self) -> list[dict[str, Any]]:
        return list(self.target.issues)

    def tasks(self) -> list[dict[str, Any]]:
        return [parse_issue_body(issue["body"], expected_repository=TARGET) for issue in self.issues()]

    def open_ledger(self) -> LocalLedger:
        return LocalLedger(self.state_path)

    def cursor(self, stream: str, ref: str | None = None) -> Any:
        with self.open_ledger() as ledger:
            return ledger.get_cursor(UPSTREAM, ref or BRANCH_REF, stream)

    def requests_of(self, method: str) -> list[Any]:
        return [request for request in self.fake.requests if request.method == method.upper()]


def _harness(tmp_path: Path, *, upstream_repository: str = UPSTREAM, **config_options: Any) -> Harness:
    fake = FakeGitHub()
    upstream = fake.add_repo(upstream_repository)
    target = fake.add_repo(TARGET)
    return Harness(
        fake=fake,
        upstream=upstream,
        target=target,
        client=make_client(FakeTransport(fake)),
        config=_config(upstream_repository=upstream_repository, **config_options),
        state_path=tmp_path / "state" / "ledger.sqlite",
    )


def _snapshot(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))


def _file_fingerprint(root: Path) -> dict[str, tuple[int, int]]:
    """Byte-identity proxy for every file under ``root`` (size + mtime)."""
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _post_issue_calls(fake: FakeGitHub) -> list[Any]:
    return [
        request for request in fake.requests if request.method == "POST" and request.path.endswith("/issues")
    ]


def _state_document(fake: FakeGitHub) -> bytes:
    return fake.repo(TARGET).files[STATE_REF][STATE_LEDGER_PATH].content


def _linear_range(repo: FakeRepo, base: str, head: str) -> list[str]:
    """The ordered ``base..head`` commit list, computed independently of the module."""
    commits: list[str] = []
    current = head
    while current != base:
        commits.append(current)
        parents = repo.commits[current].parents
        assert len(parents) == 1, "the fixture is a linear chain"
        current = parents[0]
    commits.reverse()
    return commits


# --------------------------------------------------------------------------
# first scan: dry run
# --------------------------------------------------------------------------
def test_scan_first_dry_run_reads_only_and_writes_nothing(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits", "releases", "security"))
    harness.upstream.add_release("v1", release_id=1)
    before = _snapshot(tmp_path)
    report = harness.run(apply=False)

    assert report.exit_code == 0
    assert report.ok is True
    payload = report.as_dict()
    assert payload["command"] == "scan"
    assert payload["mode"] == "dry-run"
    assert payload["report_version"] == "1.0.0"
    assert payload["state_source"] == "not-opened"
    # Real read-only API calls happened, and not a single write call.
    assert harness.fake.requests
    assert {request.method for request in harness.fake.requests} == {"GET"}
    # Nothing durable was created (not even the local ledger file).
    assert _snapshot(tmp_path) == before
    assert harness.issues() == []
    streams = {stream["stream"]: stream for stream in payload["upstreams"][0]["streams"]}
    assert streams["commits"]["status"] == "first-baseline"
    assert streams["releases"]["status"] == "first-baseline"
    assert streams["security"]["status"] == "up-to-date"
    assert "--apply" in (streams["commits"]["next_action"] or "") + (streams["commits"]["detail"] or "")


def test_scan_dry_run_with_explicit_baseline_reports_the_planned_fragments(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    harness.upstream.add_chain(3)
    initial = next(iter(harness.upstream.commits))
    report = harness.run(apply=False, baselines={UPSTREAM_ID: initial})
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "first-baseline"
    assert stream["planned"] == 1
    assert set(request.method for request in harness.fake.requests) == {"GET"}
    assert harness.issues() == []


def test_scan_dry_run_with_explicit_policy_without_flag_is_allowed_and_names_the_flags(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    report = harness.run(apply=False)
    assert report.exit_code == 0  # a dry run is allowed for every scan_owner
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "first-baseline"
    assert stream["next_action"] is not None
    assert "--pin-head" in stream["next_action"]


def test_scan_dry_run_with_an_injected_ledger_reads_cursors_without_writing(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    first = harness.run(apply=True)
    assert first.exit_code == 0
    pinned = harness.cursor("commits")
    assert pinned is not None and pinned.sha == harness.upstream.head

    harness.fake.reset_requests()
    with harness.open_ledger() as ledger:
        report = harness.run(apply=False, ledger=ledger)
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "up-to-date"
    assert stream["cursor_before"]["sha"] == harness.upstream.head
    assert {request.method for request in harness.fake.requests} == {"GET"}
    assert len(harness.issues()) == 0


# --------------------------------------------------------------------------
# first scan: apply
# --------------------------------------------------------------------------
def test_scan_first_apply_pin_head_pins_cursors_and_creates_no_issue(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits", "releases"), baseline="head")
    harness.upstream.add_release("v1", release_id=1)
    harness.upstream.add_release("v2", release_id=2)
    report = harness.run(apply=True)
    assert report.exit_code == 0
    assert harness.issues() == []
    commits_cursor = harness.cursor("commits")
    assert commits_cursor is not None
    assert commits_cursor.sha == harness.upstream.head
    assert commits_cursor.position == 0
    releases_cursor = harness.cursor("releases")
    assert releases_cursor is not None
    assert releases_cursor.event_id == "release:2"
    streams = {stream["stream"]: stream for stream in report.as_dict()["upstreams"][0]["streams"]}
    assert streams["commits"]["status"] == "first-baseline"
    assert streams["releases"]["status"] == "first-baseline"


def test_scan_first_apply_explicit_without_a_flag_is_refused_and_writes_nothing(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    report = harness.run(apply=True)
    assert report.exit_code == EXIT_POLICY
    assert report.ok is False
    payload = report.as_dict()
    assert payload["upstreams"][0]["status"] == "refused"
    assert payload["summary"]["refused"] == 1
    assert payload["message"] == (
        "the scan was REFUSED: 1 upstream(s) need an operator decision; read upstreams[].next_action"
    )
    assert "--baseline" in (payload["upstreams"][0]["next_action"] or "")
    assert harness.issues() == []
    assert _post_issue_calls(harness.fake) == []
    assert harness.cursor("commits") is None
    # Nothing but reads happened: the refusal precedes the write path.
    assert {request.method for request in harness.fake.requests} == {"GET"}


def test_scan_first_apply_with_baseline_sha_scans_history_since_it(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    harness.upstream.add_chain(3)
    baseline = next(iter(harness.upstream.commits))
    head = harness.upstream.head
    report = harness.run(apply=True, baselines={UPSTREAM_ID: baseline})
    assert report.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    verify_task_identity(task)
    assert task["upstream"]["from_sha"] == baseline
    assert task["upstream"]["to_sha"] == head
    assert task["upstream"]["event_id"] == "commit-range:range"
    assert task["type"] == "upstream.port"
    assert list(task["upstream"]["commits"]) == _linear_range(harness.upstream, baseline, head)
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == head


def test_scan_first_apply_with_baseline_head_matches_pin_head(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    report = harness.run(apply=True)
    assert report.exit_code == 0
    assert harness.issues() == []
    assert harness.cursor("commits").sha == harness.upstream.head


# --------------------------------------------------------------------------
# steady state: one range, then nothing
# --------------------------------------------------------------------------
def test_scan_second_scan_after_two_commits_creates_one_range_issue(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    pinned = harness.upstream.head
    added = [commit.sha for commit in harness.upstream.add_chain(2)]
    report = harness.run(apply=True)

    assert report.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    verify_task_identity(task)
    assert task["source"] == "upstream-sync"
    assert task["upstream"]["from_sha"] == pinned
    assert task["upstream"]["to_sha"] == added[-1]
    assert list(task["upstream"]["commits"]) == added
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == added[-1]
    assert cursor.repo == UPSTREAM, "the ledger keys the stream by the upstream repository"
    assert cursor.ref == BRANCH_REF
    with harness.open_ledger() as ledger:
        assert ledger.find_task(task["task_id"]) is not None
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "applied"
    assert stream["created"] == [task["task_id"]]


def test_scan_identical_third_scan_creates_nothing(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    harness.upstream.add_chain(2)
    harness.run(apply=True)
    assert len(harness.issues()) == 1

    harness.fake.reset_requests()
    report = harness.run(apply=True)
    assert report.exit_code == 0
    assert len(harness.issues()) == 1
    assert _post_issue_calls(harness.fake) == []
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "up-to-date"
    assert stream["created"] == []


def test_scan_identical_scan_on_the_remote_ledger_performs_zero_puts(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    harness.run(apply=True)
    harness.upstream.add_chain(2)
    harness.run(apply=True)
    assert len(harness.issues()) == 1
    document_before = _state_document(harness.fake)

    harness.fake.reset_requests()
    report = harness.run(apply=True)
    assert report.exit_code == 0
    assert harness.requests_of("PUT") == []
    assert _state_document(harness.fake) == document_before
    assert len(harness.issues()) == 1
    assert report.as_dict()["summary"]["created"] == 0


def test_scan_catch_up_of_more_than_250_commits_yields_contiguous_fragments(
    tmp_path: Path,
) -> None:
    graph = SyntheticGraph(full_name=UPSTREAM)
    graph.linear(300)
    fake, transport = graph.serve()
    fake.add_repo(TARGET)
    config = _config(track=("commits",), baseline="explicit")
    baseline = graph.creation_order[0]
    report = run_scan(
        config,
        apply=True,
        client=make_client(transport),
        state_path=tmp_path / "state" / "ledger.sqlite",
        baselines={UPSTREAM_ID: baseline},
        in_actions=False,
    )
    assert report.exit_code == 0
    tasks = [
        parse_issue_body(issue["body"], expected_repository=TARGET) for issue in fake.repo(TARGET).issues
    ]
    assert len(tasks) == 2
    expected = graph.rev_list(graph.head(), base=baseline)
    assert len(expected) == 299
    assert [len(task["upstream"]["commits"]) for task in tasks] == [250, 49]
    assert [commit for task in tasks for commit in task["upstream"]["commits"]] == expected
    assert tasks[0]["upstream"]["to_sha"] == tasks[1]["upstream"]["from_sha"]
    assert tasks[1]["upstream"]["to_sha"] == graph.head()


# --------------------------------------------------------------------------
# history rewrites
# --------------------------------------------------------------------------
def test_scan_force_push_creates_one_history_reset_and_keeps_the_cursor(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    old_head = harness.upstream.head
    harness.upstream.add_commit(parents=[], message="rewritten root", branch="main")
    new_head = harness.upstream.head

    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    issues = harness.issues()
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    assert task["type"] == "upstream.history-reset"
    assert task["upstream"]["event_id"] == f"history-reset:{new_head}"
    cursor = harness.cursor("commits")
    assert cursor is not None
    assert cursor.sha == old_head, "the commits cursor must not adopt the rewritten head"
    assert cursor.event_id == f"history-reset:{new_head}"
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["anomaly"] == "force-push"
    assert stream["next_action"] and "--baseline" in stream["next_action"]

    # The same rewrite re-detected must not create a second issue.
    harness.fake.reset_requests()
    again = harness.run(apply=True)
    assert again.exit_code == EXIT_STATE
    assert len(harness.issues()) == 1
    assert _post_issue_calls(harness.fake) == []


def test_scan_rebaseline_after_force_push_then_fast_forward_works(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    harness.upstream.add_commit(parents=[], message="rewritten root", branch="main")
    rewritten = harness.upstream.head
    blocked = harness.run(apply=True)
    assert blocked.exit_code == EXIT_STATE

    rebased = harness.run(apply=True, baselines={UPSTREAM_ID: rewritten})
    assert rebased.exit_code == 0
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == rewritten
    assert len(harness.issues()) == 1  # the skipped history never becomes a task
    stream = rebased.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "rebased"

    added = [commit.sha for commit in harness.upstream.add_chain(2)]
    forward = harness.run(apply=True)
    assert forward.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 2
    task = parse_issue_body(issues[1]["body"], expected_repository=TARGET)
    assert task["upstream"]["from_sha"] == rewritten
    assert task["upstream"]["to_sha"] == added[-1]


def test_scan_repeated_rewrite_heads_do_not_flood_history_reset_tasks(
    tmp_path: Path,
) -> None:
    """One history-reset task per re-baseline decision (lead ruling)."""
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    pinned = harness.upstream.head
    harness.upstream.add_commit(parents=[], message="rewritten root", branch="main")
    first = harness.run(apply=True)
    assert first.exit_code == EXIT_STATE
    assert len(harness.issues()) == 1
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.event_id.startswith("history-reset:")

    # The rewritten branch keeps moving: still exactly one history-reset task, and
    # the stream is blocked with the machine reason and the exact re-baseline flags.
    for round_number in range(2):
        harness.upstream.add_chain(2)
        harness.fake.reset_requests()
        report = harness.run(apply=True)
        assert report.exit_code == EXIT_STATE
        assert len(harness.issues()) == 1, f"round {round_number} created a duplicate reset task"
        assert _post_issue_calls(harness.fake) == []
        stream = report.as_dict()["upstreams"][0]["streams"][0]
        assert stream["status"] == "blocked"
        assert stream["anomaly"] in {"force-push", "history-reset"}
        assert stream["planned"] == 0
        assert stream["blocked"][0]["reason"] == "rebaseline-required"
        assert "--baseline" in (stream["next_action"] or "")
        assert "--pin-head" in (stream["next_action"] or "")
        assert harness.cursor("commits").sha == pinned

    # A second, different rewrite is still covered by the same single task.
    harness.upstream.add_commit(parents=[], message="second rewrite", branch="main")
    rewritten = harness.upstream.head
    again = harness.run(apply=True)
    assert again.exit_code == EXIT_STATE
    assert len(harness.issues()) == 1

    rebased = harness.run(apply=True, baselines={UPSTREAM_ID: rewritten})
    assert rebased.exit_code == 0
    assert rebased.as_dict()["upstreams"][0]["streams"][0]["status"] == "rebased"
    assert len(harness.issues()) == 1

    added = [commit.sha for commit in harness.upstream.add_chain(2)]
    forward = harness.run(apply=True)
    assert forward.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 2
    task = parse_issue_body(issues[1]["body"], expected_repository=TARGET)
    assert task["upstream"]["event_id"] == "commit-range:range"
    assert task["upstream"]["from_sha"] == rewritten
    assert task["upstream"]["to_sha"] == added[-1]


def test_scan_canonical_upstream_casing_is_used_for_payload_and_ledger(
    tmp_path: Path,
) -> None:
    """A config casing variant must still key the ledger and the task by the API full_name.

    With the issue writer fixed, the planned event's upstream key and the payload's
    ``upstream.repository`` are the same value; a divergent casing would be a
    ``PolicyError`` before any write, so this pins that they can never diverge.
    """
    fake = FakeGitHub()
    upstream = fake.add_repo("Example/Upstream")
    fake.add_repo(TARGET)
    config = Config(
        schema_version="1.0.0",
        repository=TARGET,
        scan_owner="local",
        execution_owner="disabled",
        priority="P2",
        state_mode="local",
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id=UPSTREAM_ID,
                repository="example/UPSTREAM",  # case-insensitive configuration spelling
                ref="default",
                track=("commits",),
                baseline="head",
            ),
        ),
    )
    state_path = tmp_path / "state" / "ledger.sqlite"
    client = make_client(FakeTransport(fake))
    first = run_scan(config, apply=True, client=client, state_path=state_path, in_actions=False)
    assert first.exit_code == 0
    upstream.add_chain(2)
    second = run_scan(config, apply=True, client=client, state_path=state_path, in_actions=False)
    assert second.exit_code == 0
    assert second.as_dict()["upstreams"][0]["repository"] == "Example/Upstream"
    issues = fake.repo(TARGET).issues
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    assert task["upstream"]["repository"] == "Example/Upstream"
    with LocalLedger(state_path) as ledger:
        cursor = ledger.get_cursor("Example/Upstream", BRANCH_REF, "commits")
        assert cursor is not None
        assert ledger.find_task(task["task_id"]) is not None


def test_scan_tag_move_creates_one_history_reset_issue(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", upstream_ref=TAG_REF)
    harness.upstream.add_tag("v1", harness.upstream.head)
    harness.run(apply=True)
    pinned = harness.cursor("commits", ref=TAG_REF)
    assert pinned is not None and pinned.sha == harness.upstream.head

    orphan = harness.upstream.add_commit(parents=[], message="side root", branch="side")
    harness.upstream.tags["v1"] = orphan.sha
    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    task = parse_issue_body(harness.issues()[0]["body"], expected_repository=TARGET)
    assert task["type"] == "upstream.history-reset"
    assert task["upstream"]["event_id"] == f"history-reset:{orphan.sha}"
    cursor = harness.cursor("commits", ref=TAG_REF)
    assert cursor is not None and cursor.sha == pinned.sha


def test_scan_deleted_ref_is_blocked_without_writing(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    pinned = harness.cursor("commits")
    del harness.upstream.branches["main"]

    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    assert harness.issues() == []
    entry = report.as_dict()["upstreams"][0]["streams"][0]["blocked"][0]
    assert entry["reason"] == "ref-missing"
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == pinned.sha


def test_scan_unreachable_history_is_blocked_not_fast_forwarded(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    pinned = harness.cursor("commits")
    # Remove the recorded commit so ancestry cannot be decided, and move the branch.
    harness.upstream.commits.pop(pinned.sha)
    harness.upstream.add_commit(parents=[], message="new root", branch="main")

    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["anomaly"] == "unreachable"
    assert harness.issues() == []


def test_scan_rebaseline_refuses_while_an_outstanding_intent_exists(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    harness.upstream.add_chain(1)
    target_sha = harness.upstream.head
    with harness.open_ledger() as ledger:
        ledger.begin_intent(
            "task-" + "1" * 64,
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=BRANCH_REF,
            stream="commits",
            payload={"title": "pending synthetic event"},
            position=5,
        )
    with pytest.raises(StateError) as excinfo:
        harness.run(apply=True, baselines={UPSTREAM_ID: target_sha})
    assert "outstanding" in str(excinfo.value)
    assert harness.issues() == []


def test_scan_blocked_commits_stream_is_reported_on_an_unchanged_upstream(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    task_id = "task-" + "2" * 64
    with harness.open_ledger() as ledger:
        ledger.begin_intent(
            task_id,
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=BRANCH_REF,
            stream="commits",
            payload={"title": "synthetic blocked range"},
        )
        ledger.abandon_intent(task_id, "verify-failed")
    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["task_id"] == task_id
    assert harness.issues() == []


# --------------------------------------------------------------------------
# releases
# --------------------------------------------------------------------------
def test_scan_release_stream_pins_the_newest_floor_and_creates_one_issue_per_release(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("releases",), baseline="head")
    harness.upstream.add_release("v1", release_id=1)
    harness.upstream.add_release("v2", release_id=2)
    harness.upstream.add_release("draft", release_id=9, draft=True)
    first = harness.run(apply=True)
    assert first.exit_code == 0
    assert harness.issues() == []
    cursor = harness.cursor("releases")
    assert cursor is not None and cursor.event_id == "release:2"

    harness.upstream.add_release("v3", release_id=3, prerelease=True)
    second = harness.run(apply=True)
    assert second.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    assert task["upstream"]["event_id"] == "release:3"
    assert task["upstream"]["from_sha"] is None
    assert task["upstream"]["to_sha"] == point_event_anchor("release", "3")
    assert task["type"] == "upstream.port"
    cursor = harness.cursor("releases")
    assert cursor is not None and cursor.event_id == "release:3"

    # A draft is not a published event, even after the incidental id gap.
    harness.upstream.add_release("v4", release_id=4, draft=True)
    third = harness.run(apply=True)
    assert third.exit_code == 0
    assert len(harness.issues()) == 1
    harness.upstream.releases[-1]["draft"] = False
    fourth = harness.run(apply=True)
    assert fourth.exit_code == 0
    assert len(harness.issues()) == 2

    same = harness.run(apply=True)
    assert same.exit_code == 0
    assert len(harness.issues()) == 2


# --------------------------------------------------------------------------
# security advisories
# --------------------------------------------------------------------------
def test_scan_advisory_creates_one_security_task_and_an_edit_is_a_new_event(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("security",), baseline="explicit")
    harness.upstream.add_advisory(
        "GHSA-aaaa-bbbb-cccc",
        severity="high",
        published_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-02T00:00:00Z",
    )
    first = harness.run(apply=True)
    assert first.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 1
    task = parse_issue_body(issues[0]["body"], expected_repository=TARGET)
    assert task["type"] == "upstream.security"
    assert task["upstream"]["event_id"] == "security:GHSA-aaaa-bbbb-cccc@2024-01-02T00:00:00Z"
    assert task["priority_hint"] == "P1"  # high severity

    # An unchanged advisory is not re-created and is not even planned again: the
    # ledger record (and the non-abandoned intent) accounts for it.
    second = harness.run(apply=True)
    assert second.exit_code == 0
    assert len(harness.issues()) == 1
    assert second.as_dict()["summary"]["created"] == 0
    stream = second.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "up-to-date"
    assert stream["planned"] == 0
    assert stream["skipped"] == [task["task_id"]]

    # Editing the advisory changes updated_at, hence the identity: a new task.
    harness.upstream.advisories[0]["updated_at"] = "2024-02-02T00:00:00Z"
    edited = harness.run(apply=True)
    assert edited.exit_code == 0
    issues = harness.issues()
    assert len(issues) == 2
    newest = parse_issue_body(issues[1]["body"], expected_repository=TARGET)
    assert newest["upstream"]["event_id"] == "security:GHSA-aaaa-bbbb-cccc@2024-02-02T00:00:00Z"
    assert newest["task_id"] != task["task_id"]


def test_scan_advisory_endpoint_404_is_blocked_and_never_no_advisories(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("security",), baseline="explicit")
    harness.fake.route(
        "GET",
        "/repos/{owner}/{repo}/security-advisories",
        lambda request: (404, {"message": "Not Found"}),
    )
    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["reason"] == "advisory-api-inaccessible"
    assert "never reported as 'no advisories'" in stream["detail"]
    assert harness.issues() == []
    assert _post_issue_calls(harness.fake) == []


# --------------------------------------------------------------------------
# policy: visibility and owners
# --------------------------------------------------------------------------
def test_scan_private_upstream_to_public_target_is_refused_before_any_write(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.fake.set_visibility(UPSTREAM, "private")
    with pytest.raises(PolicyError) as excinfo:
        harness.run(apply=True)
    assert excinfo.value.exit_code == EXIT_POLICY
    assert "private" in str(excinfo.value)
    assert harness.issues() == []
    assert not harness.state_path.exists(), "the visibility refusal precedes the state write"
    assert {request.method for request in harness.fake.requests} == {"GET"}


def test_scan_policy_gate_refuses_apply_but_allows_every_dry_run(
    tmp_path: Path,
) -> None:
    disabled = _harness(tmp_path / "disabled", track=("commits",), baseline="head", scan_owner="disabled")
    with pytest.raises(PolicyError):
        disabled.run(apply=True)
    assert disabled.fake.requests == []  # the gate precedes every read
    assert disabled.run(apply=False).exit_code == 0

    cloud = _harness(
        tmp_path / "cloud",
        track=("commits",),
        baseline="head",
        scan_owner="cloud",
        state_mode="local",
    )
    with pytest.raises(PolicyError) as outside:
        cloud.run(apply=True, in_actions=False)
    assert "reusable workflow" in str(outside.value)
    with pytest.raises(ConfigError) as local_state:
        cloud.run(apply=True, in_actions=True)
    assert local_state.value.exit_code == 2
    assert cloud.run(apply=False, in_actions=False).exit_code == 0


def test_scan_cloud_apply_with_remote_state_succeeds_inside_actions(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path,
        track=("commits",),
        baseline="head",
        scan_owner="cloud",
        state_mode="remote",
    )
    report = harness.run(apply=True, in_actions=True)
    assert report.exit_code == 0
    assert STATE_LEDGER_PATH in harness.fake.repo(TARGET).files.get(STATE_REF, {})
    assert report.as_dict()["state_source"] == "ledger"
    assert report.as_dict()["in_actions"] is True


@pytest.mark.parametrize("execution_owner", ["local", "cloud", "disabled"])
def test_scan_policy_gate_is_keyed_on_scan_owner_only(tmp_path: Path, execution_owner: str) -> None:
    """``execution_owner`` never influences the scan gate (it is the executor role).

    ``scan_owner = "local"`` scans locally -- dry run and apply -- whatever the independent
    ``execution_owner`` says.  This is what makes a local scanner with a cloud executor (and
    the required cloud-scanner/local-executor split, tested the other way below) expressible.
    """
    harness = _harness(
        tmp_path,
        track=("commits",),
        baseline="head",
        scan_owner="local",
        execution_owner=execution_owner,
    )
    assert harness.run(apply=False).exit_code == 0
    # A first apply pins the baseline at head (nothing to create yet); then one new commit
    # must produce exactly one range issue, whatever the independent executor role is.
    assert harness.run(apply=True).exit_code == 0
    harness.upstream.add_chain(1)
    report = harness.run(apply=True)
    assert report.exit_code == 0
    assert len(harness.issues()) == 1


@pytest.mark.parametrize("execution_owner", ["local", "cloud", "disabled"])
def test_scan_policy_gate_cloud_scanner_is_refused_regardless_of_execution_owner(
    tmp_path: Path, execution_owner: str
) -> None:
    """The cloud-scanner gate reads only ``scan_owner``: Actions + remote state is required.

    Adding a local executor must not smuggle a local ``--apply`` past the gate, and a cloud
    executor must not change the refusal class either.
    """
    harness = _harness(
        tmp_path / execution_owner,
        track=("commits",),
        baseline="head",
        scan_owner="cloud",
        state_mode="local",
        execution_owner=execution_owner,
    )
    with pytest.raises(PolicyError) as outside:
        harness.run(apply=True, in_actions=False)
    assert "reusable workflow" in str(outside.value)
    with pytest.raises(ConfigError) as local_state:
        harness.run(apply=True, in_actions=True)
    assert local_state.value.exit_code == 2
    assert "shared remote state" in str(local_state.value)
    assert harness.fake.requests == [], "the policy gate precedes every read"
    assert harness.run(apply=False, in_actions=False).exit_code == 0


def test_scan_default_owner_is_legal_for_the_ledger(tmp_path: Path) -> None:
    owner = _default_owner()
    assert validate_owner(owner) == owner
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    report = harness.run(apply=True, driver_options={"owner": "upstream-sync.testhost.4242"})
    assert report.exit_code == 0


# --------------------------------------------------------------------------
# blocked ledger stream while other streams continue
# --------------------------------------------------------------------------
def test_scan_blocked_ledger_stream_is_reported_while_other_streams_continue(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits", "releases"), baseline="head")
    harness.run(apply=True)
    task_id = "task-" + "0" * 64
    with harness.open_ledger() as ledger:
        ledger.begin_intent(
            task_id,
            event_id="release:99",
            repo=UPSTREAM,
            ref=BRANCH_REF,
            stream="releases",
            payload={"title": "synthetic blocked event"},
        )
        ledger.abandon_intent(task_id, "verify-failed")
    harness.upstream.add_chain(1)
    harness.upstream.add_release("v1", release_id=1)
    report = harness.run(apply=True)

    assert report.exit_code == EXIT_STATE
    upstream = report.as_dict()["upstreams"][0]
    assert upstream["status"] == "blocked"
    streams = {stream["stream"]: stream for stream in upstream["streams"]}
    assert streams["commits"]["created"], "the commits stream must still run"
    assert streams["releases"]["status"] == "blocked"
    assert streams["releases"]["blocked"][0]["task_id"] == task_id
    assert streams["releases"]["blocked"][0]["reason"] == "verify-failed"
    assert len(harness.issues()) == 1  # only the commit-range issue


# --------------------------------------------------------------------------
# secrecy and usage
# --------------------------------------------------------------------------
def test_scan_token_never_appears_in_the_report_or_an_exception(tmp_path: Path) -> None:
    token = "scan-test-token-value"
    fake = FakeGitHub()
    fake.add_repo(UPSTREAM)
    fake.add_repo(TARGET)
    client = GitHubClient(token, transport=FakeTransport(fake), sleep=lambda _delay: None, max_attempts=1)
    config = _config(track=("commits",), baseline="head")
    report = run_scan(
        config,
        apply=False,
        client=client,
        state_path=tmp_path / "state" / "ledger.sqlite",
        in_actions=False,
    )
    assert token not in json.dumps(report.as_dict())
    assert token not in repr(report)

    missing_config = Config(
        schema_version="1.0.0",
        repository=TARGET,
        scan_owner="local",
        execution_owner="disabled",
        priority="P2",
        state_mode="local",
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id=UPSTREAM_ID,
                repository="Example/Missing",
                ref="default",
                track=("commits",),
                baseline="head",
            ),
        ),
    )
    with pytest.raises(NotFoundError) as excinfo:
        run_scan(
            missing_config,
            apply=False,
            client=GitHubClient(
                token, transport=FakeTransport(fake), sleep=lambda _delay: None, max_attempts=1
            ),
            in_actions=False,
        )
    assert token not in str(excinfo.value)
    assert token not in repr(excinfo.value)


@pytest.mark.parametrize(
    ("baselines", "pin_head"),
    [
        ({UPSTREAM_ID: "not-a-sha"}, False),
        ({"ghost": "a" * 40}, False),
        ({UPSTREAM_ID: "A" * 40}, False),
        ({UPSTREAM_ID: "a" * 40}, True),
    ],
)
def test_scan_malformed_baselines_are_usage_errors(
    tmp_path: Path,
    baselines: dict[str, str],
    pin_head: bool,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    with pytest.raises(UsageError) as excinfo:
        harness.run(apply=False, baselines=baselines, pin_head=pin_head)
    assert excinfo.value.exit_code == 2
    assert harness.fake.requests == []


def test_scan_baseline_for_a_missing_commit_is_a_usage_error(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    with pytest.raises(UsageError) as excinfo:
        harness.run(apply=True, baselines={UPSTREAM_ID: "b" * 40})
    assert excinfo.value.exit_code == 2
    assert harness.issues() == []


def test_scan_report_json_is_stable_and_complete(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    report = harness.run(apply=False)
    payload = report.as_dict()
    assert set(payload) == {
        "report_version",
        "command",
        "ok",
        "exit_code",
        "mode",
        "repository",
        "state_mode",
        "state_source",
        "in_actions",
        "upstreams",
        "summary",
        "message",
    }
    upstream = payload["upstreams"][0]
    assert set(upstream) == {
        "id",
        "repository",
        "ref",
        "ref_kind",
        "head_sha",
        "status",
        "detail",
        "next_action",
        "streams",
    }
    stream = upstream["streams"][0]
    assert set(stream) == {
        "stream",
        "status",
        "anomaly",
        "planned",
        "cursor_before",
        "cursor_after",
        "created",
        "adopted",
        "verified",
        "recorded",
        "skipped",
        "blocked",
        "detail",
        "next_action",
    }
    assert upstream["ref"] == BRANCH_REF
    assert upstream["ref_kind"] == "branch"
    assert upstream["head_sha"] == harness.upstream.head
    assert payload["message"] is None


def test_blocked_scan_message_names_streams_and_reasons_but_not_the_upstream(
    tmp_path: Path,
) -> None:
    """A non-ok report explains itself without leaking a (possibly private) upstream name.

    ``message`` is what the workflow's quiet summary prints into a public log, so it may only
    spell stream names, machine reasons and the structured action pointer.  The report itself
    still names the upstream for the operator (and ``verbose`` prints all of it).
    """
    private_upstream = "SecretOrg/PrivateUpstream"
    harness = _harness(
        tmp_path,
        track=("commits",),
        baseline="head",
        upstream_repository=private_upstream,
    )
    del harness.upstream.branches["main"]
    report = harness.run(apply=False)

    assert report.exit_code == EXIT_STATE
    payload = report.as_dict()
    assert payload["ok"] is False
    assert payload["message"] == ("the scan is BLOCKED: commits (ref-missing); read blocked[].next_action")
    assert private_upstream not in payload["message"]
    assert "SecretOrg" not in payload["message"]
    # The structured detail still names what the operator needs; only the safe summary is bare.
    assert payload["upstreams"][0]["repository"] == private_upstream
    assert harness.issues() == []
    assert _post_issue_calls(harness.fake) == []


def test_scan_reuses_the_remote_ledger_type_when_state_mode_is_remote(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    report = harness.run(apply=False)
    assert report.exit_code == 0
    assert report.as_dict()["state_source"] == "ledger"
    # A dry run on the remote ledger only reads: no state document is created.
    assert STATE_REF not in harness.fake.repo(TARGET).files
    assert harness.requests_of("PUT") == []


def test_scan_can_use_an_injected_remote_ledger(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    remote = RemoteLedger(harness.client, TARGET)
    report = harness.run(apply=True, ledger=remote)
    assert report.exit_code == 0
    assert remote.get_cursor(UPSTREAM, BRANCH_REF, "commits") is not None


# --------------------------------------------------------------------------
# Repair round 1 (SCAN-R1 findings and lead rulings)
# --------------------------------------------------------------------------
def test_scan_first_baseline_with_a_divergent_baseline_is_blocked_not_success(
    tmp_path: Path,
) -> None:
    """SCAN-R1-F1: a blocking first baseline must never be relabelled as success."""
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    harness.upstream.add_chain(2)
    orphan = harness.upstream.add_commit(parents=[], message="orphan", branch="other")

    report = harness.run(apply=True, baselines={UPSTREAM_ID: orphan.sha})
    assert report.exit_code == EXIT_STATE
    payload = report.as_dict()
    assert payload["ok"] is False
    assert payload["upstreams"][0]["status"] == "blocked"
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["anomaly"] == "force-push"
    assert stream["next_action"]
    tasks = harness.tasks()
    assert len(tasks) == 1
    assert tasks[0]["type"] == "upstream.history-reset"
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == orphan.sha


def test_scan_divergent_baseline_dry_run_and_apply_agree(tmp_path: Path) -> None:
    """A divergent explicit baseline is BLOCKED in the plan and in the applied scan."""
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    harness.upstream.add_chain(2)
    orphan = harness.upstream.add_commit(parents=[], message="orphan", branch="other")
    before = _snapshot(tmp_path)

    planned = harness.run(apply=False, baselines={UPSTREAM_ID: orphan.sha})
    assert planned.exit_code == EXIT_STATE
    planned_stream = planned.as_dict()["upstreams"][0]["streams"][0]
    assert planned_stream["status"] == "blocked"
    assert planned_stream["anomaly"] == "force-push"
    assert planned_stream["planned"] == 1
    assert planned_stream["next_action"]
    assert harness.issues() == []
    assert _snapshot(tmp_path) == before, "the dry run must write nothing"

    applied = harness.run(apply=True, baselines={UPSTREAM_ID: orphan.sha})
    assert applied.exit_code == EXIT_STATE
    applied_stream = applied.as_dict()["upstreams"][0]["streams"][0]
    assert applied_stream["status"] == planned_stream["status"]
    assert applied_stream["anomaly"] == planned_stream["anomaly"]
    assert applied_stream["next_action"] == planned_stream["next_action"]
    assert applied_stream["planned"] == planned_stream["planned"]
    assert applied_stream["created"] != [], "apply creates the reset task it planned"
    assert len(harness.issues()) == 1


def test_scan_first_baseline_with_an_unreachable_history_is_blocked(tmp_path: Path) -> None:
    """SCAN-R1-F1: an undecidable ancestry is a BLOCK, not a successful first baseline."""
    harness = _harness(tmp_path, track=("commits",), baseline="explicit")
    harness.upstream.add_chain(3)
    chain = _linear_range(harness.upstream, next(iter(harness.upstream.commits)), harness.upstream.head)
    baseline = chain[0]
    del harness.upstream.commits[chain[1]]  # an unreadable parent makes ancestry undecidable

    report = harness.run(apply=True, baselines={UPSTREAM_ID: baseline})
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["anomaly"] == "unreachable"
    assert harness.issues() == []
    cursor = harness.cursor("commits")
    assert cursor is not None and cursor.sha == baseline


# --------------------------------------------------------------------------
# SCAN-R1-F2: a local dry run reads the existing ledger (read-only)
# --------------------------------------------------------------------------
def test_scan_local_dry_run_reads_the_existing_ledger_and_reports_the_real_plan(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    pinned = harness.upstream.head
    harness.upstream.add_chain(2)

    before = _snapshot(tmp_path)
    before_files = _file_fingerprint(tmp_path)
    report = harness.run(apply=False)
    assert report.exit_code == 0
    payload = report.as_dict()
    assert payload["state_source"] == "ledger"
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["status"] == "planned"
    assert stream["anomaly"] == "fast-forward"
    assert stream["planned"] == 1
    assert stream["cursor_before"]["sha"] == pinned
    assert _snapshot(tmp_path) == before, "the read-only open must not create or touch a file"
    assert _file_fingerprint(tmp_path) == before_files, "the store must stay byte-identical"
    assert harness.issues() == []


def test_scan_local_dry_run_reports_a_recorded_rewrite_as_blocked(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    harness.upstream.add_commit(parents=[], message="rewritten root", branch="main")
    assert harness.run(apply=True).exit_code == EXIT_STATE
    before = _snapshot(tmp_path)

    report = harness.run(apply=False)
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["reason"] == "rebaseline-required"
    assert _snapshot(tmp_path) == before


# --------------------------------------------------------------------------
# SCAN-R1-F3: a dry run surfaces BLOCKED ledger intents (never drives run())
# --------------------------------------------------------------------------
def _abandon_intent(harness: Harness, task_id: str, *, stream: str = "commits") -> None:
    with harness.open_ledger() as ledger:
        ledger.begin_intent(
            task_id,
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=BRANCH_REF,
            stream=stream,
            payload={"title": "synthetic blocked event"},
        )
        ledger.abandon_intent(task_id, "verify-failed")


def test_scan_dry_run_reports_a_blocked_intent_in_local_state(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    task_id = "task-" + "3" * 64
    _abandon_intent(harness, task_id)
    before = _snapshot(tmp_path)

    report = harness.run(apply=False)
    assert report.exit_code == EXIT_STATE
    payload = report.as_dict()
    assert payload["state_source"] == "ledger"
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["task_id"] == task_id
    assert stream["blocked"][0]["reason"] == "verify-failed"
    assert stream["next_action"]
    assert _snapshot(tmp_path) == before


def test_scan_dry_run_reports_a_blocked_intent_in_remote_state(tmp_path: Path) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    harness.run(apply=True)
    task_id = "task-" + "4" * 64
    remote = RemoteLedger(harness.client, TARGET)
    try:
        remote.begin_intent(
            task_id,
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=BRANCH_REF,
            stream="commits",
            payload={"title": "synthetic blocked event"},
        )
        remote.abandon_intent(task_id, "verify-failed")
    finally:
        remote.close()
    document_before = _state_document(harness.fake)

    report = harness.run(apply=False)
    assert report.exit_code == EXIT_STATE
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["task_id"] == task_id
    assert _state_document(harness.fake) == document_before, "a dry run never writes the state doc"


# --------------------------------------------------------------------------
# SCAN-R1-F4: crash recovery runs even on no-work paths
# --------------------------------------------------------------------------
def _fail_first_record(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make ``ScanDriver.record`` raise once (a kill between commit_cursor and record)."""
    original = ScanDriver.record
    failures: list[str] = []

    def record_once(self: ScanDriver, event: PlannedEvent, **options: object) -> object:
        if not failures:
            failures.append(event.task_id)
            raise RuntimeError("simulated kill between commit_cursor and record")
        return original(self, event, **options)

    monkeypatch.setattr(ScanDriver, "record", record_once)
    return failures


def test_scan_recovers_a_lost_disposition_on_the_rebaseline_required_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    harness.upstream.add_commit(parents=[], message="rewritten root", branch="main")
    failures = _fail_first_record(monkeypatch)
    with pytest.raises(RuntimeError, match="simulated kill"):
        harness.run(apply=True)
    assert failures
    task_id = failures[0]
    with harness.open_ledger() as ledger:
        assert ledger.get_intent(task_id).state == "verified"
        assert ledger.find_task(task_id) is None
    monkeypatch.undo()

    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    assert len(harness.issues()) == 1
    with harness.open_ledger() as ledger:
        assert ledger.find_task(task_id) is not None
        pending = ledger.pending_intents(UPSTREAM, ref=BRANCH_REF, stream="commits")
        assert all(intent.task_id != task_id for intent in pending)


def test_scan_rebaseline_recovers_a_lost_disposition_before_rewinding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.run(apply=True)
    added = [commit.sha for commit in harness.upstream.add_chain(2)]
    failures = _fail_first_record(monkeypatch)
    with pytest.raises(RuntimeError, match="simulated kill"):
        harness.run(apply=True)
    assert failures
    task_id = failures[0]
    with harness.open_ledger() as ledger:
        assert ledger.find_task(task_id) is None
        assert ledger.get_intent(task_id).state == "verified"
    monkeypatch.undo()

    # The re-baseline settles the empty plan before rewinding the cursor: the lost record
    # is written while recoverable_intents can still see the verified intent.
    report = harness.run(apply=True, baselines={UPSTREAM_ID: added[-1]})
    assert report.exit_code == 0
    with harness.open_ledger() as ledger:
        assert ledger.find_task(task_id) is not None
        assert ledger.get_cursor(UPSTREAM, BRANCH_REF, "commits").sha == added[-1]


# --------------------------------------------------------------------------
# Lead rulings on the residuals
# --------------------------------------------------------------------------
def test_scan_pin_head_does_not_skip_unprocessed_releases(tmp_path: Path) -> None:
    """Ruling (a): --pin-head never re-pins a recorded release floor."""
    harness = _harness(tmp_path, track=("releases",), baseline="head")
    harness.upstream.add_release("v1", release_id=1)
    harness.upstream.add_release("v2", release_id=2)
    harness.run(apply=True)
    assert harness.cursor("releases").event_id == "release:2"
    harness.upstream.add_release("v3", release_id=3)

    report = harness.run(apply=True, pin_head=True)
    assert report.exit_code == 0
    stream = report.as_dict()["upstreams"][0]["streams"][0]
    assert stream["status"] == "applied"
    tasks = harness.tasks()
    assert len(tasks) == 1
    assert tasks[0]["upstream"]["event_id"] == "release:3"
    assert harness.cursor("releases").event_id == "release:3"


def test_scan_pin_head_rebaselines_commits_but_still_processes_releases(
    tmp_path: Path,
) -> None:
    harness = _harness(tmp_path, track=("commits", "releases"), baseline="head")
    harness.upstream.add_release("v1", release_id=1)
    harness.run(apply=True, pin_head=True)
    added = [commit.sha for commit in harness.upstream.add_chain(2)]
    harness.upstream.add_release("v2", release_id=2)

    report = harness.run(apply=True, pin_head=True)
    assert report.exit_code == 0
    streams = {stream["stream"]: stream for stream in report.as_dict()["upstreams"][0]["streams"]}
    assert streams["commits"]["status"] == "rebased"
    assert streams["commits"]["created"] == []
    assert streams["releases"]["status"] == "applied"
    tasks = harness.tasks()
    assert [task["upstream"]["event_id"] for task in tasks] == ["release:2"]
    assert harness.cursor("commits").sha == added[-1]


def test_scan_state_path_with_remote_mode_is_a_usage_error(tmp_path: Path) -> None:
    """Ruling (c): --state is meaningless for the remote ledger and must not be ignored."""
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    with pytest.raises(UsageError) as excinfo:
        harness.run(apply=False, state_path=tmp_path / "ignored.sqlite")
    assert excinfo.value.exit_code == 2
    assert "--state" in str(excinfo.value)
    assert harness.fake.requests == []


def test_scan_renamed_target_is_blocked_before_any_write(tmp_path: Path) -> None:
    """Ruling (e): a renamed target is detected like a renamed upstream."""
    harness = _harness(tmp_path, track=("commits",), baseline="head")
    harness.target.full_name = "Example/Consumer-Renamed"
    report = harness.run(apply=True)
    assert report.exit_code == EXIT_STATE
    payload = report.as_dict()
    assert payload["upstreams"][0]["status"] == "blocked"
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["blocked"][0]["reason"] == "repository-renamed"
    assert "target repository" in stream["detail"]
    assert harness.issues() == []
    assert not harness.state_path.exists()
    assert {request.method for request in harness.fake.requests} == {"GET"}


# --------------------------------------------------------------------------
# dedicated state token (UPSTREAM_SYNC_STATE_TOKEN)
# --------------------------------------------------------------------------
def test_scan_state_token_is_used_only_for_ledger_requests_and_never_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _harness(tmp_path, track=("commits",), baseline="head", state_mode="remote")
    state_token = "scan-state-ledger-token"
    monkeypatch.setenv(runtime.STATE_TOKEN_ENV, state_token)

    def factory(token: str | None = None) -> GitHubClient:
        return GitHubClient(
            token,
            transport=FakeTransport(harness.fake),
            sleep=lambda _delay: None,
            max_attempts=1,
        )

    monkeypatch.setattr(runtime, "build_client", factory)
    assert harness.run(apply=True).exit_code == 0  # pins the cursor -> ledger writes
    harness.upstream.add_chain(2)
    report = harness.run(apply=True)  # one issue -> normal client; ledger writes -> state token
    assert report.exit_code == 0
    assert len(harness.issues()) == 1

    normal_bearer = f"Bearer {FAKE_TOKEN}"
    state_bearer = f"Bearer {state_token}"
    target_path = f"/repos/{TARGET}"
    target_tokens: list[str | None] = []
    seen_state = False
    seen_normal = False
    for request in harness.fake.requests:
        bearer = request.header("Authorization")
        if (
            "/contents/.upstream-sync/state.json" in request.path
            or request.path in (f"/repos/{TARGET}/contents", f"/repos/{TARGET}/contents/")
            or request.path.endswith("/git/refs")
            or request.path.startswith(f"/repos/{TARGET}/git/ref")
        ):
            # Every request that reads or writes the ledger document / state ref, including the
            # absent-document contents-root readability probe: all are part of the ledger's own
            # read path and use the ledger client.
            assert bearer == state_bearer, request.path
            seen_state = True
        elif request.path == target_path:
            # The preflight target read uses the normal client; the absent-ledger
            # disambiguation read inside read_state_ledger uses the ledger client.
            assert bearer in {normal_bearer, state_bearer}, request.path
            target_tokens.append(bearer)
        else:
            assert bearer == normal_bearer, request.path
            seen_normal = True
    assert seen_state, "the remote ledger must have written through the state client"
    assert seen_normal, "issue/read requests must keep the normal client"
    assert normal_bearer in target_tokens  # preflight / writer target reads
    assert state_bearer in target_tokens  # the ledger's absent-document disambiguation read
    assert state_token not in json.dumps(report.as_dict())
    assert state_token not in repr(report)
    assert state_token not in json.dumps({"upstreams": [upstream.as_dict() for upstream in report.upstreams]})

"""Tests for the issue-writer pipeline (task U06).

Every acceptance criterion of U06 maps to at least one ``test_u06_*`` here:

* the happy path (one create, exact ``task_id`` envelope, labels created then applied,
  one ledger record) and the writer's verifiable :class:`WriteRecord`;
* duplicate prevention (second run, closed issues, paginated search, per-page scan,
  pull requests excluded, prose citations not treated as identities);
* explicit-target enforcement and the private→public visibility gate;
* creation/label failure never advancing the ledger, and a retry after a fault
  producing exactly one issue;
* lost create responses adopted by the U05 recovery rule instead of duplicated;
* payload tampering refused before any network write;
* label idempotency;
* no leakage of tokens, upstream file contents or credentials into the body;
* no authorization side effects (no approval label, no assignment, no state change).

No network is opened: every client runs on the in-memory ``FakeGitHub`` transport, and
the ledger is the real ``LocalLedger`` so the ordered
``intent -> create -> verify -> commit_cursor -> record`` protocol is exercised too.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync import contracts
from upstream_sync.config import Config, UpstreamConfig, WatchConfig
from upstream_sync.contracts import compute_maintainer_task_id, compute_task_id, split_event_id
from upstream_sync.errors import AuthError, ConfigError, ContractError, NetworkError, PolicyError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF, GitHubClient
from upstream_sync.issue_writer import (
    ENVELOPE_END_MARKER,
    ENVELOPE_MARKER,
    LABELS_BY_TYPE,
    IssueWriter,
    WriteRecord,
)
from upstream_sync.ledger import (
    EVIDENCE_KINDS,
    BlockedError,
    Cursor,
    EventPlan,
    LocalLedger,
    PlannedEvent,
    RemoteLedger,
    ScanDriver,
    assert_public_document,
    payload_digest,
)
from upstream_sync.ledger.records import digest_text, validate_evidence
from upstream_sync.taskgen import (
    event_url,
    parse_issue_body,
    point_event_anchor,
    render_issue_body,
)

#: Deliberately not credential-shaped: the repository secret audit greps the tree.
TOKEN = "not-a-real-token"
TARGET = "Example/Camera"
UPSTREAM = "Example/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
SHA_A = "a" * 40
SHA_B = "b" * 40
#: Exact identity-token shape, mirrored locally so a broken implementation cannot make
#: the assertions vacuous by moving the goalposts.
TASK_ID_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z_-])task-[0-9a-f]{64}(?![0-9A-Za-z_-])")
FIXTURE = (
    Path(__file__).resolve().parents[1] / "contracts" / "issue-task" / "v1" / "fixtures" / "task.valid.json"
)


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------
class Clock:
    """Deterministic epoch clock shared by the ledger and the writer."""

    def __init__(self, value: float = 1_700_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _config(*, repository: str = TARGET, upstream: str = UPSTREAM) -> Config:
    return Config(
        schema_version="1.0.0",
        repository=repository,
        scan_owner="local",
        execution_owner="disabled",
        priority="P2",
        state_mode="local",
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id="example",
                repository=upstream,
                ref="default",
                track=("commits",),
                baseline="explicit",
            ),
        ),
    )


def _task(
    *,
    repository: str = TARGET,
    upstream: str = UPSTREAM,
    event_id: str = "commit-range:range",
    from_sha: str | None = SHA_A,
    to_sha: str | None = SHA_B,
    commits: tuple[str, ...] | None = None,
    title: str = "Port the synthetic upstream range",
    ref: str = REF,
    task_type: str | None = None,
) -> dict[str, Any]:
    """Build a contract-valid ``upstream-sync`` task with a freshly computed id."""
    kind, key = split_event_id(event_id)
    if kind == "commit-range":
        resolved_to = SHA_B if to_sha is None else to_sha
        range_commits = (resolved_to,) if commits is None else commits
        resolved_from = from_sha
        compare_url = event_url(
            upstream, event_kind=kind, event_key=key, from_sha=from_sha, to_sha=resolved_to
        )
        resolved_type = task_type or "upstream.port"
    else:
        range_commits = ()
        resolved_from = None
        anchor = point_event_anchor(kind, key) if to_sha is None else to_sha
        resolved_to = anchor
        compare_url = event_url(upstream, event_kind=kind, event_key=key, from_sha=None, to_sha=anchor)
        resolved_type = task_type or {
            "release": "upstream.port",
            "security": "upstream.security",
            "history-reset": "upstream.history-reset",
        }.get(kind, "upstream.port")
    task_id = compute_task_id(
        source="upstream-sync",
        target_repo=repository,
        upstream_repo=upstream,
        ref=ref,
        from_sha=resolved_from,
        to_sha=resolved_to,
        event_kind=kind,
        event_key=key,
    )
    return {
        "schema_version": "1.0.0",
        "task_id": task_id,
        "source": "upstream-sync",
        "type": resolved_type,
        "repository": repository,
        "priority_hint": "P2",
        "title": title,
        "requirements": ["Assess the range and port applicable behavior"],
        "acceptance": ["Record the disposition and tests"],
        "upstream": {
            "repository": upstream,
            "ref": ref,
            "from_sha": resolved_from,
            "to_sha": resolved_to,
            "event_id": event_id,
            "commits": list(range_commits),
            "compare_url": compare_url,
        },
    }


def _maintainer_task(*, key: str = "issue-1", task_type: str = "bug") -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "task_id": compute_maintainer_task_id(target_repo=TARGET, maintainer_key=key),
        "source": "maintainer",
        "type": task_type,
        "repository": TARGET,
        "priority_hint": "P2",
        "title": "Manual maintenance request",
        "requirements": ["Do the requested change"],
        "acceptance": ["The change is reviewed"],
    }


def _fake(
    *,
    page_size: int = 100,
    target_visibility: str | None = "public",
    upstream_visibility: str | None = "public",
) -> FakeGitHub:
    fake = FakeGitHub(page_size=page_size)
    fake.add_repo(TARGET, visibility=target_visibility)
    fake.add_repo(UPSTREAM, visibility=upstream_visibility)
    return fake


def _client(fake: FakeGitHub, *, token: str | None = TOKEN) -> GitHubClient:
    return GitHubClient(
        token,
        transport=FakeTransport(fake),
        sleep=lambda _delay: None,
        rand=lambda: 1.0,
        max_attempts=1,
        base_backoff=0.0,
        max_backoff=0.0,
    )


def _writer(
    fake: FakeGitHub,
    *,
    config: Config | None = None,
    search_attempts: int = 2,
    retry_delay: float = 0.0,
    sleep: Any = None,
    clock: Clock | None = None,
    token: str | None = TOKEN,
) -> IssueWriter:
    return IssueWriter(
        config if config is not None else _config(),
        _client(fake, token=token),
        search_attempts=search_attempts,
        retry_delay=retry_delay,
        sleep=(lambda _delay: None) if sleep is None else sleep,
        clock=clock or Clock(),
    )


def _driver(ledger: LocalLedger, writer: IssueWriter) -> ScanDriver:
    return ScanDriver(
        ledger,
        writer,
        owner="u06-writer",
        retry_delay=0.0,
        sleep=lambda _delay: None,
        verify_attempts=2,
        lookup_attempts=2,
    )


def _event(task: dict[str, Any], *, cursor_sha: str | None = None) -> EventPlan:
    upstream = task["upstream"]
    return EventPlan(
        event_id=upstream["event_id"],
        task_id=task["task_id"],
        payload=task,
        cursor_sha=upstream["to_sha"] if cursor_sha is None else cursor_sha,
    )


def _seed_marker(
    fake: FakeGitHub,
    task: dict[str, Any],
    *,
    state: str = "open",
    title: str = "Existing task issue",
) -> dict[str, Any]:
    return fake.repo(TARGET).add_issue(
        title=title,
        state=state,
        body=render_issue_body(task),
    )


def _issue_writes(fake: FakeGitHub) -> list[tuple[str, str]]:
    return [(request.method, request.path) for request in fake.requests if request.method != "GET"]


def _post_issue_count(fake: FakeGitHub) -> int:
    path = f"/repos/{TARGET}/issues"
    return sum(1 for request in fake.requests if request.method == "POST" and request.path == path)


def _post_label_count(fake: FakeGitHub) -> int:
    path = f"/repos/{TARGET}/labels"
    return sum(1 for request in fake.requests if request.method == "POST" and request.path == path)


def _install_issue_create(fake: FakeGitHub, handler: Any) -> None:
    fake.route("POST", "/repos/{owner}/{repo}/issues", handler)


def _create_like_github(fake: FakeGitHub, request: Any) -> tuple[int, dict[str, Any]]:
    """Reproduce the fake's built-in issue creation for a custom route."""
    data = request.json() or {}
    issue = fake.repo(TARGET).add_issue(
        title=data.get("title") or "issue",
        body=data.get("body") or "",
        labels=[str(name) for name in (data.get("labels") or [])],
    )
    return 201, issue


@pytest.fixture
def ledgers(tmp_path: Path):
    """Factory for real ``LocalLedger`` stores, closed deterministically afterwards."""
    created: list[LocalLedger] = []

    def factory(name: str = "state.sqlite") -> LocalLedger:
        ledger = LocalLedger(tmp_path / name, clock=Clock())
        created.append(ledger)
        return ledger

    yield factory
    for ledger in created:
        ledger.close()


# --------------------------------------------------------------------------
# happy path
# --------------------------------------------------------------------------
def test_u06_happy_path_creates_one_issue_with_exact_id_labels_and_one_record(
    ledgers: Any,
) -> None:
    fake = _fake()
    ledger = ledgers()
    task = _task()
    clock = Clock()
    writer = IssueWriter(
        _config(),
        _client(fake),
        search_attempts=2,
        retry_delay=0.0,
        sleep=lambda _delay: None,
        clock=clock,
    )

    outcome = _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.created == (task["task_id"],)
    issues = fake.repo(TARGET).issues
    assert len(issues) == 1, "exactly one issue must be created"
    issue = issues[0]
    # Envelope: exactly one marker pair carrying the exact task id.
    body = issue["body"]
    assert body.count(ENVELOPE_MARKER) == 1
    assert body.count(ENVELOPE_END_MARKER) == 1
    envelope = parse_issue_body(body)
    assert envelope["task_id"] == task["task_id"]
    assert envelope == task
    assert "display only" in body
    # Labels: created first, then applied to the issue.
    writes = _issue_writes(fake)
    assert ("POST", f"/repos/{TARGET}/labels") in writes
    assert writes.index(("POST", f"/repos/{TARGET}/labels")) < writes.index(
        ("POST", f"/repos/{TARGET}/issues")
    )
    assert _post_label_count(fake) == 1
    assert _post_issue_count(fake) == 1
    assert issue["labels"] == [{"name": "upstream.port"}]
    assert [label["name"] for label in fake.repo(TARGET).labels] == ["upstream.port"]
    # Ledger: one verified intent, one cursor advance, exactly one disposition record.
    intent = ledger.get_intent(task["task_id"])
    assert intent is not None and intent.state == "verified"
    assert intent.issue_number == issue["number"]
    cursor = ledger.get_cursor(UPSTREAM, REF, STREAM)
    assert cursor is not None and cursor.position == 1 and cursor.sha == SHA_B
    records = ledger.list_records(UPSTREAM)
    assert len(records) == 1
    assert records[0].task_id == task["task_id"]
    assert records[0].disposition == "deferred"
    assert records[0].evidence["issue_number"] == issue["number"]
    assert records[0].evidence["issue_url"] == issue["html_url"]
    # The writer emitted a verifiable scan record for the same write.
    written = writer.record_for(task["task_id"])
    assert written is not None and written.created and written.issue_number == issue["number"]
    assert written.body_digest == digest_text(body)
    assert written.written_at == "2023-11-14T22:13:20.000000Z"


def test_u06_frozen_fixture_task_is_accepted() -> None:
    """The frozen canonical fixture (not a hand-built task) must be writable."""
    task = json.loads(FIXTURE.read_text(encoding="utf-8"))
    fake = _fake()
    record = _writer(fake).write(task, target=task["repository"])

    assert record.created
    assert record.task_id == task["task_id"]
    assert parse_issue_body(fake.repo(task["repository"]).issues[0]["body"]) == task


# --------------------------------------------------------------------------
# duplicate prevention
# --------------------------------------------------------------------------
def test_u06_second_write_adopts_and_never_duplicates() -> None:
    fake = _fake()
    writer = _writer(fake)
    task = _task()

    first = writer.write(task, target=TARGET)
    second = writer.write(task, target=TARGET)

    assert first.created and first.issue_number == 1
    assert second.adopted and second.issue_number == first.issue_number
    assert second.body_digest == first.body_digest
    assert len(fake.repo(TARGET).issues) == 1
    assert _post_issue_count(fake) == 1
    assert _post_label_count(fake) == 1, "an adopted issue must not re-create labels"


def test_u06_closed_issue_counts_as_existing(ledgers: Any) -> None:
    fake = _fake()
    task = _task()
    existing = _seed_marker(fake, task, state="closed")
    ledger = ledgers()

    outcome = _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.created == ()
    assert outcome.adopted == (task["task_id"],)
    assert _post_issue_count(fake) == 0, "a closed issue must never be duplicated"
    intent = ledger.get_intent(task["task_id"])
    assert intent is not None and intent.issue_number == existing["number"]
    assert ledger.get_cursor(UPSTREAM, REF, STREAM).position == 1
    assert ledger.list_records(UPSTREAM)[0].evidence["issue_number"] == existing["number"]


def test_u06_marker_on_the_last_page_of_a_paginated_search() -> None:
    fake = _fake(page_size=2)
    repo = fake.repo(TARGET)
    for index in range(5):
        repo.add_issue(title=f"noise {index}", body="unrelated", state="closed" if index % 2 else "open")
    repo.add_issue(title="a pull request", body="unrelated", pull_request=True)
    task = _task()
    existing = _seed_marker(fake, task)

    record = _writer(fake, search_attempts=1).write(task, target=TARGET)

    assert record.adopted and record.issue_number == existing["number"]
    assert _post_issue_count(fake) == 0
    issue_pages = [
        request
        for request in fake.requests
        if request.method == "GET" and request.path == f"/repos/{TARGET}/issues"
    ]
    assert len(issue_pages) >= 3, "the whole paginated list must be searched"
    assert [request.param("state") for request in issue_pages] == ["all"] * len(issue_pages)


def test_u06_search_believes_absence_only_after_bounded_re_reads() -> None:
    fake = _fake()
    task = _task()
    seeded: dict[str, Any] = {}
    sleeps: list[float] = []

    def sleep(_delay: float) -> None:
        sleeps.append(_delay)
        if not seeded:
            seeded["issue"] = _seed_marker(fake, task)

    writer = _writer(fake, search_attempts=3, retry_delay=0.0, sleep=sleep)
    record = writer.write(task, target=TARGET)

    assert record.adopted, "a marker that appears after one re-read must be adopted"
    assert record.issue_number == seeded["issue"]["number"]
    assert len(sleeps) == 1
    assert _post_issue_count(fake) == 0


def test_u06_search_retries_are_bounded_before_creating() -> None:
    fake = _fake()
    sleeps: list[float] = []
    writer = _writer(fake, search_attempts=3, sleep=lambda delay: sleeps.append(delay))

    record = writer.write(_task(), target=TARGET)

    assert record.created
    assert len(sleeps) == 2, "search_attempts - 1 re-reads, never an unbounded loop"


def test_u06_pull_requests_are_never_adopted_as_the_task_issue() -> None:
    fake = _fake()
    task = _task()
    pr = fake.repo(TARGET).add_issue(
        title="PR carrying the same envelope",
        body=render_issue_body(task),
        pull_request=True,
    )
    writer = _writer(fake)

    record = writer.write(task, target=TARGET)

    assert record.created, "a pull request is never the tracker issue"
    assert record.issue_number != pr["number"]
    assert len(fake.repo(TARGET).issues) == 2
    again = writer.write(task, target=TARGET)
    assert again.adopted and again.issue_number == record.issue_number


def test_u06_two_matching_issues_block_instead_of_guessing() -> None:
    fake = _fake()
    task = _task()
    _seed_marker(fake, task, title="first")
    _seed_marker(fake, task, title="second")

    with pytest.raises(BlockedError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert caught.value.task_id == task["task_id"]
    assert _post_issue_count(fake) == 0


def test_u06_broken_envelope_with_the_exact_id_blocks_instead_of_duplicating() -> None:
    fake = _fake()
    task = _task()
    broken = f'{ENVELOPE_MARKER}\n```json\n{{"task_id": "{task["task_id"]}"}}\n```\n{ENVELOPE_END_MARKER}\n'
    fake.repo(TARGET).add_issue(title="broken task body", body=broken)

    with pytest.raises(BlockedError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert caught.value.task_id == task["task_id"]
    assert "malformed or belongs to another target" in str(caught.value)
    assert _post_issue_count(fake) == 0


def test_u06_prose_citation_of_the_task_id_is_not_an_identity() -> None:
    fake = _fake()
    task = _task()
    fake.repo(TARGET).add_issue(title="discussion", body=f"see {task['task_id']} for context")

    record = _writer(fake).write(task, target=TARGET)

    assert record.created, "only the machine envelope carries identity, not prose"


# --------------------------------------------------------------------------
# explicit target
# --------------------------------------------------------------------------
def test_u06_write_requires_an_explicit_matching_target() -> None:
    fake = _fake()
    writer = _writer(fake)
    task = _task()

    with pytest.raises(TypeError):
        writer.write(task)
    with pytest.raises(ConfigError):
        writer.write(task, target=None)
    with pytest.raises(ConfigError):
        writer.write(task, target="")
    with pytest.raises(PolicyError):
        writer.write(task, target="Example/Other")

    # A payload whose own repository differs from the explicit target is refused too.
    other = _task(repository="Example/Other")
    with pytest.raises(PolicyError):
        writer.write(other, target=TARGET)

    # Even a well-formed task for another repository is refused: the configured target
    # is the allowlist, not the payload.
    fake.add_repo("Example/Other")
    with pytest.raises(PolicyError):
        writer.write(other, target="Example/Other")
    assert fake.repo("Example/Other").issues == []
    assert fake.repo("Example/Other").labels == []

    assert fake.requests == [], "a refused target must not reach the network"
    assert fake.repo(TARGET).issues == []


def test_u06_create_task_issue_writes_to_the_target_not_the_scanned_upstream(ledgers: Any) -> None:
    """``PlannedEvent.repo`` is the ledger's upstream key, never a write destination."""
    fake = _fake()
    task = _task()
    writer = _writer(fake)
    driver = _driver(ledgers(), writer)
    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
    assert planned.repo == UPSTREAM, "the ledger keys the event by the scanned upstream"

    created = writer.create_task_issue(planned)

    assert created.number == 1
    assert len(fake.repo(TARGET).issues) == 1, "the issue is created in the configured target"
    assert fake.repo(UPSTREAM).issues == [], "the scanned upstream is never written to"
    writes = [(request.method, request.path) for request in fake.requests if request.method != "GET"]
    assert writes == [
        ("POST", f"/repos/{TARGET}/labels"),
        ("POST", f"/repos/{TARGET}/issues"),
    ], "no write may be addressed to the scanned upstream"
    # The read/dedup side is target-scoped for the same reason.
    snapshot = writer.find_task_issue(task["task_id"])
    assert snapshot is not None and snapshot.number == created.number
    assert writer.read_issue(created.number) is not None


@pytest.mark.parametrize("event_repo", [TARGET, "Example/Other", "example/upstream"])
def test_u06_create_task_issue_refuses_a_mismatched_upstream_key(ledgers: Any, event_repo: str) -> None:
    """The ledger key and the task's upstream must name the same repository."""
    fake = _fake()
    task = _task()  # payload upstream is Example/Upstream
    writer = _writer(fake)
    driver = _driver(ledgers(), writer)
    planned = driver.plan(event_repo, REF, STREAM, [_event(task)]).events[0]
    assert planned.repo == event_repo

    with pytest.raises(PolicyError) as caught:
        writer.create_task_issue(planned)

    assert "does not match the task's upstream" in str(caught.value)
    assert "payload upstream.repository" in str(caught.value)
    assert fake.requests == [], "the mismatch is refused before any client call"
    assert fake.repo(TARGET).issues == []
    assert fake.repo(UPSTREAM).issues == []
    assert writer.record_for(task["task_id"]) is None


def test_u06_create_task_issue_skips_the_upstream_key_check_for_maintainer() -> None:
    """A maintainer payload has no upstream block, so the key check cannot apply."""
    fake = _fake()
    task = _maintainer_task()
    writer = _writer(fake)
    planned = PlannedEvent(
        repo="Example/Unrelated",
        ref=REF,
        stream=STREAM,
        event_id="release:99",
        task_id=task["task_id"],
        payload=task,
        payload_digest=payload_digest(task),
        position=1,
        cursor_sha=SHA_B,
        target_cursor=Cursor.design(
            "Example/Unrelated", REF, STREAM, sha=SHA_B, event_id="release:99", position=1
        ),
    )

    with pytest.raises(ContractError) as caught:
        writer.create_task_issue(planned)

    assert not isinstance(caught.value, PolicyError), "the upstream-key check must be skipped"
    assert "maintainer" in str(caught.value), "it reaches the maintainer identity check instead"
    assert fake.requests == []
    assert fake.repo(TARGET).issues == []


def test_u06_driver_run_keyed_by_upstream_writes_into_the_target(ledgers: Any) -> None:
    """End-to-end: the driver's upstream key must not leak into the write destination."""
    fake = _fake()
    task = _task()
    ledger = ledgers()
    writer = _writer(fake)
    driver = _driver(ledger, writer)

    outcome = driver.run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.created == (task["task_id"],)
    assert outcome.repo == UPSTREAM
    assert len(fake.repo(TARGET).issues) == 1
    assert fake.repo(UPSTREAM).issues == []
    cursor = ledger.get_cursor(UPSTREAM, REF, STREAM)
    assert cursor is not None and cursor.position == 1
    assert ledger.get_cursor(TARGET, REF, STREAM) is None, "cursors stay keyed by the upstream"
    intent = ledger.get_intent(task["task_id"])
    assert intent is not None and intent.repo == UPSTREAM
    again = _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert again.skipped == (task["task_id"],)
    assert len(fake.repo(TARGET).issues) == 1


def test_u06_create_task_issue_refuses_a_payload_for_another_target(ledgers: Any) -> None:
    """The payload's repository must equal the configured target (the ledger key is not it)."""
    fake = _fake()
    other = _task(repository="Example/Other")  # upstream stays Example/Upstream
    writer = _writer(fake)
    driver = _driver(ledgers(), writer)
    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(other)]).events[0]
    assert planned.repo == other["upstream"]["repository"], "the ledger key matches the upstream"

    with pytest.raises(PolicyError) as caught:
        writer.create_task_issue(planned)

    assert "payload and the write target must agree" in str(caught.value)
    assert fake.requests == [], "the refusal happens before any client call"
    assert fake.repo(TARGET).issues == []
    assert fake.repo(UPSTREAM).issues == []


def test_u06_dedup_and_reads_are_scoped_to_the_target(ledgers: Any) -> None:
    """An envelope in the scanned upstream repository is not the tracker issue."""
    fake = _fake()
    task = _task()
    upstream_issue = fake.repo(UPSTREAM).add_issue(title="upstream copy", body=render_issue_body(task))
    writer = _writer(fake)
    driver = _driver(ledgers(), writer)

    assert writer.find_task_issue(task["task_id"]) is None, "dedup searches the target only"
    assert writer.read_issue(upstream_issue["number"]) is None, "reads are target-scoped"

    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
    created = writer.create_task_issue(planned)

    assert created.number == 1
    assert len(fake.repo(TARGET).issues) == 1
    assert len(fake.repo(UPSTREAM).issues) == 1, "the upstream issue is left untouched"
    found = writer.find_task_issue(task["task_id"])
    assert found is not None and found.number == created.number


def test_u06_create_task_issue_rejects_an_event_task_id_mismatch(ledgers: Any) -> None:
    """The driver's task id and the payload's task id must be the same identity."""
    fake = _fake()
    task = _task()
    writer = _writer(fake)
    driver = _driver(ledgers(), writer)
    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
    other = dataclasses.replace(planned, task_id="task-" + "0" * 64)

    with pytest.raises(ContractError) as caught:
        writer.create_task_issue(other)
    assert "does not match its payload" in str(caught.value)
    assert _post_issue_count(fake) == 0


# --------------------------------------------------------------------------
# visibility gate
# --------------------------------------------------------------------------
@pytest.mark.parametrize("upstream_visibility", ["private", "internal"])
def test_u06_private_upstream_never_writes_a_public_issue(upstream_visibility: str) -> None:
    fake = _fake(target_visibility="public", upstream_visibility=upstream_visibility)
    writer = _writer(fake)

    with pytest.raises(PolicyError) as caught:
        writer.write(_task(), target=TARGET)

    assert "private upstream" in str(caught.value)
    assert fake.repo(TARGET).issues == []
    assert _issue_writes(fake) == [], "the gate runs before any write"
    # The visibility decision really did resolve both repositories first.
    get_paths = {(request.method, request.path) for request in fake.requests}
    assert ("GET", f"/repos/{UPSTREAM}") in get_paths
    assert ("GET", f"/repos/{TARGET}") in get_paths


@pytest.mark.parametrize(
    "target_visibility,upstream_visibility",
    [(None, "public"), ("public", None), (None, None)],
)
def test_u06_unknown_visibility_fails_closed(
    target_visibility: str | None, upstream_visibility: str | None
) -> None:
    fake = _fake(target_visibility=target_visibility, upstream_visibility=upstream_visibility)

    with pytest.raises(PolicyError) as caught:
        _writer(fake).write(_task(), target=TARGET)

    assert "visibility" in str(caught.value)
    assert fake.repo(TARGET).issues == []
    assert _issue_writes(fake) == []


def test_u06_private_to_private_is_allowed() -> None:
    fake = _fake(target_visibility="private", upstream_visibility="private")

    record = _writer(fake).write(_task(), target=TARGET)

    assert record.created
    assert record.upstream_visibility == "private"
    assert record.target_visibility == "private"
    assert len(fake.repo(TARGET).issues) == 1


# --------------------------------------------------------------------------
# creation failure does not advance
# --------------------------------------------------------------------------
def _fail_create(fake: FakeGitHub, response: tuple[int, dict[str, Any]]) -> None:
    def handler(_request: Any) -> tuple[int, dict[str, Any]]:
        return response

    _install_issue_create(fake, handler)


@pytest.mark.parametrize(
    "fault,response",
    [
        ("network-5xx", (500, {"message": "Server Error"})),
        ("auth-401", (401, {"message": "Bad credentials"})),
    ],
)
def test_u06_create_failure_does_not_advance_the_ledger(
    ledgers: Any, fault: str, response: tuple[int, dict[str, Any]]
) -> None:
    fake = _fake()
    _fail_create(fake, response)
    ledger = ledgers()
    writer = _writer(fake)
    task = _task()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert caught.value.task_id == task["task_id"]
    # U05 review F3: the published reason is a closed machine code, the human sentence
    # is local-only detail (the remote document must never carry free text).
    assert caught.value.reason == "create-failed"
    # The cursor never moved; the intent is durable and discoverable for a human.
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None
    intent = ledger.get_intent(task["task_id"])
    assert intent is not None and intent.state == "abandoned"
    assert intent.reason == "create-failed"
    assert "create call raised" in (intent.reason_detail or "")
    assert [item.task_id for item in ledger.blocked_intents(UPSTREAM)] == [task["task_id"]]
    assert ledger.list_records(UPSTREAM) == []
    assert fake.repo(TARGET).issues == []
    assert _post_issue_count(fake) == 1, "a failed create is attempted exactly once"
    assert writer.record_for(task["task_id"]) is None

    # An automatic retry must refuse rather than re-send: no duplicate, no cursor move.
    with pytest.raises(BlockedError):
        _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert _post_issue_count(fake) == 1
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None


def test_u06_contract_violation_is_refused_before_the_create_call(ledgers: Any) -> None:
    fake = _fake()
    ledger = ledgers()
    task = _task()
    tampered = dict(task)
    tampered["upstream"] = dict(task["upstream"], to_sha="c" * 40)

    with pytest.raises(BlockedError):
        _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(tampered)])

    assert _post_issue_count(fake) == 0, "a contract violation must never reach the API"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None
    assert ledger.get_intent(tampered["task_id"]).state == "abandoned"
    assert fake.repo(TARGET).issues == []


@pytest.mark.parametrize(
    "fault,response,error",
    [
        ("network-5xx", (500, {"message": "Server Error"}), NetworkError),
        ("auth-401", (401, {"message": "Bad credentials"}), AuthError),
    ],
)
def test_u06_retry_after_create_fault_creates_exactly_one_issue(
    ledgers: Any,
    fault: str,
    response: tuple[int, dict[str, Any]],
    error: type[Exception],
) -> None:
    """A failed create never leaves a partial issue; the next attempt is safe.

    U05 resolves an *ambiguous* create (the request may have landed) with a bounded
    marker search and a durable ``BLOCKED`` - never a silent resend.  These two faults
    are provably not ambiguous: the server rejected the call, the repository holds no
    issue, and the writer-level retry therefore creates exactly one issue.  A later
    driver run adopts that issue instead of duplicating it.
    """
    fake = _fake()
    failures = {"remaining": 1}

    def handler(request: Any) -> tuple[int, dict[str, Any]]:
        if failures["remaining"]:
            failures["remaining"] -= 1
            return response
        return _create_like_github(fake, request)

    _install_issue_create(fake, handler)
    writer = _writer(fake)
    task = _task()

    with pytest.raises(error):
        writer.write(task, target=TARGET)
    assert fake.repo(TARGET).issues == [], "the failed attempt created nothing"
    assert writer.record_for(task["task_id"]) is None

    record = writer.write(task, target=TARGET)
    assert record.created
    assert len(fake.repo(TARGET).issues) == 1

    # Retrying again adopts, and a driver run over a fresh ledger adopts too.
    assert writer.write(task, target=TARGET).adopted
    ledger = ledgers("retry.sqlite")
    outcome = _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert outcome.adopted == (task["task_id"],)
    assert outcome.created == ()
    assert len(fake.repo(TARGET).issues) == 1


def test_u06_lost_create_response_is_adopted_not_duplicated(ledgers: Any) -> None:
    fake = _fake()

    def handler(request: Any) -> tuple[int, dict[str, Any]]:
        _create_like_github(fake, request)
        raise NetworkError("connection reset after the issue was created")

    _install_issue_create(fake, handler)
    ledger = ledgers()
    writer = _writer(fake)
    task = _task()

    outcome = _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.created == (task["task_id"],)
    assert _post_issue_count(fake) == 1, "a lost response must never trigger a second create"
    assert len(fake.repo(TARGET).issues) == 1
    intent = ledger.get_intent(task["task_id"])
    assert intent is not None and intent.state == "verified"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM).position == 1
    assert len(ledger.list_records(UPSTREAM)) == 1
    # The next scan is a no-op over the same marker.
    again = _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert again.skipped == (task["task_id"],)
    assert _post_issue_count(fake) == 1


def test_u06_create_path_adopts_a_marker_its_first_lookup_could_not_see(ledgers: Any) -> None:
    """Eventual consistency: a lagging list must not turn a late marker into a duplicate."""
    fake = _fake()
    task = _task()
    existing = _seed_marker(fake, task)
    repo = fake.repo(TARGET)
    calls = {"count": 0}

    def handler(_request: Any) -> tuple[int, list[dict[str, Any]]]:
        calls["count"] += 1
        return (200, [] if calls["count"] == 1 else list(repo.issues))

    fake.route("GET", "/repos/{owner}/{repo}/issues", handler)

    outcome = _driver(ledgers(), _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.adopted == (task["task_id"],)
    assert outcome.created == ()
    assert _post_issue_count(fake) == 0, "the writer's own dedup must catch the late marker"
    assert len(repo.issues) == 1
    assert existing["number"] == repo.issues[0]["number"]


@pytest.mark.parametrize(
    "response",
    [
        (500, {"message": "Server Error"}),
        (401, {"message": "Bad credentials"}),
    ],
)
def test_u06_rescan_after_a_definitive_create_fault_creates_exactly_one_issue(
    ledgers: Any, response: tuple[int, dict[str, Any]]
) -> None:
    """The audited ``resolve_block`` path turns a repaired fault into exactly one issue.

    U05 forbids an automatic resend after a create that raised: the intent becomes a
    durable BLOCKED with the machine reason ``create-failed`` (the human sentence is
    local-only ``reason_detail``).  U05R2-F1 made the restored state match what is
    known: with no issue number a plain resolve restores ``creating`` (bounded search,
    then BLOCK - it never creates), while the operator's explicit "I checked, no issue
    exists, try once more" decision is ``allow_retry=True``, which restores ``pending``.
    This test uses that explicit retry path and proves it creates exactly once.
    """
    fake = _fake()
    failures = {"remaining": 1}

    def handler(request: Any) -> tuple[int, dict[str, Any]]:
        if failures["remaining"]:
            failures["remaining"] -= 1
            return response
        return _create_like_github(fake, request)

    _install_issue_create(fake, handler)
    task = _task()
    ledger = ledgers()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert caught.value.reason == "create-failed"
    blocked = ledger.get_intent(task["task_id"])
    assert blocked is not None and blocked.state == "abandoned"
    assert blocked.reason == "create-failed"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None
    assert fake.repo(TARGET).issues == []

    resolved = ledger.resolve_block(
        task["task_id"],
        operator="u06-operator",
        note="transient GitHub fault repaired; no issue exists",
        allow_retry=True,
    )
    assert resolved.state == "pending"
    assert resolved.reason is None and resolved.reason_detail is None
    audit = ledger.resolutions(task["task_id"])
    assert len(audit) == 1
    assert audit[0]["operator"] == "u06-operator"
    assert audit[0]["reason"] == "create-failed"
    assert audit[0]["restored_state"] == "pending"

    outcome = _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert outcome.created == (task["task_id"],)
    assert len(fake.repo(TARGET).issues) == 1
    assert _post_issue_count(fake) == 2, "one rejected call, then exactly one successful create"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM).position == 1
    records = ledger.list_records(UPSTREAM)
    assert len(records) == 1
    assert records[0].evidence["issue_number"] == 1
    assert set(records[0].evidence) <= set(EVIDENCE_KINDS)
    again = _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert again.skipped == (task["task_id"],)
    assert len(fake.repo(TARGET).issues) == 1


# --------------------------------------------------------------------------
# payload re-validation
# --------------------------------------------------------------------------
def test_u06_payload_tampering_is_refused_before_any_write() -> None:
    fake = _fake()
    writer = _writer(fake)
    task = _task()
    tampered = dict(task)
    # Change an identity component (the range head) without recomputing the id.
    tampered["upstream"] = dict(task["upstream"], to_sha="c" * 40)

    with pytest.raises(ContractError) as caught:
        writer.write(tampered, target=TARGET)

    assert "task_id does not match" in str(caught.value)
    assert fake.requests == [], "the contract check precedes every network call"
    assert fake.repo(TARGET).issues == []


def test_u06_payload_must_target_the_explicit_target() -> None:
    fake = _fake()
    other = _task(repository="Example/Other")

    with pytest.raises(PolicyError):
        _writer(fake).write(other, target=TARGET)

    assert fake.requests == []


def test_u06_maintainer_task_needs_the_trusted_key_and_gets_its_label() -> None:
    fake = _fake()
    writer = _writer(fake)
    task = _maintainer_task(key="issue-1", task_type="bug")

    with pytest.raises(ContractError) as caught:
        writer.write(task, target=TARGET)
    assert "maintainer" in str(caught.value)
    assert fake.repo(TARGET).issues == []

    with pytest.raises(ContractError):
        writer.write(task, target=TARGET, maintainer_key="a-different-key")

    record = writer.write(task, target=TARGET, maintainer_key="issue-1")
    assert record.created
    assert fake.repo(TARGET).issues[0]["labels"] == [{"name": "bug"}]


# --------------------------------------------------------------------------
# labels
# --------------------------------------------------------------------------
def test_u06_label_mapping_matches_the_contract_type_enum() -> None:
    schema = contracts.schema(None, "task")
    assert set(LABELS_BY_TYPE) == set(schema["properties"]["type"]["enum"])


def test_u06_label_creation_is_idempotent() -> None:
    fake = _fake()
    fake.repo(TARGET).add_label("upstream.port")
    writer = _writer(fake)
    task = _task()

    assert writer.ensure_labels(task, target=TARGET) == ()
    assert writer.ensure_labels(task, target=TARGET) == ()
    assert [label["name"] for label in fake.repo(TARGET).labels] == ["upstream.port"]
    assert _post_label_count(fake) == 0

    writer.write(task, target=TARGET)
    assert [label["name"] for label in fake.repo(TARGET).labels] == ["upstream.port"]
    assert _post_issue_count(fake) == 1


def test_u06_concurrent_label_already_exists_is_not_a_failure() -> None:
    """A label created between the list and the POST is a reuse, never a failed write."""
    fake = _fake()
    fake.route("GET", "/repos/{owner}/{repo}/labels", lambda _request: (200, []))
    fake.route(
        "POST",
        "/repos/{owner}/{repo}/labels",
        lambda _request: (
            422,
            {
                "message": "Validation Failed",
                "errors": [{"resource": "Label", "code": "already_exists", "field": "name"}],
            },
        ),
    )

    record = _writer(fake).write(_task(), target=TARGET)

    assert record.created
    assert fake.repo(TARGET).issues[0]["labels"] == [{"name": "upstream.port"}]


def test_u06_label_failure_never_creates_an_issue_or_advances_the_cursor(ledgers: Any) -> None:
    fake = _fake()
    fake.route("POST", "/repos/{owner}/{repo}/labels", lambda _request: (500, {"message": "boom"}))
    ledger = ledgers()
    writer = _writer(fake)
    task = _task()

    with pytest.raises(BlockedError):
        _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert fake.repo(TARGET).issues == []
    assert _post_issue_count(fake) == 0, "labels must succeed before the issue is created"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None
    assert ledger.get_intent(task["task_id"]).state == "abandoned"


# --------------------------------------------------------------------------
# no leakage
# --------------------------------------------------------------------------
def test_u06_created_body_never_leaks_the_token_or_upstream_content() -> None:
    fake = _fake()
    fake.repo(UPSTREAM).add_file("src/internal_module.py", "INTERNAL-UPSTREAM-CONTENT")
    writer = _writer(fake)
    task = _task()

    record = writer.write(task, target=TARGET)
    body = fake.repo(TARGET).issues[0]["body"]

    assert TOKEN not in body
    assert TOKEN not in json.dumps(record.to_dict())
    assert "INTERNAL-UPSTREAM-CONTENT" not in body, "the writer never copies file contents"
    assert "Authorization" not in body
    urls = re.findall(r"https?://[^\s)\"']+", body)
    assert urls, "the display summary carries the derived event link"
    assert all(url.startswith("https://github.com/") for url in urls)
    assert all(UPSTREAM in url or TARGET in url for url in urls)


def test_u06_credential_shaped_payload_is_refused_before_any_write() -> None:
    fake = _fake()
    task = _task()
    secret_like = "gh" + "p_" + "A" * 24
    task["title"] = f"leaked value {secret_like}"

    with pytest.raises(PolicyError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert secret_like not in str(caught.value), "error text must not echo the credential"
    assert fake.requests == []
    assert fake.repo(TARGET).issues == []


def test_u06_private_upstream_url_never_reaches_a_body() -> None:
    fake = _fake(target_visibility="public", upstream_visibility="private")

    with pytest.raises(PolicyError):
        _writer(fake).write(_task(), target=TARGET)

    assert fake.repo(TARGET).issues == [], "a private upstream url must never be rendered"


# --------------------------------------------------------------------------
# no authorization side effects
# --------------------------------------------------------------------------
def test_u06_creation_does_not_authorize_execution() -> None:
    fake = _fake()
    record = _writer(fake).write(_task(), target=TARGET)
    issue = fake.repo(TARGET).issues[0]

    assert record.created
    assert issue["state"] == "open"
    assert issue.get("closed_at") is None
    labels = [label["name"] for label in issue["labels"]]
    assert labels == ["upstream.port"]
    for forbidden in ("approved", "ready", "ready-to-execute", "claimed", "in-progress", "merge"):
        assert forbidden not in labels
    assert "assignees" not in issue
    assert "assignee" not in issue
    # Only label creation and issue creation were written: nothing was closed,
    # assigned, commented on or labelled as approved.
    assert _issue_writes(fake) == [
        ("POST", f"/repos/{TARGET}/labels"),
        ("POST", f"/repos/{TARGET}/issues"),
    ]
    body = issue["body"]
    assert "display only" in body
    assert "approved" not in body.lower()
    assert "ready-to-execute" not in body


# --------------------------------------------------------------------------
# the scan record
# --------------------------------------------------------------------------
def test_u06_write_record_is_verifiable_and_ledger_compatible(ledgers: Any) -> None:
    fake = _fake()
    clock = Clock()
    writer = _writer(fake, clock=clock)
    task = _task()

    record = writer.write(
        task,
        target=TARGET,
        event_id="commit-range:range",
        upstream_sha=SHA_B,
    )

    issue = fake.repo(TARGET).issues[0]
    assert isinstance(record, WriteRecord)
    assert record.task_id == task["task_id"]
    assert record.event_id == "commit-range:range"
    assert record.target_repo == TARGET
    assert record.upstream_repo == UPSTREAM
    assert record.upstream_sha == SHA_B
    assert record.issue_number == issue["number"]
    assert record.issue_url == issue["html_url"]
    assert record.body_digest == digest_text(issue["body"])
    assert record.created is True and record.adopted is False
    assert record.labels == ("upstream.port",)
    assert record.written_at == "2023-11-14T22:13:20.000000Z"
    assert record.upstream_visibility == "public" and record.target_visibility == "public"
    assert TOKEN not in json.dumps(record.to_dict())
    assert "body" not in record.to_dict()

    evidence = record.evidence()
    validate_evidence(evidence)  # only the shaped vocabulary may appear
    assert set(evidence) <= set(EVIDENCE_KINDS)
    assert "summary" not in evidence, "U05 review F3 removed every free-text evidence key"
    assert evidence["event_id"] == "commit-range:range"
    assert evidence["issue_number"] == issue["number"]
    assert evidence["issue_url"] == issue["html_url"]
    assert evidence["references"] == [issue["html_url"]]
    assert evidence["commit_sha"] == SHA_B
    assert evidence["verified_at"] == record.written_at
    assert record.body_digest not in json.dumps(evidence), "the digest is not smuggled into evidence"

    # A driver run writes exactly one disposition carrying that evidence.  The body
    # digest is durable on the intent (the ledger's own field), not in the evidence.
    ledger = ledgers()
    driver = _driver(ledger, writer)
    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
    driver.intent(planned)
    snapshot = writer.find_task_issue(task["task_id"])
    assert snapshot is not None
    proven = driver.verify(planned, snapshot)
    assert proven.body_digest == record.body_digest == digest_text(issue["body"])
    driver.commit_cursor(planned)
    driver.record(planned, evidence=record.evidence())
    stored = ledger.find_task(task["task_id"])
    assert stored is not None
    assert ledger.list_records(UPSTREAM) == [stored]
    assert set(stored.evidence) <= set(EVIDENCE_KINDS)
    validate_evidence(stored.evidence)
    assert stored.evidence["issue_number"] == issue["number"]
    assert stored.evidence["issue_url"] == issue["html_url"]
    assert stored.evidence["references"] == [issue["html_url"]]
    assert stored.evidence["commit_sha"] == SHA_B
    assert stored.evidence["verified_at"] == record.written_at
    assert "summary" not in stored.evidence


def test_u06_write_record_evidence_is_accepted_by_the_remote_ledger() -> None:
    """Integration: the shaped projection survives the remote publish policy.

    The remote ledger stores one JSON document on the public ``upstream-state`` ref and
    refuses free text (U05 review F3).  A ``WriteRecord.evidence()`` that carried prose
    would fail at ``record_disposition`` and be a real defect in this writer; this test
    drives the real ``RemoteLedger`` over the in-memory GitHub fake, publishes the
    evidence, reads the document back and re-checks its policy.
    """
    fake = _fake()
    client = _client(fake)
    ledger = RemoteLedger(client, TARGET, clock=Clock(), sleep=lambda _delay: None)
    try:
        writer = IssueWriter(
            _config(),
            client,
            search_attempts=2,
            retry_delay=0.0,
            sleep=lambda _delay: None,
            clock=Clock(),
        )
        driver = _driver(ledger, writer)
        task = _task()
        planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
        driver.intent(planned)
        snapshot = driver.create(planned)
        proven = driver.verify(planned, snapshot)
        driver.commit_cursor(planned)
        written = writer.record_for(task["task_id"])
        assert written is not None, "the create path must expose its scan record"
        assert proven.body_digest == written.body_digest
        evidence = written.evidence()
        validate_evidence(evidence)
        driver.record(planned, evidence=evidence)

        stored = ledger.find_task(task["task_id"])
        assert stored is not None
        assert stored.evidence["issue_url"] == fake.repo(TARGET).issues[0]["html_url"]
        assert stored.evidence["verified_at"] == written.written_at
        assert set(stored.evidence) <= set(EVIDENCE_KINDS)
        validate_evidence(stored.evidence)

        document = json.loads(fake.repo(TARGET).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8"))
        assert_public_document(document)
        published = document["records"][task["task_id"]]["evidence"]
        assert published["issue_url"] == written.issue_url
        assert published["verified_at"] == written.written_at
        assert "summary" not in published
    finally:
        ledger.close()


# --------------------------------------------------------------------------
# read_issue (ScanBackend)
# --------------------------------------------------------------------------
def test_u06_read_issue_returns_the_snapshot_and_skips_pull_requests() -> None:
    fake = _fake()
    writer = _writer(fake)
    task = _task()
    issue = fake.repo(TARGET).add_issue(title=task["title"], body=render_issue_body(task))
    pr = fake.repo(TARGET).add_issue(title="a PR", body="", pull_request=True)

    snapshot = writer.read_issue(issue["number"])
    assert snapshot is not None
    assert snapshot.number == issue["number"]
    assert snapshot.state == "open"
    assert snapshot.url == issue["html_url"]
    assert writer.read_issue(9999) is None
    assert writer.read_issue(pr["number"]) is None, "a PR is not an issue snapshot"
    with pytest.raises(ContractError):
        writer.read_issue(0)


# --------------------------------------------------------------------------
# U06-F1: identity comes only from the envelope; prose is inert
# --------------------------------------------------------------------------
def test_u06_prose_citation_of_another_task_id_never_blocks(ledgers: Any) -> None:
    """A legitimate cross-reference must not stall the referenced task's stream.

    Issue A carries a *valid* envelope for A and quotes B's task id in display prose
    (the renderer puts the display summary outside the markers).  B and C must still be
    created and the cursor must keep advancing - the pre-fix implementation raised
    ``BlockedError`` for B forever, left the intent pending (not even resolvable) and
    never reached C.
    """
    fake = _fake()
    task_a = _task(event_id="release:7", to_sha=None, title="Follow-up work")
    task_b = _task(event_id="release:8", to_sha=None, title="Second task")
    task_c = _task(event_id="release:9", to_sha=None, title="Third task")
    citing_body = (
        render_issue_body(task_a)
        + f"\n\nCross-reference: follow up with `{task_b['task_id']}` in another issue.\n"
    )
    fake.repo(TARGET).add_issue(title=task_a["title"], body=citing_body)
    ledger = ledgers()
    writer = _writer(fake)

    found_a = writer.find_task_issue(task_a["task_id"])
    assert found_a is not None and found_a.number == 1, "A's own envelope still matches"

    outcome = _driver(ledger, writer).run(UPSTREAM, REF, "releases", [_event(task_b), _event(task_c)])

    assert outcome.created == (task_b["task_id"], task_c["task_id"])
    assert len(fake.repo(TARGET).issues) == 3
    cursor = ledger.get_cursor(UPSTREAM, REF, "releases")
    assert cursor is not None and cursor.position == 2, "the scan kept making progress"
    assert ledger.get_intent(task_b["task_id"]).state == "verified"
    assert ledger.get_intent(task_c["task_id"]).state == "verified"
    assert ledger.blocked_intents(UPSTREAM) == []


def test_u06_plain_resolve_restores_creating_and_never_creates(ledgers: Any) -> None:
    """U05R2-F1: a default resolve must not turn "attempted" into "create again"."""
    fake = _fake()
    failures = {"remaining": 1}
    response = (500, {"message": "Server Error"})

    def handler(request: Any) -> tuple[int, dict[str, Any]]:
        if failures["remaining"]:
            failures["remaining"] -= 1
            return response
        return _create_like_github(fake, request)

    _install_issue_create(fake, handler)
    task = _task()
    ledger = ledgers()
    with pytest.raises(BlockedError):
        _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])

    resolved = ledger.resolve_block(
        task["task_id"],
        operator="u06-operator",
        note="repaired the transient fault; re-read the remote state",
    )
    assert resolved.state == "creating", "no issue number is known, so creating is the honest state"

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])
    assert caught.value.reason == "create-outcome-unknown"
    assert _post_issue_count(fake) == 1, "the default resolve path never re-POSTs"
    assert fake.repo(TARGET).issues == []
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None


# --------------------------------------------------------------------------
# U06R2-F1: malformed / duplicated envelopes are ambiguous, never "absent"
# --------------------------------------------------------------------------
def _broken_envelope_body(task: dict[str, Any]) -> str:
    return f'{ENVELOPE_MARKER}\n```json\n{{"task_id": "{task["task_id"]}"}}\n```\n{ENVELOPE_END_MARKER}\n'


def _damaged_envelopes(task: dict[str, Any]) -> dict[str, str]:
    """The duplicate-prone shapes: multi-marker edits plus truncated marker pairs."""
    valid = render_issue_body(task)
    return {
        "two-valid-envelopes": f"{valid}\n\n{valid}",
        "broken-plus-valid": f"{_broken_envelope_body(task)}\n\n{valid}",
        "valid-plus-trailing-start": f"{valid}\n\n{ENVELOPE_MARKER}\n",
        "end-before-start-around-id": (
            f"{ENVELOPE_END_MARKER}\n\nstray reference to {task['task_id']}\n\n{ENVELOPE_MARKER}\n"
        ),
        "two-starts-one-end": f"{ENVELOPE_MARKER}\n{_broken_envelope_body(task)}",
        "start-marker-only": f"{ENVELOPE_MARKER}\n\nreference to {task['task_id']}\n",
        "end-marker-only": f"{task['task_id']}\n\n{ENVELOPE_END_MARKER}\n",
    }


@pytest.mark.parametrize(
    "shape",
    [
        "two-valid-envelopes",
        "broken-plus-valid",
        "valid-plus-trailing-start",
        "end-before-start-around-id",
        "two-starts-one-end",
        "start-marker-only",
        "end-marker-only",
    ],
)
def test_u06_damaged_envelopes_block_instead_of_creating_a_duplicate(ledgers: Any, shape: str) -> None:
    """Every multi-marker shape that carries the id must block, not be read as absent."""
    fake = _fake()
    task = _task(event_id="release:31", to_sha=None)
    fake.repo(TARGET).add_issue(title="damaged body", body=_damaged_envelopes(task)[shape])
    ledger = ledgers()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, _writer(fake)).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert caught.value.task_id == task["task_id"]
    assert _post_issue_count(fake) == 0, "a damaged envelope must never become a second issue"
    assert len(fake.repo(TARGET).issues) == 1
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None


# --------------------------------------------------------------------------
# U06R2-F2: own ids are legitimate display text; foreign ids are neutralised
# --------------------------------------------------------------------------
def test_u06_own_task_id_in_display_text_is_accepted() -> None:
    """A task repeating its own id in a title/requirements is normal, not a violation."""
    fake = _fake()
    writer = _writer(fake)
    task = _task(event_id="release:20", to_sha=None)
    own = task["task_id"]
    task["title"] = f"Follow-up on {own}"
    task["requirements"] = [f"Keep {own} consistent with the tracker"]
    task["acceptance"] = [f"Confirm {own} is done"]

    record = writer.write(task, target=TARGET)

    assert record.created
    body = fake.repo(TARGET).issues[0]["body"]
    assert f"Follow-up on {own}" in body, "the title keeps the own id verbatim"
    assert f"Keep {own} consistent with the tracker" in body, "requirements keep it verbatim"
    assert f"Confirm {own} is done" in body, "acceptance keeps it verbatim"
    assert f"task- {own[len('task-') : -1]}" not in body, "the own id is never neutralised"
    assert writer.write(task, target=TARGET).adopted, "the payload still round-trips for dedup"


def _neutralised_form(token: str) -> str:
    """The neutralised spelling the writer must produce for a foreign token."""
    return "task- " + token[len("task-") : -1]


@pytest.mark.parametrize("field", ["title", "requirements", "acceptance"])
def test_u06_foreign_task_id_in_display_text_is_neutralised_and_creates(ledgers: Any, field: str) -> None:
    """Untrusted display text must not refuse the event, nor poison the other task.

    Parametrized over every free-form display field the neutralisation claims to
    cover, so a mutant that skips one field is caught (U06R3-F1).
    """
    fake = _fake()
    other = _task(event_id="release:21", to_sha=None)
    foreign = other["task_id"]
    neutralised = _neutralised_form(foreign)
    task = _task(event_id="release:22", to_sha=None, title="Plain display title")
    if field == "title":
        task["title"] = f"See {foreign} for context"
    elif field == "requirements":
        task["requirements"] = [f"Keep in sync with {foreign}", "second requirement"]
    else:
        task["acceptance"] = [f"Confirm against {foreign}", "second acceptance"]
    expected_title = f"See {neutralised} for context" if field == "title" else task["title"]
    ledger = ledgers()
    writer = _writer(fake)

    outcome = _driver(ledger, writer).run(UPSTREAM, REF, "releases", [_event(task)])

    assert outcome.created == (task["task_id"],), "the stream must proceed"
    assert _post_issue_count(fake) == 1
    issue = fake.repo(TARGET).issues[0]
    body = issue["body"]
    assert foreign not in body, f"a foreign id in {field} must not survive verbatim"
    assert neutralised in body, f"the {field} token is neutralised, not dropped"
    assert len(neutralised) == len(foreign), "the replacement keeps the string length stable"
    assert set(TASK_ID_TOKEN_RE.findall(body)) == {task["task_id"]}
    envelope = parse_issue_body(body)
    if field == "title":
        assert envelope["title"] == expected_title
    elif field == "requirements":
        assert envelope["requirements"][0] == f"Keep in sync with {neutralised}"
    else:
        assert envelope["acceptance"][0] == f"Confirm against {neutralised}"
    assert issue["title"] == expected_title, "the GitHub issue title carries the neutralised text"
    cursor = ledger.get_cursor(UPSTREAM, REF, "releases")
    assert cursor is not None and cursor.position == 1
    assert ledger.blocked_intents(UPSTREAM) == []
    again = _driver(ledger, writer).run(UPSTREAM, REF, "releases", [_event(task)])
    assert again.skipped == (task["task_id"],), "and there is no permanent block"


def test_u06_two_foreign_task_ids_in_one_title_are_both_neutralised(ledgers: Any) -> None:
    """Every foreign token in a string is neutralised, not just the first one."""
    fake = _fake()
    first = _task(event_id="release:23", to_sha=None)["task_id"]
    second = _task(event_id="release:24", to_sha=None)["task_id"]
    neutralised_first = _neutralised_form(first)
    neutralised_second = _neutralised_form(second)
    task = _task(event_id="release:25", to_sha=None, title=f"Between {first} and {second}")
    expected_title = f"Between {neutralised_first} and {neutralised_second}"
    ledger = ledgers()
    writer = _writer(fake)

    outcome = _driver(ledger, writer).run(UPSTREAM, REF, "releases", [_event(task)])

    assert outcome.created == (task["task_id"],)
    issue = fake.repo(TARGET).issues[0]
    body = issue["body"]
    assert first not in body and second not in body, "no foreign id survives verbatim"
    assert neutralised_first in body and neutralised_second in body, "both are neutralised"
    assert len(neutralised_first) == len(first) and len(neutralised_second) == len(second)
    assert set(TASK_ID_TOKEN_RE.findall(body)) == {task["task_id"]}
    assert parse_issue_body(body)["title"] == expected_title
    assert issue["title"] == expected_title
    cursor = ledger.get_cursor(UPSTREAM, REF, "releases")
    assert cursor is not None and cursor.position == 1
    assert ledger.blocked_intents(UPSTREAM) == []


# --------------------------------------------------------------------------
# U06-F2: the configured upstream allowlist is enforced
# --------------------------------------------------------------------------
def test_u06_non_allowlisted_upstream_is_refused_before_any_client_call() -> None:
    fake = _fake()
    task = _task(upstream="Other/Public", event_id="release:11", to_sha=None)

    with pytest.raises(PolicyError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert "configured upstreams" in str(caught.value)
    assert "Example/Upstream" in str(caught.value)
    assert fake.requests == [], "an unconfigured upstream must never reach the API"
    assert fake.repo(TARGET).issues == []


def test_u06_upstream_allowlist_is_case_insensitive_against_canonical_full_name() -> None:
    fake = _fake()
    task = _task(event_id="release:12", to_sha=None)

    record = _writer(fake, config=_config(upstream="example/upstream")).write(task, target=TARGET)

    assert record.created
    assert record.upstream_repo == UPSTREAM, "the payload must use the API's canonical name"


# --------------------------------------------------------------------------
# U06-F3: the display link is derived, never caller-supplied
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "compare_url",
    [
        f"https://github.com/SecretOrg/SecretRepo/compare/{SHA_A}...{SHA_B}",
        f"https://github.com/{UPSTREAM}/compare/{SHA_A}...{'c' * 40}",
        f"http://github.com/{UPSTREAM}/compare/{SHA_A}...{SHA_B}",
        f"https://github.com/{UPSTREAM}/compare/{SHA_A}...{SHA_B}?x=1",
    ],
)
def test_u06_foreign_compare_url_is_refused_before_any_write(compare_url: str) -> None:
    fake = _fake()
    task = _task()
    task["upstream"] = dict(task["upstream"], compare_url=compare_url)

    with pytest.raises(ContractError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert "derived GitHub link" in str(caught.value)
    assert "SecretOrg" not in str(caught.value), "error text must not echo the foreign path"
    assert fake.requests == [], "the link is validated before rendering or fetching"
    assert fake.repo(TARGET).issues == []


# --------------------------------------------------------------------------
# U06-F4: the event id must be publishable in the scan record
# --------------------------------------------------------------------------
def test_u06_event_id_that_the_ledger_would_reject_is_refused_up_front() -> None:
    fake = _fake()
    task = _task(event_id="release:5", to_sha=None)
    # The schema only says "string <= 256"; the ledger refuses whitespace.  Recompute
    # the identity so the contract check passes and only the event-id policy can fire.
    task["upstream"] = dict(task["upstream"], event_id="release:5 bad")
    task["task_id"] = compute_task_id(
        source="upstream-sync",
        target_repo=TARGET,
        upstream_repo=UPSTREAM,
        ref=REF,
        from_sha=None,
        to_sha=task["upstream"]["to_sha"],
        event_kind="release",
        event_key="5 bad",
    )

    with pytest.raises(ContractError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert "must not contain whitespace" in str(caught.value)
    assert fake.requests == []
    assert fake.repo(TARGET).issues == []


# --------------------------------------------------------------------------
# U06-F5: mutation-pinning tests for the surviving branches
# --------------------------------------------------------------------------
def _malformed_201(fake: FakeGitHub, payload: dict[str, Any]) -> None:
    def handler(_request: Any) -> tuple[int, dict[str, Any]]:
        return 201, payload

    _install_issue_create(fake, handler)


def test_u06_malformed_created_issue_number_blocks(ledgers: Any) -> None:
    """A 201 whose number cannot be an issue number must block, not invent an issue."""
    fake = _fake()
    task = _task()
    # The echoed body is valid (so the echo check cannot be the one that fires); only
    # the issue number is unusable, which isolates the number check.
    _malformed_201(
        fake,
        {
            "number": 0,
            "title": task["title"],
            "state": "open",
            "body": render_issue_body(task),
        },
    )
    ledger = ledgers()
    writer = _writer(fake)

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, writer).run(UPSTREAM, REF, STREAM, [_event(task)])

    assert caught.value.reason == "create-failed"
    assert _post_issue_count(fake) == 1, "a malformed 201 is never retried"
    assert ledger.get_cursor(UPSTREAM, REF, STREAM) is None
    assert ledger.get_intent(task["task_id"]).state == "abandoned"
    assert fake.repo(TARGET).issues == []
    assert writer.record_for(task["task_id"]) is None


def test_u06_created_issue_echo_without_the_task_id_is_refused(ledgers: Any) -> None:
    """The API echo is checked: a response body that lost the id is not trusted."""
    fake = _fake()
    task = _task()

    def handler(request: Any) -> tuple[int, dict[str, Any]]:
        created = _create_like_github(fake, request)[1]
        return 201, {**created, "body": "a body without the task id"}

    _install_issue_create(fake, handler)
    ledger = ledgers()
    writer = _writer(fake)
    driver = _driver(ledger, writer)
    planned = driver.plan(UPSTREAM, REF, STREAM, [_event(task)]).events[0]
    driver.intent(planned)

    with pytest.raises(NetworkError) as caught:
        writer.create_task_issue(planned)

    assert "lost the task id" in str(caught.value)
    assert writer.record_for(task["task_id"]) is None
    # The issue does exist server-side, so the rescan adopts it instead of duplicating.
    adopted = writer.write(task, target=TARGET)
    assert adopted.adopted and adopted.issue_number == 1
    assert _post_issue_count(fake) == 1


def test_u06_same_task_id_with_different_content_blocks() -> None:
    """PROTOCOL §幂等键: identical id + different content is BLOCKED, never adopted."""
    fake = _fake()
    task = _task(title="Original display title")
    variant = dict(task, title="A different display title")
    assert variant["task_id"] == task["task_id"]
    _seed_marker(fake, variant, title="Previously created with other content")

    with pytest.raises(BlockedError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert "different content" in str(caught.value)
    assert _post_issue_count(fake) == 0
    assert len(fake.repo(TARGET).issues) == 1


@pytest.mark.parametrize("role", ["upstream", "target"])
def test_u06_api_full_name_must_be_canonical(role: str) -> None:
    """A non-canonical full_name from the API is a policy refusal, not a silent write."""
    fake = _fake()
    task = _task()
    if role == "upstream":
        fake.repo(UPSTREAM).full_name = "example/upstream"
    else:
        fake.repo(TARGET).full_name = "example/camera"

    with pytest.raises(PolicyError) as caught:
        _writer(fake).write(task, target=TARGET)

    assert "canonical full_name" in str(caught.value)
    assert _issue_writes(fake) == []
    assert fake.repo(TARGET).issues == []

"""Crash-recovery and fault-injection tests for the scan protocol (task U05).

Every test here runs against **both** backends (``local`` SQLite and ``remote`` CAS document)
because the ordering invariant and its recovery table must hold identically in both modes
(``DESIGN.md`` §状态与幂等: local/cloud mode 二选一, same protocol).

The kill points are injected at the ledger boundary — one per durable step — so the tests can
prove the exact next-run behaviour rather than a general "it seems to recover":

``intent`` -> ``create`` -> ``verify`` -> ``commit_cursor`` -> ``record``

For each kill point the assertions are the same four properties:
no duplicate issue, no cursor advance past an unconfirmed event, no silent skip, and a durable
``BLOCKED`` exactly where the state is genuinely ambiguous.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync.errors import ContractError, StateError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF, GitHubClient
from upstream_sync.ledger import (
    BlockedError,
    Cursor,
    EventPlan,
    ExecutorModeError,
    IssueSnapshot,
    LeaseConflictError,
    LocalLedger,
    RemoteLedger,
    ScanDriver,
)

TOKEN = "{{SECRET_u05}}"
STATE_REPO = "Owner/Target"
REPO = "Owner/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
TASK = "task-" + "d" * 64
TASK_B = "task-" + "e" * 64
SHA_1 = "1" * 40
SHA_2 = "2" * 40
EVENTS = (EventPlan(event_id="commit-range:a..b", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),)
BACKENDS = ("local", "remote")


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class InjectedCrash(RuntimeError):
    """Simulated process death (raised *after* the durable effect where intended)."""


class CrashInjector:
    """Ledger proxy that raises at one named step, modelling "the process died here"."""

    MUTATORS = (
        "begin_intent",
        "mark_intent_creating",
        "mark_intent_created",
        "mark_intent_verified",
        "abandon_intent",
        "put_cursor",
        "record_disposition",
    )

    def __init__(self, ledger: Any, *, before: str | None = None, after: str | None = None) -> None:
        self._ledger = ledger
        self._before = before
        self._after = after
        for name in self.MUTATORS:
            setattr(self, name, self._wrap(name))

    def _wrap(self, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if self._before == name:
                raise InjectedCrash(f"crash before {name}")
            result = getattr(self._ledger, name)(*args, **kwargs)
            if self._after == name:
                raise InjectedCrash(f"crash after {name}")
            return result

        return call

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ledger, name)


class FakeBackend:
    """In-memory issue tracker implementing :class:`~upstream_sync.ledger.ScanBackend`."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.next_number = 1
        self.create_calls = 0
        self.find_calls = 0
        self.read_calls = 0
        self.create_raises = False  # create, then raise: a lost create response
        self.create_fails = False  # raise without creating anything
        self.return_body = True  # does the create response include the body?
        self.body_without_task_id = False
        self.read_lag = 0  # reads that report "not visible yet"
        self.lookup_lag = 0  # marker searches that report "absent yet"

    # -- helpers ---------------------------------------------------------
    def seed(self, body: str, *, state: str = "open") -> int:
        number = self.next_number
        self.next_number += 1
        self.issues[number] = {
            "body": body,
            "state": state,
            "url": f"https://github.com/{STATE_REPO}/issues/{number}",
        }
        return number

    def snapshot(self, number: int) -> IssueSnapshot | None:
        issue = self.issues.get(number)
        if issue is None:
            return None
        return IssueSnapshot(number=number, body=issue["body"], state=issue["state"], url=issue["url"])

    # -- ScanBackend -----------------------------------------------------
    def find_task_issue(self, task_id: str) -> IssueSnapshot | None:
        self.find_calls += 1
        if self.lookup_lag > 0:
            self.lookup_lag -= 1
            return None
        for number in sorted(self.issues):
            if task_id in self.issues[number]["body"]:
                return self.snapshot(number)
        return None

    def create_task_issue(self, event: Any) -> Any:
        from upstream_sync.ledger import CreatedIssue

        self.create_calls += 1
        if self.create_fails:
            raise RuntimeError("network died before the request was sent")
        body = (
            f"<!-- issue-task:v1 -->\n{event.task_id}\n<!-- /issue-task -->"
            if not self.body_without_task_id
            else "<!-- issue-task:v1 -->\nwrong body\n"
        )
        number = self.seed(body)
        if self.create_raises:
            raise RuntimeError("connection reset after the issue was created")
        return CreatedIssue(
            number=number,
            url=self.issues[number]["url"],
            body=body if self.return_body else None,
        )

    def read_issue(self, number: int) -> IssueSnapshot | None:
        self.read_calls += 1
        if self.read_lag > 0:
            self.read_lag -= 1
            return None
        return self.snapshot(number)


class Workspace:
    """One ledger store (SQLite file or fake GitHub state ref) that can be crashed and reopened."""

    def __init__(self, backend: str, tmp_path: Path) -> None:
        self.backend = backend
        self.tmp_path = tmp_path
        self.clock = FakeClock()
        self.fake: FakeGitHub | None = None
        self.client: GitHubClient | None = None
        if backend == "remote":
            self.fake = FakeGitHub()
            self.fake.add_repo(STATE_REPO)
            self.client = GitHubClient(TOKEN, transport=FakeTransport(self.fake), sleep=lambda _delay: None)
        self.ledger: Any = None

    def _create(self) -> Any:
        if self.backend == "local":
            return LocalLedger(self.tmp_path / "state.sqlite", clock=self.clock)
        assert self.client is not None
        return RemoteLedger(self.client, STATE_REPO, clock=self.clock, sleep=lambda _delay: None)

    def open(self) -> Any:
        """(Re)open the store: closes any previous handle, exactly like a restarted process."""
        self.close()
        self.ledger = self._create()
        return self.ledger

    @property
    def current(self) -> Any:
        """The ledger handle currently attached to this store."""
        if self.ledger is None:
            return self.open()
        return self.ledger

    def open_peer(self) -> Any:
        """A second writer handle on the same store.

        For SQLite that is the same connection object: the single-writer guarantee *between
        processes* is enforced by the OS lock and tested in ``test_ledger_local.py``.  For the
        remote ledger it is a genuinely independent instance, so the CAS race is real.
        """
        if self.backend == "local":
            return self.current
        return self._create()

    def close(self) -> None:
        if self.ledger is not None:
            self.ledger.close()
            self.ledger = None

    def document(self) -> dict[str, Any] | None:
        if self.fake is None:
            return None
        entry = self.fake.repo(STATE_REPO).files.get(STATE_REF, {}).get(STATE_LEDGER_PATH)
        return None if entry is None else json.loads(entry.content.decode("utf-8"))


@pytest.fixture
def workspace(tmp_path: Path):
    created: list[Workspace] = []

    def factory(backend: str) -> Workspace:
        space = Workspace(backend, tmp_path)
        created.append(space)
        return space

    yield factory
    for space in created:
        space.close()


def _driver(ledger: Any, backend: FakeBackend, **options: Any) -> ScanDriver:
    options.setdefault("verify_attempts", 2)
    options.setdefault("lookup_attempts", 2)
    return ScanDriver(ledger, backend, owner="u05-runner", retry_delay=0.0, sleep=lambda _d: None, **options)


# --------------------------------------------------------------------------
# the kill table
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class KillPoint:
    name: str
    before: str | None
    after: str | None
    second_run: str  # "created" | "adopted" | "skipped" | "blocked"
    creates_when_injected: int
    cursor_after_recovery: int | None
    record_after_recovery: bool


KILL_POINTS: tuple[KillPoint, ...] = (
    KillPoint("intent-before", "begin_intent", None, "created", 0, 1, True),
    KillPoint("intent-after", None, "begin_intent", "created", 0, 1, True),
    KillPoint("creating-before", "mark_intent_creating", None, "created", 0, 1, True),
    KillPoint("creating-after", None, "mark_intent_creating", "blocked", 0, None, False),
    KillPoint("created-before", "mark_intent_created", None, "adopted", 1, 1, True),
    KillPoint("created-after", None, "mark_intent_created", "adopted", 1, 1, True),
    KillPoint("verified-before", "mark_intent_verified", None, "adopted", 1, 1, True),
    KillPoint("verified-after", None, "mark_intent_verified", "adopted", 1, 1, True),
    KillPoint("cursor-before", "put_cursor", None, "adopted", 1, 1, True),
    KillPoint("cursor-after", None, "put_cursor", "skipped", 1, 1, True),
    KillPoint("record-before", "record_disposition", None, "skipped", 1, 1, True),
    KillPoint("record-after", None, "record_disposition", "skipped", 1, 1, True),
)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("point", KILL_POINTS, ids=[item.name for item in KILL_POINTS])
def test_u05_kill_at_every_stage_recovers_without_duplicates(
    workspace: Any, backend: str, point: KillPoint
) -> None:
    space = workspace(backend)
    tracker = FakeBackend()

    crashing = _driver(CrashInjector(space.open(), before=point.before, after=point.after), tracker)
    # A crash injected *inside* the create step is indistinguishable, from the driver's point of
    # view, from a lost create response: it fails closed with BLOCKED in the same run.
    with pytest.raises((InjectedCrash, BlockedError)):
        crashing.run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == point.creates_when_injected

    ledger = space.open()  # reopen: this is the recovery run
    recovered = _driver(ledger, tracker)
    if point.second_run == "blocked":
        with pytest.raises(BlockedError) as caught:
            recovered.run(REPO, REF, STREAM, EVENTS)
        assert caught.value.task_id == TASK
        assert ledger.get_intent(TASK).state == "abandoned"
        assert ledger.blocked_intents(REPO) != []
        # A second recovery attempt must not retry: BLOCKED is terminal until a human resolves
        # it, and it must never create a duplicate.
        with pytest.raises(BlockedError):
            recovered.run(REPO, REF, STREAM, EVENTS)
        assert tracker.create_calls == point.creates_when_injected
        assert tracker.create_calls <= 1
    else:
        outcome = recovered.run(REPO, REF, STREAM, EVENTS)
        if point.second_run == "created":
            assert outcome.created == (TASK,)
        elif point.second_run == "adopted":
            assert outcome.adopted == (TASK,)
            assert outcome.created == ()
        else:
            assert outcome.skipped == (TASK,)
            assert outcome.created == () and outcome.adopted == ()

    assert tracker.create_calls <= 1, "a kill point must never cause a duplicate issue"
    cursor = ledger.get_cursor(REPO, REF, STREAM)
    if point.cursor_after_recovery is None:
        assert cursor is None
    else:
        assert cursor is not None
        assert cursor.position == point.cursor_after_recovery
        assert cursor.sha == SHA_1
    record = ledger.find_task(TASK)
    if point.record_after_recovery:
        assert record is not None
        assert record.disposition == "deferred"
        assert record.evidence["event_id"] == "commit-range:a..b"
        assert ledger.pending_intents(REPO) == []
    else:
        assert record is None
        # The intent is terminal BLOCKED, so it is no longer "pending work" but it is still
        # visible and still holds the stream back.
        assert ledger.pending_intents(REPO) == []
        assert [item.task_id for item in ledger.blocked_intents(REPO)] == [TASK]


# --------------------------------------------------------------------------
# lost create response
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_lost_create_response_adopts_the_existing_marker(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.create_raises = True  # the issue is created, the response is lost
    ledger = space.open()

    outcome = _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)

    assert tracker.create_calls == 1, "the lost response must never trigger a second create"
    assert outcome.created == (TASK,)
    assert len(tracker.issues) == 1
    assert ledger.get_intent(TASK).state == "verified"
    assert ledger.get_cursor(REPO, REF, STREAM).position == 1
    assert ledger.find_task(TASK) is not None

    # And the next scan is a no-op.
    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 1
    assert outcome.skipped == (TASK,)


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_lost_create_response_without_marker_blocks(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.create_fails = True  # nothing was created and we cannot tell
    tracker.lookup_lag = 99  # the marker search never finds anything
    ledger = space.open()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)

    assert caught.value.task_id == TASK
    intent = ledger.get_intent(TASK)
    assert intent.state == "abandoned"
    assert "create call raised" in (intent.reason or "")
    assert tracker.create_calls == 1
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    # No retry loop: the next run refuses before touching the tracker.
    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 1


# --------------------------------------------------------------------------
# repeated scans
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_repeated_scan_without_upstream_change_is_a_noop(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    first = _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    cursor = ledger.get_cursor(REPO, REF, STREAM)
    revision = ledger.revision
    assert first.created == (TASK,)
    assert tracker.create_calls == 1

    for _ in range(3):
        again = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
        assert again.created == ()
        assert again.adopted == ()
        assert again.recorded == ()
        assert again.skipped == (TASK,)
        assert again.revision == revision
    assert tracker.create_calls == 1
    assert space.current.get_cursor(REPO, REF, STREAM) == cursor
    assert space.current.revision == revision
    if space.fake is not None:
        # A scan over unchanged upstream must not write a meaningless state commit.
        document = space.document()
        assert document is not None
        assert document["revision"] == revision


# --------------------------------------------------------------------------
# dedup against closed issues
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_closed_issue_counts_as_existing(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    number = tracker.seed(f"body with {TASK} inside", state="closed")
    ledger = space.open()

    outcome = _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)

    assert outcome.created == ()
    assert outcome.adopted == (TASK,)
    assert tracker.create_calls == 0, "a closed issue must never be duplicated"
    intent = ledger.get_intent(TASK)
    assert intent.state == "verified"
    assert intent.issue_number == number
    assert ledger.get_cursor(REPO, REF, STREAM).position == 1
    assert ledger.find_task(TASK) is not None


# --------------------------------------------------------------------------
# API eventual consistency
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verification_survives_a_lagging_read(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.return_body = False  # the create response carries no body: we must read back
    tracker.read_lag = 2  # the issue is not visible for two reads
    ledger = space.open()

    outcome = _driver(ledger, tracker, verify_attempts=4).run(REPO, REF, STREAM, EVENTS)

    assert tracker.create_calls == 1
    assert tracker.read_calls >= 3
    assert outcome.verified == (TASK,)
    assert ledger.get_cursor(REPO, REF, STREAM).position == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verification_gives_up_blocked_after_bounded_reads(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.return_body = False
    tracker.read_lag = 99  # never becomes visible within the bound
    ledger = space.open()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, tracker, verify_attempts=3).run(REPO, REF, STREAM, EVENTS)

    assert tracker.read_calls == 3, "read-back retries must be bounded"
    assert tracker.create_calls == 1
    assert "did not show the exact task_id" in (caught.value.reason or "")
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    assert ledger.get_intent(TASK).state == "abandoned"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verify_rejects_an_issue_without_the_exact_task_id(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.body_without_task_id = True
    ledger = space.open()

    with pytest.raises(BlockedError):
        _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 1
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    assert ledger.get_intent(TASK).state == "abandoned"


# --------------------------------------------------------------------------
# no silent skip
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_blocked_event_stops_the_stream_before_any_write(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="commit-range:a..b",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "one"},
        position=1,
    )
    ledger.abandon_intent(TASK, "ambiguous create outcome")
    revision = ledger.revision

    events = (
        EventPlan(event_id="commit-range:a..b", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
        EventPlan(event_id="commit-range:b..c", task_id=TASK_B, payload={"title": "two"}, cursor_sha=SHA_2),
    )
    with pytest.raises(BlockedError) as caught:
        _driver(ledger, tracker).run(REPO, REF, STREAM, events)

    assert caught.value.task_id == TASK
    assert ledger.revision == revision, "a refused scan must not write anything"
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    assert tracker.create_calls == 0
    assert ledger.get_intent(TASK_B) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_pending_event_missing_from_the_plan_cannot_be_skipped(workspace: Any, backend: str) -> None:
    """A caller that forgets an unconfirmed event gets an error, never a silent cursor jump."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="commit-range:a..b",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "forgotten event"},
        position=1,
    )
    other_event = EventPlan(
        event_id="release:9", task_id=TASK_B, payload={"title": "planned"}, cursor_sha=SHA_2
    )
    with pytest.raises(StateError):
        _driver(ledger, tracker).run(REPO, REF, STREAM, (other_event,))
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    # The planned event's issue exists and is verified, but the cursor refused to move past the
    # unconfirmed one: the next (correct) run will finish both without duplicating anything.
    assert tracker.create_calls == 1
    assert ledger.get_intent(TASK_B).state == "verified"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_cursor_cannot_skip_a_pending_event(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="commit-range:a..b",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "one"},
        position=1,
    )
    with pytest.raises(StateError):
        ledger.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_2, event_id="commit-range:b..c", position=2),
        )
    assert ledger.get_cursor(REPO, REF, STREAM) is None


# --------------------------------------------------------------------------
# two writers
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_two_writers_exactly_one_acquires(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    first = _driver(space.open(), tracker)

    with first.begin_scan(REPO) as lease:
        assert lease.took_over is False
        second = _driver(space.open_peer(), tracker)
        with pytest.raises(LeaseConflictError):
            second.begin_scan(REPO)
        assert tracker.create_calls == 0

    # After the winner released, the other driver can run.
    outcome = second.run(REPO, REF, STREAM, EVENTS)
    assert outcome.created == (TASK,)
    assert tracker.create_calls == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_lease_takeover_is_reported(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    first = _driver(ledger, tracker, lease_seconds=60)
    with first.begin_scan(REPO):
        space.clock.advance(120)
        second = _driver(ledger, tracker, lease_seconds=60)
        with second.begin_scan(REPO) as lease:
            assert lease.took_over is True


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_second_scan_scope_is_global(workspace: Any, backend: str) -> None:
    """One scan at a time even across different repositories."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    first = _driver(ledger, tracker)
    second = _driver(space.open_peer(), tracker)
    with first.begin_scan("Owner/Other"), pytest.raises(LeaseConflictError):
        second.begin_scan(REPO)


# --------------------------------------------------------------------------
# executor mode
# --------------------------------------------------------------------------
def test_u05_local_ledger_refuses_a_cloud_driver(workspace: Any) -> None:
    space = workspace("local")
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker, executor_mode="cloud")
    with pytest.raises(ExecutorModeError):
        driver.begin_scan(REPO)
    assert ledger.revision == 0
    assert tracker.create_calls == 0


def test_u05_remote_ledger_refuses_a_local_driver(workspace: Any) -> None:
    space = workspace("remote")
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker, executor_mode="local")
    with pytest.raises(ExecutorModeError):
        driver.run(REPO, REF, STREAM, EVENTS)
    assert ledger.revision == 0
    assert tracker.create_calls == 0


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_plan_rejects_duplicate_events(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    driver = _driver(space.open(), FakeBackend())
    events = (
        EventPlan(event_id="commit-range:a..b", task_id=TASK, cursor_sha=SHA_1),
        EventPlan(event_id="commit-range:a..b", task_id=TASK_B, cursor_sha=SHA_1),
    )
    with pytest.raises(ContractError):
        driver.plan(REPO, REF, STREAM, events)


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_plan_rejects_a_replayed_event_with_a_new_sha(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    driver = _driver(space.open(), tracker)
    with pytest.raises(ContractError):
        driver.plan(
            REPO,
            REF,
            STREAM,
            (EventPlan(event_id="commit-range:a..b", task_id=TASK, cursor_sha=SHA_2),),
        )


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_plan_assigns_contiguous_positions_from_the_cursor(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    events = (
        EventPlan(event_id="commit-range:a..b", task_id=TASK, cursor_sha=SHA_1),
        EventPlan(event_id="release:7", task_id=TASK_B, cursor_sha=SHA_2),
    )
    plan = driver.plan(REPO, REF, STREAM, events)
    assert [item.position for item in plan.events] == [1, 2]
    assert plan.skipped == ()

    outcome = driver.run(REPO, REF, STREAM, events)
    assert outcome.created == (TASK, TASK_B)
    cursor = ledger.get_cursor(REPO, REF, STREAM)
    assert cursor.position == 2
    assert cursor.sha == SHA_2
    replanned = _driver(space.open(), tracker).plan(REPO, REF, STREAM, events)
    assert replanned.events == ()
    assert replanned.skipped == (TASK, TASK_B)


# --------------------------------------------------------------------------
# record recovery
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_recover_records_finishes_an_interrupted_record_step(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    driver.verify(event, driver.create(event))
    driver.commit_cursor(event)
    assert ledger.find_task(TASK) is None

    recovered = _driver(space.open(), tracker).recover_records(REPO)
    assert [record.task_id for record in recovered] == [TASK]
    record = space.current.find_task(TASK)
    assert record is not None
    assert record.evidence["note"] == "disposition recovered after an interrupted scan"
    assert record.evidence["issue_url"].endswith("/issues/1")
    # Recovering twice writes nothing new.
    revision = space.current.revision
    assert _driver(space.open(), tracker).recover_records(REPO) == []
    assert space.current.revision == revision


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_disposition_survives_and_updates_are_controlled(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    assert ledger.find_task(TASK).disposition == "deferred"

    ported = ledger.record_disposition(
        TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://example.test/pull/9"}
    )
    assert ported.disposition == "ported"
    assert ledger.find_task(TASK).evidence["pr_url"] == "https://example.test/pull/9"
    with pytest.raises(StateError):
        ledger.record_disposition(TASK, "deferred")
    assert ledger.record_disposition(TASK, "deferred", allow_override=True).disposition == "deferred"

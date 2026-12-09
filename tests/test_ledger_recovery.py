"""Crash-recovery and fault-injection tests for the scan protocol (task U05).

Every test here runs against **both** backends (``local`` SQLite and ``remote`` CAS document)
because the ordering invariant and its recovery table must hold identically in both modes
(``docs/design.md``: one executor mode per queue, same protocol).

The kill points are injected at the ledger boundary — one per durable step — so the tests can
prove the exact next-run behaviour rather than a general "it seems to recover":

``intent`` -> ``create`` -> ``verify`` -> ``commit_cursor`` -> ``record``

For each kill point the assertions are the same four properties:
no duplicate issue, no cursor advance past an unconfirmed event, no silent skip, and a durable
``BLOCKED`` exactly where the state is genuinely ambiguous.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync.errors import ContractError, StateError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF, GitHubClient
from upstream_sync.ledger import (
    DEFAULT_CAS_BACKOFF,
    DEFAULT_MAX_RETRY_DELAY,
    DEFAULT_RETRY_DELAY,
    BlockedError,
    Cursor,
    EventPlan,
    ExecutorModeError,
    Intent,
    IssueSnapshot,
    LeaseConflictError,
    LocalLedger,
    RemoteLedger,
    ScanDriver,
    digest_value,
    encode_document,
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
EVENTS = (EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),)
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


def _driver(ledger: Any, backend: FakeBackend, *, owner: str = "u05-runner", **options: Any) -> ScanDriver:
    options.setdefault("verify_attempts", 2)
    options.setdefault("lookup_attempts", 2)
    return ScanDriver(
        ledger,
        backend,
        owner=owner,
        retry_delay=0.0,
        sleep=lambda _d: None,
        rand=lambda: 1.0,
        **options,
    )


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
        assert record.evidence["event_id"] == "commit-range:range"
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
    assert intent.reason == "create-failed"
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
    assert caught.value.reason == "verify-failed"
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
        event_id="commit-range:range",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "one"},
        position=1,
    )
    ledger.abandon_intent(TASK, "create-outcome-unknown")
    revision = ledger.revision

    events = (
        EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
        EventPlan(event_id="release:7", task_id=TASK_B, payload={"title": "two"}, cursor_sha=SHA_2),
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
        event_id="commit-range:range",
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
        event_id="commit-range:range",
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
            Cursor.design(REPO, REF, STREAM, sha=SHA_2, event_id="commit-range:range", position=2),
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
        second = _driver(space.open_peer(), tracker, owner="u05-other-runner")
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
    first = _driver(ledger, tracker, owner="runner-a")
    second = _driver(space.open_peer(), tracker, owner="runner-b")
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
def test_u05_plan_rejects_a_repeated_event(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    driver = _driver(space.open(), FakeBackend())
    event = EventPlan(event_id="commit-range:range", task_id=TASK, cursor_sha=SHA_1)
    with pytest.raises(ContractError):
        driver.plan(REPO, REF, STREAM, (event, event))


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_plan_treats_a_new_range_as_a_new_event(workspace: Any, backend: str) -> None:
    """``commit-range:range`` is the canonical key for *every* range, so a new range is planned."""
    space = workspace(backend)
    tracker = FakeBackend()
    _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    driver = _driver(space.open(), tracker)
    new_range = EventPlan(
        event_id="commit-range:range", task_id=TASK_B, payload={"title": "next"}, cursor_sha=SHA_2
    )
    plan = driver.plan(REPO, REF, STREAM, (new_range,))
    assert [item.task_id for item in plan.events] == [TASK_B]
    assert plan.events[0].position == 2
    assert plan.skipped == ()
    outcome = driver.run(REPO, REF, STREAM, (new_range,))
    assert outcome.created == (TASK_B,)
    # Once accounted for, replaying the identical event is skipped.
    replay = _driver(space.open(), tracker).plan(REPO, REF, STREAM, (new_range,))
    assert replay.events == ()
    assert replay.skipped == (TASK_B,)
    trailing = space.current.get_cursor(REPO, REF, STREAM)
    assert trailing is not None and trailing.position == 2


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_plan_assigns_contiguous_positions_from_the_cursor(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    events = (
        EventPlan(event_id="commit-range:range", task_id=TASK, cursor_sha=SHA_1),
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
    assert record.evidence["recovered"] is True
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
        TASK, "ported", evidence={"commit_sha": SHA_1, "pr_url": "https://github.com/Owner/Target/pull/9"}
    )
    assert ported.disposition == "ported"
    assert ledger.find_task(TASK).evidence["pr_url"] == "https://github.com/Owner/Target/pull/9"
    with pytest.raises(StateError):
        ledger.record_disposition(TASK, "deferred")
    assert ledger.record_disposition(TASK, "deferred", allow_override=True).disposition == "deferred"


# --------------------------------------------------------------------------
# U05 review round 1
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_idle_scan_writes_nothing(workspace: Any, backend: str) -> None:
    """U05-F1: a scan with no pending event must not write — no PUT, no lease churn."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    document_before = space.document()
    revision = ledger.revision
    lease_epoch_before = None if document_before is None else document_before["lease_epoch"]
    puts_before = (
        0 if space.fake is None else sum(1 for request in space.fake.requests if request.method == "PUT")
    )

    for _ in range(3):
        outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
        assert outcome.created == () and outcome.adopted == () and outcome.recorded == ()
        assert outcome.skipped == (TASK,)
        assert outcome.took_over is False

    assert tracker.create_calls == 1
    assert space.current.revision == revision
    if space.fake is not None:
        puts_after = sum(1 for request in space.fake.requests if request.method == "PUT")
        assert puts_after == puts_before, "an idle scan must not PUT the state document"
        assert space.document() == document_before, "an idle scan must leave the document identical"
        assert space.document()["lease_epoch"] == lease_epoch_before
    else:
        assert _lease_rows(space) == 0, "an idle scan must not write a lease row"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_first_scan_with_no_events_writes_nothing(workspace: Any, backend: str) -> None:
    """U05-F1: on a pristine store an empty plan is also a pure read."""
    space = workspace(backend)
    ledger = space.open()
    outcome = _driver(ledger, FakeBackend()).run(REPO, REF, STREAM, ())
    assert outcome.created == () and outcome.skipped == ()
    assert space.current.revision == 0
    if space.fake is not None:
        assert not any(request.method == "PUT" for request in space.fake.requests)
        assert space.document() is None
    else:
        assert _lease_rows(space) == 0


def _lease_rows(space: Any) -> int:
    import sqlite3

    with sqlite3.connect(str(space.tmp_path / "state.sqlite")) as raw:
        return int(raw.execute("SELECT COUNT(*) FROM writer_leases").fetchone()[0])


# --------------------------------------------------------------------------
# U05-F5: the shipped eventual-consistency retry has a real delay
# --------------------------------------------------------------------------
def test_u05_retry_backoff_defaults_are_non_zero() -> None:
    assert DEFAULT_RETRY_DELAY > 0, "four immediate reads are not a retry policy"
    assert DEFAULT_MAX_RETRY_DELAY >= DEFAULT_RETRY_DELAY
    assert DEFAULT_CAS_BACKOFF > 0


def test_u05_verify_and_lookup_backoff_sleeps_between_attempts(tmp_path: Path) -> None:
    """U05-F5: the driver must actually wait (recorded through the injected sleep)."""
    tracker = FakeBackend()
    tracker.return_body = False
    tracker.read_lag = 3
    sleeps: list[float] = []
    with LocalLedger(tmp_path / "backoff.sqlite", clock=FakeClock()) as ledger:
        driver = ScanDriver(
            ledger,
            tracker,
            owner="backoff-runner",
            verify_attempts=4,
            lookup_attempts=1,
            sleep=sleeps.append,
            rand=lambda: 1.0,
        )
        event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
        driver.intent(event)
        created = driver.create(event)
        tracker.read_lag = 3
        driver.verify(event, created)
        assert ledger.get_intent(TASK).state == "verified"
    assert len(sleeps) == 3, "three gaps between four read-back attempts"
    assert all(delay > 0 for delay in sleeps), f"no zero-delay retries allowed: {sleeps}"
    assert sleeps == sorted(sleeps), "the delay must grow (exponential backoff)"
    assert sleeps[0] <= DEFAULT_RETRY_DELAY + 1e-9


def test_u05_lookup_backoff_sleeps_between_marker_searches(tmp_path: Path) -> None:
    tracker = FakeBackend()
    tracker.lookup_lag = 2
    sleeps: list[float] = []
    with LocalLedger(tmp_path / "backoff2.sqlite", clock=FakeClock()) as ledger:
        driver = ScanDriver(
            ledger,
            tracker,
            owner="backoff-runner",
            lookup_attempts=3,
            sleep=sleeps.append,
            rand=lambda: 1.0,
        )
        event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
        driver.intent(event)
        assert driver.lookup(event, attempts=3) is None
    assert len(sleeps) == 2
    assert all(delay > 0 for delay in sleeps)
    assert sleeps[0] < sleeps[1]


def test_u05_backoff_is_capped_and_never_above_the_cap(tmp_path: Path) -> None:
    with LocalLedger(tmp_path / "backoff.sqlite", clock=FakeClock()) as ledger:
        driver = ScanDriver(
            ledger,
            FakeBackend(),
            owner="cap-runner",
            retry_delay=1.0,
            max_retry_delay=4.0,
            retry_jitter=0.0,
            rand=lambda: 0.5,
        )
        assert [driver.backoff(n) for n in (1, 2, 3, 4, 20)] == [1.0, 2.0, 4.0, 4.0, 4.0]
        assert driver.backoff(0) == 0.0


# --------------------------------------------------------------------------
# U05-M8: verify() must prove the *exact* task id on a read-back body
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verify_rejects_a_read_back_body_without_the_task_id(workspace: Any, backend: str) -> None:
    """A body that is merely non-empty is not proof: the exact id must be there."""
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.return_body = False  # force the read-back path (the mutant the review found alive)
    tracker.body_without_task_id = True
    ledger = space.open()

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    assert caught.value.reason == "verify-failed"
    assert tracker.create_calls == 1
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    assert ledger.get_intent(TASK).state == "abandoned"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verify_rejects_a_read_back_body_with_a_different_task_id(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    created = driver.create(event)
    # The issue body at read time carries somebody else's id.
    tracker.issues[created.number]["body"] = f"<!-- issue-task:v1 -->\n{TASK_B}\n"
    with pytest.raises(BlockedError) as caught:
        driver.verify(event, None)
    assert caught.value.reason == "verify-failed"
    assert ledger.get_intent(TASK).state == "abandoned"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_verify_rejects_a_marker_whose_body_lacks_the_id(workspace: Any, backend: str) -> None:
    """A marker search hit whose body lost the id must not be verified (or re-created)."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    number = tracker.seed("a body that never mentions the task id")
    ledger.mark_intent_created(TASK, number, f"https://github.com/{STATE_REPO}/issues/{number}")
    with pytest.raises(BlockedError) as caught:
        driver.verify(event, None)
    assert caught.value.reason == "verify-failed"
    assert ledger.get_cursor(REPO, REF, STREAM) is None


# --------------------------------------------------------------------------
# BLOCKED resolution path (evidence decision 2 from the review)
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_requires_an_operator_and_never_duplicates(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    number = tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")  # the issue does exist
    ledger.mark_intent_creating(TASK)
    ledger.abandon_intent(TASK, "create-outcome-unknown", detail="create call raised RuntimeError")
    with pytest.raises(BlockedError):
        _driver(ledger, tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 0

    resolved = space.current.resolve_block(
        TASK, operator="ops-bot", note=f"verified issue #{number} by hand", evidence=number
    )
    assert resolved.state == "created", "a known issue number must be restored, not discarded"
    assert resolved.issue_number == number
    assert resolved.reason is None
    if space.backend == "local":
        audit = space.current.resolutions(TASK)
        assert audit[0]["operator"] == "ops-bot"
        assert audit[0]["evidence"] == number
        assert audit[0]["reason"] == "create-outcome-unknown"
    else:
        resolutions = space.document()["resolutions"]
        assert resolutions[-1]["task_id"] == TASK
        assert resolutions[-1]["operator"] == "ops-bot"
        assert resolutions[-1]["issue"] == number
        assert resolutions[-1]["reason"] == "create-outcome-unknown"
        # The human note is not published in the public document.
        assert "by hand" not in json.dumps(space.document())

    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert outcome.adopted == (TASK,)
    assert outcome.created == ()
    assert tracker.create_calls == 0, "after unblocking, the marker must be adopted, not re-created"
    assert space.current.get_cursor(REPO, REF, STREAM).position == 1
    assert space.current.find_task(TASK) is not None


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_refuses_a_non_blocked_intent(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="commit-range:range",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "one"},
        position=1,
    )
    with pytest.raises(StateError):
        ledger.resolve_block(TASK, operator="ops-bot", note="not blocked")


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_marker_whose_number_differs_from_the_intent_is_blocked(workspace: Any, backend: str) -> None:
    """A second, different issue for one task id is a duplicate: BLOCKED, never merged."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 1, f"https://github.com/{STATE_REPO}/issues/1")
    tracker.seed("another issue entirely")  # issue #1 in the tracker is somebody else's
    other = tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")
    assert other != 1
    snapshot = tracker.snapshot(other)
    assert snapshot is not None
    with pytest.raises(BlockedError) as caught:
        driver.verify(event, snapshot)
    assert caught.value.reason == "marker-number-mismatch"
    assert ledger.get_cursor(REPO, REF, STREAM) is None


# --------------------------------------------------------------------------
# U05 review round 2 — F1: resolve_block must not create a duplicate
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_with_a_known_issue_number_adopts_it(workspace: Any, backend: str) -> None:
    """Repro A: the intent knows issue #1 and the operator confirms #1; the search lags."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    number = tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")  # the issue exists ...
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, number, tracker.issues[number]["url"])
    ledger.abandon_intent(TASK, "issue-not-visible", detail="the issue was not readable")
    tracker.lookup_lag = 99  # ... but the *search* never sees it
    assert number == 1

    resolved = space.current.resolve_block(
        TASK, operator="ops-bot", note=f"checked issue #{number}", evidence=number
    )
    assert resolved.state == "created"
    assert resolved.issue_number == number
    assert resolved.reason is None

    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert outcome.adopted == (TASK,)
    assert outcome.created == ()
    assert tracker.create_calls == 0, "a known issue number must never be re-created"
    assert len(tracker.issues) == 1
    assert space.current.get_cursor(REPO, REF, STREAM).position == 1
    assert space.current.find_task(TASK) is not None
    audit = space.current.resolutions(TASK)
    assert audit[-1]["evidence"] == number
    assert audit[-1]["restored_state"] == "created"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_after_a_lost_create_response_adopts_when_the_search_lags(
    workspace: Any, backend: str
) -> None:
    """Repro B: the POST landed, the search lags one attempt, no number was recorded."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.mark_intent_creating(TASK)  # ... and then the response was lost
    tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")
    ledger.abandon_intent(TASK, "create-outcome-unknown", detail="no marker was visible")
    tracker.lookup_lag = 1  # the first search after the resolution still lags

    resolved = space.current.resolve_block(TASK, operator="ops-bot", note="no number known")
    assert resolved.state == "creating", "without a number the next run must search, not create"

    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert outcome.adopted == (TASK,)
    assert tracker.create_calls == 0, "the create happened before the crash, not now"
    assert len(tracker.issues) == 1
    assert space.current.get_cursor(REPO, REF, STREAM).position == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_without_knowledge_reblocks_instead_of_creating(
    workspace: Any, backend: str
) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.mark_intent_creating(TASK)
    ledger.abandon_intent(TASK, "create-failed", detail="the request never left")
    spaces = space.current
    assert spaces.resolve_block(TASK, operator="ops-bot", note="no marker anywhere").state == "creating"

    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 0
    assert space.current.get_cursor(REPO, REF, STREAM) is None
    assert space.current.get_intent(TASK).state == "abandoned"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_can_explicitly_allow_one_retry(workspace: Any, backend: str) -> None:
    """An operator who verified that no issue exists may authorise exactly one more attempt."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.mark_intent_creating(TASK)
    ledger.abandon_intent(TASK, "create-failed", detail="the request never left")

    resolved = space.current.resolve_block(
        TASK, operator="ops-bot", note="searched by hand, nothing exists", allow_retry=True
    )
    assert resolved.state == "pending"
    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert outcome.created == (TASK,)
    assert tracker.create_calls == 1
    assert len(tracker.issues) == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_retry_still_searches_before_creating(workspace: Any, backend: str) -> None:
    """Even the explicit ``allow_retry`` path searches with the full budget before it creates."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    number = tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")  # the issue does exist
    ledger.abandon_intent(TASK, "caller-blocked", detail="needs a human")
    tracker.lookup_lag = 1  # the first search after the resolution lags
    assert number == 1

    resolved = space.current.resolve_block(
        TASK, operator="ops-bot", note="no answer from search, retry", allow_retry=True
    )
    assert resolved.state == "pending"
    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, EVENTS)
    assert outcome.adopted == (TASK,)
    assert tracker.create_calls == 0, "the retry path must search before it creates"
    assert len(tracker.issues) == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolve_block_rejects_a_conflicting_issue_number(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    driver = _driver(ledger, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    ledger.abandon_intent(TASK, "verify-failed")
    with pytest.raises(StateError):
        space.current.resolve_block(TASK, operator="ops-bot", note="wrong issue", evidence=8)
    assert space.current.get_intent(TASK).state == "abandoned"


# --------------------------------------------------------------------------
# U05 review round 2 — F2: changed content with the same identity is BLOCKED
# --------------------------------------------------------------------------
def _release_payload(title: str) -> dict[str, Any]:
    return {"title": title, "markdown": f"## {title}", "type": "upstream.port"}


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_changed_payload_is_blocked_not_skipped(workspace: Any, backend: str) -> None:
    """``docs/architecture.md``: same id + different content = BLOCKED, never a silent skip."""
    space = workspace(backend)
    tracker = FakeBackend()
    first_event = EventPlan(
        event_id="release:9",
        task_id=TASK,
        payload=_release_payload("old"),
        cursor_sha=SHA_1,
    )
    _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (first_event,))
    stored = space.current.get_intent(TASK)
    assert stored is not None and stored.state == "verified"
    revision = space.current.revision
    issue_body = tracker.issues[1]["body"]

    edited_event = EventPlan(
        event_id="release:9",
        task_id=TASK,
        payload=_release_payload("EDITED"),
        cursor_sha=SHA_1,
    )
    with pytest.raises(BlockedError) as caught:
        _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (edited_event,))
    assert caught.value.reason == "content-changed"
    assert caught.value.task_id == TASK
    blocked = space.current.blocked_intents("Owner/Upstream", ref=REF, stream="releases")
    assert [item.task_id for item in blocked] == [TASK]
    assert blocked[0].reason == "content-changed"
    # The recorded identity and the issue are untouched; nothing was re-created.
    after = space.current.get_intent(TASK)
    assert after.payload_digest == stored.payload_digest
    assert tracker.create_calls == 1
    assert tracker.issues[1]["body"] == issue_body
    assert space.current.revision > revision

    # And it stays blocked: a later scan refuses instead of reporting success.
    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (edited_event,))

    # A plain resolve is refused: the event is already recorded at this cursor position, so
    # restoring a create step would be skipped and wedge the cursor (U05R3-F1).
    with pytest.raises(StateError):
        space.current.resolve_block(
            TASK, operator="ops-bot", note="checked: the release really was edited", evidence=1
        )
    assert space.current.get_intent(TASK).state == "abandoned"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_changed_payload_is_reported_by_plan(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    first_event = EventPlan(
        event_id="release:9", task_id=TASK, payload=_release_payload("old"), cursor_sha=SHA_1
    )
    _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (first_event,))
    edited_event = EventPlan(
        event_id="release:9", task_id=TASK, payload=_release_payload("EDITED"), cursor_sha=SHA_1
    )
    plan = _driver(space.open(), tracker).plan("Owner/Upstream", REF, "releases", (edited_event,))
    assert [conflict.task_id for conflict in plan.conflicts] == [TASK]
    assert plan.conflicts[0].event_id == "release:9"
    assert plan.conflicts[0].stored_digest != plan.conflicts[0].offered_digest
    assert plan.skipped == (), "a content change must never be reported as skipped"
    # A pure plan does not write: the durable block is booked by run()/block_conflicts.
    assert space.current.get_intent(TASK).state == "verified"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_unchanged_payload_is_still_skipped(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    event = EventPlan(event_id="release:9", task_id=TASK, payload=_release_payload("old"), cursor_sha=SHA_1)
    _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (event,))
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (event,))
    assert outcome.skipped == (TASK,)
    assert outcome.created == ()


# --------------------------------------------------------------------------
# U05 review round 2 — F3: a blocked stream is never reported as success
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_blocked_stream_fails_even_with_an_empty_plan(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="commit-range:range",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload={"title": "one"},
        position=1,
    )
    ledger.abandon_intent(TASK, "create-failed", detail="no marker")
    revision = ledger.revision

    with pytest.raises(BlockedError) as caught:
        _driver(ledger, FakeBackend()).run(REPO, REF, STREAM, ())
    assert caught.value.task_id == TASK
    assert caught.value.reason == "create-failed"
    assert ledger.revision == revision, "refusing must not write"


# --------------------------------------------------------------------------
# U05 review round 2 — also noted: heartbeat, protocol surface
# --------------------------------------------------------------------------
def test_u05_scan_renews_its_leases_when_the_ttl_runs_low(tmp_path: Path) -> None:
    """A scan that outlives half its budget must heartbeat instead of looking dead."""
    clock = FakeClock()

    class SlowBackend(FakeBackend):
        def create_task_issue(self, event: Any) -> Any:
            clock.advance(50)  # a slow API call eats most of the 60 s lease
            return super().create_task_issue(event)

    tracker = SlowBackend()
    renewals: list[str] = []
    ledger = LocalLedger(tmp_path / "renew.sqlite", clock=clock)
    original = ledger.renew_writer

    def counting(handle: Any, *, lease_seconds: int | float = 900) -> Any:
        renewals.append(handle.scope)
        return original(handle, lease_seconds=lease_seconds)

    ledger.renew_writer = counting  # type: ignore[method-assign]
    try:
        driver = ScanDriver(
            ledger,
            tracker,
            owner="slow-runner",
            lease_seconds=60,
            sleep=lambda _d: None,
            rand=lambda: 1.0,
            retry_delay=0.0,
        )
        events = (
            EventPlan(
                event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1
            ),
            EventPlan(event_id="release:7", task_id=TASK_B, payload={"title": "two"}, cursor_sha=SHA_2),
        )
        outcome = driver.run(REPO, REF, STREAM, events)
    finally:
        ledger.close()
    assert outcome.created == (TASK, TASK_B)
    assert "scan" in renewals and "repo:owner/upstream" in renewals, renewals


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_resolutions_is_part_of_the_ledger_protocol(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    ledger = space.open()
    ledger.begin_intent(
        TASK,
        event_id="release:9",
        repo=REPO,
        ref=REF,
        stream="releases",
        payload={"title": "one"},
        position=1,
    )
    ledger.abandon_intent(TASK, "caller-blocked", detail="needs a human")
    ledger.resolve_block(TASK, operator="ops-bot", note="checked", allow_retry=True)
    audit = ledger.resolutions(TASK)
    assert len(audit) == 1
    assert audit[0]["operator"] == "ops-bot"
    assert audit[0]["reason"] == "caller-blocked"
    assert audit[0]["restored_state"] == "pending"
    assert audit[0]["resolved_at"]
    if backend == "remote":
        assert audit[0]["note"] is None, "the human note is never published"
    else:
        assert audit[0]["note"] == "checked"


# --------------------------------------------------------------------------
# U05 review round 3 — F1: a content-changed block must not wedge the cursor
# --------------------------------------------------------------------------
def _release_event(event_id: str, task_id: str, title: str) -> EventPlan:
    return EventPlan(event_id=event_id, task_id=task_id, payload=_release_payload(title), cursor_sha=SHA_1)


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_resolution_unblocks_the_cursor(workspace: Any, backend: str) -> None:
    """content-changed -> resolve(accept_content) -> the next release is processed and the cursor moves."""
    space = workspace(backend)
    tracker = FakeBackend()
    _driver(space.open(), tracker).run(
        "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "old"),)
    )
    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run(
            "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "EDITED"),)
        )
    blocked = space.current.get_intent(TASK)
    assert blocked.state == "abandoned"
    assert blocked.observed_digest is not None
    assert blocked.observed_digest != blocked.payload_digest
    recorded_digest = blocked.payload_digest

    resolved = space.current.resolve_block(
        TASK,
        operator="ops-bot",
        note="reviewed the edit: the port task stands for the new content",
        accept_content=True,
    )
    assert resolved.state == "verified"
    assert resolved.reason is None
    assert resolved.payload_digest == recorded_digest, "the recorded content is never overwritten"
    assert resolved.observed_digest == blocked.observed_digest
    audit = space.current.resolutions(TASK)
    assert audit[-1]["restored_state"] == "verified"

    # The acknowledged content no longer conflicts: the scan succeeds and the cursor is healthy.
    outcome = _driver(space.open(), tracker).run(
        "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "EDITED"),)
    )
    assert outcome.skipped == (TASK,)
    assert tracker.create_calls == 1
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1

    # ... and the *next* release is processed, with the cursor advancing.
    next_event = EventPlan(
        event_id="release:10", task_id=TASK_B, payload=_release_payload("next"), cursor_sha=SHA_1
    )
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (next_event,))
    assert outcome.created == (TASK_B,)
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 2
    assert space.current.get_intent(TASK).state == "verified"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_resolution_requires_accept_content(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    _driver(space.open(), tracker).run(
        "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "old"),)
    )
    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run(
            "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "EDITED"),)
        )
    # Restoring a create state would be skipped by the cursor and wedge the stream: refused.
    for kwargs in ({}, {"allow_retry": True}, {"evidence": 1}):
        with pytest.raises((StateError, ContractError)):
            space.current.resolve_block(TASK, operator="ops-bot", note="resolve", **kwargs)
        assert space.current.get_intent(TASK).state == "abandoned"
    # accept_content and allow_retry are different decisions; passing both is a contract error.
    with pytest.raises((StateError, ContractError)):
        space.current.resolve_block(
            TASK, operator="ops-bot", note="both", accept_content=True, allow_retry=True
        )


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_accept_content_is_refused_for_an_ordinary_block(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    ledger = space.open()
    driver = _driver(ledger, FakeBackend())
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    ledger.abandon_intent(TASK, "create-failed", detail="no request left")
    with pytest.raises(StateError):
        ledger.resolve_block(TASK, operator="ops-bot", note="nothing to accept", accept_content=True)
    assert space.current.get_intent(TASK).state == "abandoned"


# --------------------------------------------------------------------------
# U05 review round 3 — F2/F3: multi-fragment commit-range scans
# --------------------------------------------------------------------------
def _two_fragments(descriptive: bool) -> tuple[EventPlan, EventPlan]:
    event_id_a = f"commit-range:{SHA_1}..{SHA_2}" if descriptive else "commit-range:range"
    event_id_b = f"commit-range:{SHA_2}..{SHA_1}" if descriptive else "commit-range:range"
    return (
        EventPlan(event_id=event_id_a, task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
        EventPlan(event_id=event_id_b, task_id=TASK_B, payload={"title": "two"}, cursor_sha=SHA_2),
    )


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("descriptive", [False, True])
def test_u05_multi_fragment_range_scan_processes_every_fragment(
    workspace: Any, backend: str, descriptive: bool
) -> None:
    """>250 commits arrive as two <=250 fragments (docs/design.md): both must be planned and created."""
    space = workspace(backend)
    tracker = FakeBackend()
    driver = _driver(space.open(), tracker)
    plan = driver.plan(REPO, REF, STREAM, _two_fragments(descriptive))
    assert [event.task_id for event in plan.events] == [TASK, TASK_B]
    assert [event.position for event in plan.events] == [1, 2]
    assert plan.skipped == ()

    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, _two_fragments(descriptive))
    assert outcome.created == (TASK, TASK_B)
    assert tracker.create_calls == 2
    cursor = space.current.get_cursor(REPO, REF, STREAM)
    assert cursor is not None and cursor.position == 2
    assert space.current.get_intent(TASK).state == "verified"
    assert space.current.get_intent(TASK_B).state == "verified"

    # A repeat of the same two fragments is fully accounted for (no writes, no duplicates).
    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, _two_fragments(descriptive))
    assert outcome.created == ()
    assert outcome.skipped == (TASK, TASK_B)
    assert tracker.create_calls == 2


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_duplicate_task_id_in_one_plan_is_refused(workspace: Any, backend: str) -> None:
    """The same range twice is a caller bug; two *different* ranges sharing a label is not."""
    space = workspace(backend)
    tracker = FakeBackend()
    driver = _driver(space.open(), tracker)
    same = (
        EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
        EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_2),
    )
    with pytest.raises(ContractError):
        driver.plan(REPO, REF, STREAM, same)
    assert tracker.create_calls == 0


# --------------------------------------------------------------------------
# U05 review round 3 — point events carry a derived, stable cursor sha
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_point_event_with_a_changing_sha_is_refused(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    _driver(space.open(), tracker).run(
        "Owner/Upstream", REF, "releases", (_release_event("release:9", TASK, "one"),)
    )
    with pytest.raises(ContractError) as caught:
        _driver(space.open(), tracker).plan(
            "Owner/Upstream",
            REF,
            "releases",
            (
                EventPlan(
                    event_id="release:9",
                    task_id=TASK,
                    payload=_release_payload("one"),
                    cursor_sha=SHA_2,
                ),
            ),
        )
    assert "derived, stable cursor sha" in str(caught.value)
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1


# --------------------------------------------------------------------------
# U05 review round 4 — accept_content resumes the *origin* state, never fabricates `verified`
# --------------------------------------------------------------------------
OLD_PAYLOAD = {"title": "old", "markdown": "## old", "type": "upstream.port"}
NEW_PAYLOAD = {"title": "NEW", "markdown": "## NEW", "type": "upstream.port"}
THIRD_PAYLOAD = {"title": "THIRD", "markdown": "## THIRD", "type": "upstream.port"}
UTC = "2024-01-01T00:00:00.000000Z"


def _changed(event_id: str = "release:9", task_id: str = TASK, payload: Any = None) -> EventPlan:
    return EventPlan(
        event_id=event_id,
        task_id=task_id,
        payload=dict(payload if payload is not None else NEW_PAYLOAD),
        cursor_sha=SHA_1,
    )


def _book_content_change(ledger: Any, driver: ScanDriver, tracker: FakeBackend, origin: str) -> None:
    """Drive the ledger to ``origin`` and then change the payload so the block is booked there."""
    event = driver.plan("Owner/Upstream", REF, "releases", (_changed(payload=OLD_PAYLOAD),)).events[0]
    driver.intent(event)
    if origin in ("creating", "created", "verified"):
        ledger.mark_intent_creating(TASK)
    if origin in ("created", "verified"):
        tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")
        ledger.mark_intent_created(TASK, 1, "https://github.com/Owner/Target/issues/1")
    if origin == "verified":
        ledger.mark_intent_verified(TASK, verified_at=UTC, body_digest="b" * 64)
    with pytest.raises(BlockedError) as caught:
        _driver(ledger, tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert caught.value.reason == "content-changed"
    blocked = ledger.get_intent(TASK)
    assert blocked.state == "abandoned"
    assert blocked.blocked_from_state == origin, f"the block must record its origin ({origin})"
    assert blocked.observed_digest is not None


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("origin", ["pending", "creating", "created", "verified"])
def test_u05_content_change_accept_never_fabricates_verified(
    workspace: Any, backend: str, origin: str
) -> None:
    """The restored state is the *origin* state; a fabricated `verified` would report a phantom."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, origin)
    issues_before = len(tracker.issues)

    restored = space.current.resolve_block(
        TASK, operator="ops-bot", note="reviewed the change", accept_content=True
    )
    assert restored.state == origin, "restore the state the block came from"
    assert restored.reason is None
    assert restored.payload_digest == ledger_digest(OLD_PAYLOAD), "recorded content kept"
    assert restored.observed_digest == ledger_digest(NEW_PAYLOAD)
    if origin != "verified":
        assert restored.verified_at is None, "no verified state may be fabricated"

    # Nothing about the outcome is decided by the resolution alone.
    assert len(tracker.issues) == issues_before
    assert space.current.get_cursor("Owner/Upstream", REF, "releases") is None


def ledger_digest(payload: Any) -> str:

    return digest_value(payload)


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_pending_origin_creates_exactly_one_issue(
    workspace: Any, backend: str
) -> None:
    """The reviewer's repro: intent() -> payload change -> run -> blocked -> accept -> run."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "pending")
    assert tracker.issues == {}
    assert tracker.create_calls == 0

    restored = space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)
    assert restored.state == "pending"

    # The accepted content is what the caller offers next: it is created, verified, committed.
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert outcome.created == (TASK,)
    assert tracker.create_calls == 1
    assert len(tracker.issues) == 1
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1
    final = space.current.get_intent(TASK)
    assert final.state == "verified"
    assert final.observed_digest == ledger_digest(NEW_PAYLOAD)
    audit = space.current.resolutions(TASK)
    assert audit[-1]["restored_state"] == "pending"
    assert audit[-1]["payload_digest"] == ledger_digest(OLD_PAYLOAD)
    assert audit[-1]["observed_digest"] == ledger_digest(NEW_PAYLOAD)

    # Offering the original content afterwards is a quiet skip, never a second issue.
    outcome = _driver(space.open(), tracker).run(
        "Owner/Upstream", REF, "releases", (_changed(payload=OLD_PAYLOAD),)
    )
    assert outcome.skipped == (TASK,)
    assert tracker.create_calls == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_creating_origin_never_invents_an_issue(
    workspace: Any, backend: str
) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "creating")

    restored = space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)
    assert restored.state == "creating"
    # The marker never appears: the run must stay BLOCKED, not fabricate a verified state.
    with pytest.raises(BlockedError) as caught:
        _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert caught.value.reason == "create-outcome-unknown"
    assert tracker.create_calls == 0
    assert space.current.get_cursor("Owner/Upstream", REF, "releases") is None
    assert space.current.get_intent(TASK).state == "abandoned"

    # An explicit retry then creates exactly one issue.
    assert (
        space.current.resolve_block(
            TASK, operator="ops-bot", note="no marker exists; retry", allow_retry=True
        ).state
        == "pending"
    )
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert outcome.created == (TASK,)
    assert tracker.create_calls == 1
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_pending_origin_commits_only_after_verification(
    workspace: Any, backend: str
) -> None:
    """The pending-origin recovery must not advance the cursor for an unverified issue."""
    space = workspace(backend)
    tracker = FakeBackend()
    tracker.return_body = False
    tracker.read_lag = 99  # the freshly created issue is never readable: verify must fail
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "pending")
    space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)

    with pytest.raises(BlockedError) as caught:
        _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert caught.value.reason == "verify-failed"
    assert tracker.create_calls == 1, "the issue was created ..."
    assert space.current.get_cursor("Owner/Upstream", REF, "releases") is None, (
        "... but an unverified issue must never advance the cursor"
    )
    assert space.current.get_intent(TASK).state == "abandoned"
    assert space.current.find_task(TASK) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_creating_origin_adopts_a_visible_issue(
    workspace: Any, backend: str
) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "creating")
    tracker.seed(f"<!-- issue-task:v1 -->\n{TASK}\n")  # the POST did land after all

    assert (
        space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True).state
        == "creating"
    )
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert outcome.adopted == (TASK,)
    assert tracker.create_calls == 0
    assert len(tracker.issues) == 1
    assert space.current.get_intent(TASK).state == "verified"
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_created_origin_reads_the_issue_back(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "created")

    restored = space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)
    assert restored.state == "created"
    assert restored.issue_number == 1
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert outcome.adopted == (TASK,)
    assert tracker.create_calls == 0
    final = space.current.get_intent(TASK)
    assert final.state == "verified"
    assert final.observed_digest == ledger_digest(NEW_PAYLOAD)
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1
    assert space.current.find_task(TASK) is not None


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_change_accept_verified_origin_commits_the_cursor(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    status = backend
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "verified")
    assert space.current.get_cursor("Owner/Upstream", REF, "releases") is None
    assert status == backend

    restored = space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)
    assert restored.state == "verified"
    outcome = _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert outcome.created == ()
    assert outcome.verified == (TASK,)
    assert tracker.create_calls == 0
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1
    record = space.current.find_task(TASK)
    assert record is not None, "the missing disposition record is written by the replay"


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_third_content_version_after_an_accept_blocks_again(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "pending")
    space.current.resolve_block(TASK, operator="ops-bot", note="accepted", accept_content=True)
    _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert tracker.create_calls == 1

    with pytest.raises(BlockedError) as caught:
        _driver(space.open(), tracker).run(
            "Owner/Upstream", REF, "releases", (_changed(payload=THIRD_PAYLOAD),)
        )
    assert caught.value.reason == "content-changed"
    blocked = space.current.get_intent(TASK)
    assert blocked.state == "abandoned"
    assert blocked.blocked_from_state == "verified"
    assert tracker.create_calls == 1, "a third version never creates a second issue"
    assert space.current.get_cursor("Owner/Upstream", REF, "releases").position == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_content_changed_abandon_requires_the_observed_digest(workspace: Any, backend: str) -> None:
    """M11: the public API cannot book a content-changed block it could never resolve."""
    space = workspace(backend)
    ledger = space.open()
    driver = _driver(ledger, FakeBackend())
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    driver.intent(event)
    with pytest.raises(ContractError):
        ledger.abandon_intent(TASK, "content-changed")
    with pytest.raises(ContractError):
        ledger.abandon_intent(TASK, "verify-failed", observed_digest="a" * 64)
    assert space.current.get_intent(TASK).state == "pending"


def _decide_block_resolution(intent: Any, **kwargs: Any) -> Any:
    from upstream_sync.ledger.records import decide_block_resolution

    return decide_block_resolution(intent, **kwargs)


def test_u05_content_change_accept_refuses_an_unknown_origin() -> None:
    """A block whose origin is unknown is refused rather than guessed (verified is never made up)."""
    intent = Intent(
        task_id=TASK,
        event_id="release:9",
        repo=REPO,
        ref=REF,
        stream="releases",
        payload_digest="a" * 64,
        payload=None,
        position=1,
        state="abandoned",
        attempts=1,
        created_at=UTC,
        updated_at=UTC,
        expires_at=None,
        issue_number=1,
        issue_url=None,
        verified_at=UTC,
        body_digest="c" * 64,
        reason="content-changed",
        reason_detail=None,
        claimed_by=None,
        blocked_from_state=None,
        observed_digest="b" * 64,
    )
    with pytest.raises(StateError):
        _decide_block_resolution(intent, accept_content=True)
    # A block that cannot describe what was observed is refused too.
    blind = replace(intent, observed_digest=None)
    with pytest.raises(StateError):
        _decide_block_resolution(blind, accept_content=True)
    # The origin, when recorded, is what is restored -- never a blanket ``verified``.
    for origin in ("pending", "creating", "created"):
        state, number = _decide_block_resolution(
            replace(intent, blocked_from_state=origin), accept_content=True
        )
        assert state == origin
        assert number == (1 if origin == "created" else None)
    assert _decide_block_resolution(replace(intent, blocked_from_state="verified"), accept_content=True) == (
        "verified",
        1,
    )
    # U05R7-F2: an origin that is not backed by its own evidence is refused, never restored --
    # resolving to a state the ledger would then refuse to read would brick the store.
    blind_origin = replace(intent, blocked_from_state="verified", verified_at=None)
    with pytest.raises(StateError) as caught:
        _decide_block_resolution(blind_origin, accept_content=True)
    assert "would then refuse to read" in f"{caught.value} {getattr(caught.value, 'detail', '')}"
    numberless_created = replace(intent, blocked_from_state="created", issue_number=None)
    with pytest.raises(StateError):
        _decide_block_resolution(numberless_created, accept_content=True)


# --------------------------------------------------------------------------
# U05 review round 5 — a legacy block without a recorded origin fails closed
# --------------------------------------------------------------------------
def _strip_block_origin(space: Workspace, task_id: str) -> None:
    """Simulate a block booked by a build that did not record its origin.

    The remote document written by a pre-schema-4 build simply has no field; the local store
    migrated v4 -> v5 leaves the new column NULL.  Both are reproduced here from a real block.
    """
    if space.backend == "local":
        connection = sqlite3.connect(space.tmp_path / "state.sqlite")
        try:
            connection.execute("UPDATE intents SET blocked_from_state = NULL WHERE task_id = ?", (task_id,))
            connection.commit()
        finally:
            connection.close()
        return
    assert space.fake is not None
    repo = space.fake.repo(STATE_REPO)
    content = repo.files[STATE_REF][STATE_LEDGER_PATH].content
    document = json.loads(content.decode("utf-8"))
    document["intents"][task_id].pop("blocked_from_state", None)
    # A document written before origins were recorded: schema 3.  The loader upgrades it.
    document["schema_version"] = "3"
    repo.add_file(STATE_LEDGER_PATH, encode_document(document), branch=STATE_REF)


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_legacy_content_change_without_origin_is_refused(workspace: Any, backend: str) -> None:
    """The upgrade must not invent an origin: a legacy block is refused, never fabricated."""
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "pending")
    assert len(tracker.issues) == 0
    _strip_block_origin(space, TASK)

    intent = space.open().get_intent(TASK)
    assert intent.state == "abandoned"
    assert intent.reason == "content-changed"
    assert intent.blocked_from_state is None, "the origin was never recorded; it is not inferable"
    assert intent.issue_number is None
    assert intent.verified_at is None
    assert intent.observed_digest == ledger_digest(NEW_PAYLOAD)
    assert intent.payload_digest == ledger_digest(OLD_PAYLOAD)

    with pytest.raises(StateError) as caught:
        space.open().resolve_block(TASK, operator="ops-bot", note="legacy block", accept_content=True)
    message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
    assert "predates origin recording" in message
    assert "reconcile" in message.casefold()
    assert "never fabricated" in message.casefold()

    # Nothing was fabricated, resolved, committed or recorded in the attempt.
    ledger = space.open()
    again = ledger.get_intent(TASK)
    assert again.state == "abandoned"
    assert again.verified_at is None
    assert ledger.get_cursor("Owner/Upstream", REF, "releases") is None
    assert ledger.find_task(TASK) is None
    assert ledger.resolutions(TASK) == []

    # ... and the next scan refuses the stream instead of creating or recording anything.
    with pytest.raises(BlockedError):
        _driver(space.open(), tracker).run("Owner/Upstream", REF, "releases", (_changed(),))
    assert tracker.create_calls == 0
    assert len(tracker.issues) == 0
    ledger = space.open()
    assert ledger.get_cursor("Owner/Upstream", REF, "releases") is None
    assert ledger.find_task(TASK) is None
    assert ledger.get_intent(TASK).state == "abandoned"


# --------------------------------------------------------------------------
# U05 review round 6 — F1: every trusted-state site checks the evidence
# --------------------------------------------------------------------------
class _PoisonedLedger:
    """Delegates to a real ledger but reports one intent as `verified` with no issue number."""

    def __init__(self, inner: Any, poisoned: Intent) -> None:
        self._inner = inner
        self._poisoned = poisoned

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def get_intent(self, task_id: str) -> Intent | None:
        return self._poisoned if task_id == self._poisoned.task_id else self._inner.get_intent(task_id)

    def begin_intent(self, *args: Any, **kwargs: Any) -> Intent:
        self._inner.begin_intent(*args, **kwargs)
        return self._poisoned


def _poisoned_intent(payload: Any) -> Intent:
    return Intent(
        task_id=TASK,
        event_id="commit-range:range",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload_digest=digest_value(payload),
        payload=None,
        position=1,
        state="verified",
        attempts=1,
        created_at=UTC,
        updated_at=UTC,
        expires_at=None,
        issue_number=None,
        issue_url=None,
        verified_at=UTC,
        body_digest="b" * 64,
        reason=None,
        reason_detail=None,
        claimed_by=None,
        blocked_from_state=None,
        observed_digest=None,
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_evidence_less_intent_is_never_trusted(workspace: Any, backend: str) -> None:
    """U05R6-F1: `_execute`, `verify()` and the cursor confirmation all refuse a phantom state."""
    from upstream_sync.ledger.records import decide_cursor_advance

    space = workspace(backend)
    tracker = FakeBackend()
    real = space.open()
    driver = _driver(real, tracker)
    event = driver.plan(REPO, REF, STREAM, EVENTS).events[0]
    healed = _PoisonedLedger(real, _poisoned_intent({"title": "one"}))

    # (a) verify() must not "remember" a verified state it cannot back with an issue.
    with pytest.raises(BlockedError) as caught:
        _driver(healed, tracker).verify(event)
    assert caught.value.reason == "issue-number-unknown"
    assert tracker.create_calls == 0

    # (b) run()'s verified shortcut must not replay the phantom event either.
    with pytest.raises(BlockedError):
        _driver(healed, tracker).run(REPO, REF, STREAM, EVENTS)
    assert tracker.create_calls == 0
    assert real.get_cursor(REPO, REF, STREAM) is None
    assert real.find_task(TASK) is None

    # (c) a cursor is never confirmed by such an intent.
    cursor = Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1)
    with pytest.raises(StateError):
        decide_cursor_advance(None, cursor, via_intent=_poisoned_intent({"title": "one"}))
    assert real.get_cursor(REPO, REF, STREAM) is None


# --------------------------------------------------------------------------
# U05 review round 6 — F2: the step API reports BLOCKED as BLOCKED (exit 6)
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_step_api_create_on_a_blocked_intent_raises_blocked(workspace: Any, backend: str) -> None:
    space = workspace(backend)
    tracker = FakeBackend()
    ledger = space.open()
    tracker.create_calls = 0
    _book_content_change(ledger, _driver(ledger, tracker), tracker, "verified")
    planned = _driver(space.open(), tracker).plan("Owner/Upstream", REF, "releases", (_changed(),))
    assert [item.task_id for item in planned.events] == [TASK]

    with pytest.raises(BlockedError) as caught:
        _driver(space.open(), tracker).create(planned.events[0])
    assert caught.value.reason == "content-changed"
    assert tracker.create_calls == 0
    blocked = space.open().get_intent(TASK)
    assert blocked.state == "abandoned"
    assert blocked.reason == "content-changed"


def test_u05_decide_abandon_is_a_noop_for_an_already_blocked_intent() -> None:
    """The policy layer of U05R6-F2: re-blocking a blocked intent is a no-op, not an error."""
    from upstream_sync.ledger.records import decide_abandon

    blocked = replace(
        _poisoned_intent({"title": "one"}),
        state="abandoned",
        reason="content-changed",
        issue_number=1,
        verified_at=UTC,
        body_digest="b" * 64,
        observed_digest=digest_value({"title": "EDITED"}),
        blocked_from_state="verified",
    )
    assert decide_abandon(blocked, reason="content-changed") == "noop"
    assert decide_abandon(blocked, reason="create-failed") == "noop"
    # A non-blocked intent still validates the digest it is asked to record.
    pending = replace(blocked, state="pending")
    with pytest.raises(ContractError):
        decide_abandon(pending, reason="content-changed")


# --------------------------------------------------------------------------
# U05 review round 8 — F2: the unfenced put_cursor treats honest verified rows as fine
# --------------------------------------------------------------------------
_THREE_TASKS = ("task-" + "1" * 64, "task-" + "2" * 64, "task-" + "3" * 64)
_THREE_SHAS = ("1" * 40, "2" * 40, "3" * 40)


def _three_honest_events() -> tuple[EventPlan, ...]:
    return tuple(
        EventPlan(
            event_id="commit-range:range",
            task_id=task_id,
            payload={"title": f"event {index}"},
            cursor_sha=sha,
        )
        for index, (task_id, sha) in enumerate(zip(_THREE_TASKS, _THREE_SHAS, strict=True))
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_unfenced_put_cursor_ignores_honest_verified_rows(workspace: Any, backend: str) -> None:
    """A verified row is not a blocker: the explicit re-baseline must be able to move past it."""
    space = workspace(backend)
    tracker = FakeBackend()
    outcome = _driver(space.open(), tracker).run(REPO, REF, STREAM, _three_honest_events())
    assert outcome.created == _THREE_TASKS
    ledger = space.open()
    cursor = ledger.get_cursor(REPO, REF, STREAM)
    assert cursor is not None and cursor.position == 3

    # (a) a raw forward write on the unfenced path succeeds
    forward = Cursor.design(REPO, REF, STREAM, sha="4" * 40, event_id="release:9", position=4)
    assert space.open().put_cursor(REPO, REF, STREAM, forward).position == 4

    # (b) a rewind to an ancestor position succeeds when it is explicitly allowed
    rewind = Cursor.design(REPO, REF, STREAM, sha=_THREE_SHAS[0], event_id="commit-range:range", position=1)
    assert space.open().put_cursor(REPO, REF, STREAM, rewind, allow_rewind=True).position == 1

    # (c) a rewind to a sha that is not an ancestor succeeds too (same position, new content)
    strange = Cursor.design(REPO, REF, STREAM, sha="9" * 40, event_id="commit-range:range", position=1)
    assert space.open().put_cursor(REPO, REF, STREAM, strange, allow_rewind=True).position == 1
    landed = space.open().get_cursor(REPO, REF, STREAM)
    assert landed is not None and landed.sha == "9" * 40


# --------------------------------------------------------------------------
# U05 review round 8 — F3: numbers stay inside the store's range and the taxonomy
# --------------------------------------------------------------------------
@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_lease_seconds_must_be_finite_and_bounded(workspace: Any, backend: str) -> None:
    from upstream_sync.ledger import MAX_LEASE_SECONDS

    space = workspace(backend)
    ledger = space.open()
    for bad in (
        float("nan"),
        float("inf"),
        float("-inf"),
        1e308,
        10**400,
        0,
        -1,
        MAX_LEASE_SECONDS + 1,
        "900",
        True,
    ):
        with pytest.raises(ContractError):
            ledger.acquire_writer("scan", "runner-a", lease_seconds=bad)
    assert ledger.acquire_writer("scan", "runner-a", lease_seconds=MAX_LEASE_SECONDS).epoch == 1
    handle = ledger.acquire_writer("repo:owner/upstream", "runner-a", lease_seconds=60)
    for bad in (float("nan"), float("inf"), 1e308, 10**400, 0, -5, MAX_LEASE_SECONDS + 1):
        with pytest.raises(ContractError):
            handle.renew(bad)
    assert handle.renew(60).expires_at > handle.lease.acquired_at


@pytest.mark.parametrize("backend", BACKENDS)
def test_u05_counts_must_fit_the_store(workspace: Any, backend: str) -> None:
    from upstream_sync.ledger import MAX_COUNT, Cursor

    space = workspace(backend)
    ledger = space.open()
    huge = MAX_COUNT + 1
    with pytest.raises(ContractError):
        ledger.begin_intent(
            TASK,
            event_id="commit-range:range",
            repo=REPO,
            ref=REF,
            stream=STREAM,
            payload={"title": "one"},
            position=huge,
        )
    event = _driver(ledger, FakeBackend()).plan(REPO, REF, STREAM, EVENTS).events[0]
    driver = _driver(ledger, FakeBackend())
    driver.intent(event)
    with pytest.raises(ContractError):
        ledger.mark_intent_creating(TASK, attempt=huge)
    with pytest.raises(ContractError):
        ledger.mark_intent_created(TASK, huge)
    with pytest.raises(ContractError):
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=huge)
    raw = Cursor(
        repo=REPO,
        ref=REF,
        stream=STREAM,
        sha=SHA_1,
        event_id="commit-range:range",
        position=huge,
    )
    with pytest.raises(ContractError):
        ledger.put_cursor(REPO, REF, STREAM, raw)
    assert ledger.get_cursor(REPO, REF, STREAM) is None

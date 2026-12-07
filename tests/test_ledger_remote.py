"""Tests for :class:`~upstream_sync.ledger.remote.RemoteLedger` (task U05).

The remote ledger is exercised through the real :class:`~upstream_sync.github.api.GitHubClient`
against the in-memory fake in ``tests/support/fake_github.py``, so the compare-and-swap path,
the contents-API semantics and the request log are all real code paths.  No socket is opened and
no real credential is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeContent, FakeGitHub, FakeTransport

from upstream_sync.errors import ContractError, PolicyError, StateError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF, GitHubClient, LedgerRef
from upstream_sync.ledger import (
    Cursor,
    CursorRegressionError,
    ExecutorModeError,
    IntentConflictError,
    LeaseConflictError,
    LocalLedger,
    RemoteLedger,
    StoreCorruptionError,
    assert_public_document,
    digest_value,
    encode_document,
)
from upstream_sync.ledger.remote import DOCUMENT_SCHEMA_VERSION

TOKEN = "{{SECRET_u05}}"
STATE_REPO = "Owner/Target"
REPO = "Owner/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
TASK = "task-" + "c" * 64
SHA_1 = "1" * 40
SHA_2 = "2" * 40


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class StoreWrapper:
    """Delegating ``StateStore`` used to inject interference, lag and failures."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
        return self.inner.read_state_ledger(repo, ref=ref)

    def write_state_ledger(self, repo: str, **kwargs: Any) -> Any:
        return self.inner.write_state_ledger(repo, **kwargs)


class InterferingStore(StoreWrapper):
    """Lets a competing writer commit between our read and our write."""

    def __init__(self, inner: Any, interfere: Any, times: int = 1) -> None:
        super().__init__(inner)
        self.interfere = interfere
        self.times = times
        self.calls = 0

    def write_state_ledger(self, repo: str, **kwargs: Any) -> Any:
        self.calls += 1
        if self.times > 0:
            self.times -= 1
            self.interfere()
        return self.inner.write_state_ledger(repo, **kwargs)


class AlwaysConflictingStore(StoreWrapper):
    """Every write loses the race: the ledger must give up after the bound."""

    def __init__(self, inner: Any) -> None:
        super().__init__(inner)
        self.calls = 0

    def write_state_ledger(self, repo: str, **kwargs: Any) -> Any:
        self.calls += 1
        raise StateError("state ledger changed since it was read (CAS conflict)")


class LaggingStore(StoreWrapper):
    """Serves the pre-write document for ``lag`` reads (GitHub's eventual consistency)."""

    def __init__(self, inner: Any, lag: int = 1) -> None:
        super().__init__(inner)
        self.lag = lag
        self._stale: Any = None
        self.reads = 0

    def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
        self.reads += 1
        if self._stale is not None and self.lag > 0:
            self.lag -= 1
            return self._stale
        return self.inner.read_state_ledger(repo, ref=ref)

    def write_state_ledger(self, repo: str, **kwargs: Any) -> Any:
        previous = self.inner.read_state_ledger(repo, ref=kwargs.get("ref", STATE_REF))
        result = self.inner.write_state_ledger(repo, **kwargs)
        self._stale = previous
        return result


def _fake() -> tuple[FakeGitHub, GitHubClient]:
    fake = FakeGitHub()
    fake.add_repo(STATE_REPO)
    client = GitHubClient(TOKEN, transport=FakeTransport(fake), sleep=lambda _delay: None)
    return fake, client


def _ledger(
    client: Any,
    *,
    clock: FakeClock | None = None,
    **options: Any,
) -> RemoteLedger:
    options.setdefault("sleep", lambda _delay: None)
    options.setdefault("cas_backoff", 0.0)
    return RemoteLedger(client, STATE_REPO, clock=clock or FakeClock(), **options)


def _document(fake: FakeGitHub) -> dict[str, Any]:
    content = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content
    return json.loads(content.decode("utf-8"))


def _puts(fake: FakeGitHub) -> int:
    return sum(1 for request in fake.requests if request.method == "PUT")


def _begin(ledger: RemoteLedger, task_id: str = TASK, *, position: int = 1, payload=None):
    return ledger.begin_intent(
        task_id,
        event_id="commit-range:a..b",
        repo=REPO,
        ref=REF,
        stream=STREAM,
        payload=payload if payload is not None else {"title": "synthetic"},
        position=position,
    )


def _verify(ledger: RemoteLedger, task_id: str = TASK) -> None:
    ledger.mark_intent_creating(task_id)
    ledger.mark_intent_created(task_id, 7, "https://github.com/Owner/Target/issues/7")
    ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00.000000Z", "c" * 64)


# --------------------------------------------------------------------------
# document shape and placement
# --------------------------------------------------------------------------
def test_u05_remote_document_lives_only_on_the_state_ref() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    assert ledger.get_cursor(REPO, REF, STREAM) is None
    assert ledger.revision == 0

    _begin(ledger)
    document = _document(fake)
    assert document["schema_version"] == DOCUMENT_SCHEMA_VERSION
    assert document["revision"] == 1
    assert document["executor_mode"] == "cloud"
    assert list(document["intents"]) == [TASK]

    branches = fake.repo(STATE_REPO).branches
    assert STATE_REF in branches
    # The product branch was never touched by the ledger.
    assert fake.repo(STATE_REPO).files.get("main", {}) == {}
    assert all(
        STATE_LEDGER_PATH not in files
        for name, files in fake.repo(STATE_REPO).files.items()
        if name != STATE_REF
    )


def test_u05_remote_state_ref_must_not_be_a_product_branch() -> None:
    _fake_main, client = _fake()
    for ref in ("main", "master", "HEAD", "refs/heads/main"):
        with pytest.raises(ContractError):
            RemoteLedger(client, STATE_REPO, ref=ref)


def test_u05_remote_document_bytes_are_deterministic() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    first = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content
    assert first == encode_document(_document(fake))
    assert first.endswith(b"\n")
    # Key-sorted, compact and stable across a decode/encode round trip.
    assert encode_document(json.loads(first.decode())) == first


def test_u05_remote_never_stores_payloads_or_private_data() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    secret = "gh" + "p_" + "A" * 24  # built at runtime: never a credential-shaped literal
    _begin(ledger, payload={"title": "private upstream diff", "note": secret, "token": secret})
    raw = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8")
    assert "private upstream diff" not in raw
    assert secret not in raw
    assert '"payload"' not in raw
    assert '"title"' not in raw
    # ... but the identity digest of the payload is recorded, so recovery can compare it.
    assert ledger.get_intent(TASK).payload is None
    assert ledger.get_intent(TASK).payload_digest == digest_value(
        {"title": "private upstream diff", "note": secret, "token": secret}
    )


def test_u05_remote_document_policy_fails_closed() -> None:
    document = {
        "schema_version": "1",
        "revision": 1,
        "executor_mode": "cloud",
        "leases": {"scan": {"owner": "x", "token": "y"}},
    }
    with pytest.raises(PolicyError) as caught:
        assert_public_document(document)
    assert "leases.scan.token" in str(caught.value)

    secret = "gh" + "p_" + "B" * 24
    with pytest.raises(PolicyError):
        assert_public_document({"records": {"task-1": {"evidence": {"note": secret}}}})

    forbidden_evidence = "gh" + "o_" + "C" * 24
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    with pytest.raises(PolicyError):
        ledger.record_disposition(TASK, "deferred", evidence={"summary": forbidden_evidence})
    # Nothing was written by the refused call.
    assert ledger.find_task(TASK) is None
    assert ledger.revision == 1
    assert (
        forbidden_evidence not in fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode()
    )


# --------------------------------------------------------------------------
# CAS behaviour
# --------------------------------------------------------------------------
def test_u05_remote_cas_conflict_rereads_and_reapplies() -> None:
    """A lost race must re-apply the mutation on the fresh document, never overwrite it."""
    fake, client = _fake()
    winner = _ledger(client)
    _begin(winner, "task-" + "1" * 64, position=1)

    def interfere() -> None:
        # A competing writer commits a different intent while our write is in flight.
        winner.begin_intent(
            "task-" + "2" * 64,
            event_id="release:2",
            repo=REPO,
            ref=REF,
            stream="releases",
            payload={"title": "other"},
            position=1,
        )

    store = InterferingStore(client, interfere, times=1)
    racer = RemoteLedger(store, STATE_REPO, clock=FakeClock(), sleep=lambda _delay: None)
    racer.begin_intent(
        "task-" + "3" * 64,
        event_id="release:3",
        repo=REPO,
        ref=REF,
        stream="releases",
        payload={"title": "mine"},
        position=2,
    )
    assert store.calls >= 2, "the first write attempt should have lost the CAS race"
    document = _document(fake)
    # Both the interfering writer's intent and ours survived: no last-write-wins.
    assert set(document["intents"]) == {"task-" + "1" * 64, "task-" + "2" * 64, "task-" + "3" * 64}
    assert document["revision"] == 3


def test_u05_remote_cas_conflict_retry_is_bounded() -> None:
    _fake_main, client = _fake()
    store = AlwaysConflictingStore(client)
    sleeps: list[float] = []
    ledger = RemoteLedger(store, STATE_REPO, clock=FakeClock(), sleep=sleeps.append, cas_attempts=3)
    with pytest.raises(StateError) as caught:
        _begin(ledger)
    assert store.calls == 3
    assert len(sleeps) == 2
    assert "cas" in str(caught.value).lower() or "lost" in str(caught.value).lower()


def test_u05_remote_rewind_refused_against_the_reread_document() -> None:
    fake, client = _fake()
    writer = _ledger(client)
    _begin(writer)
    _verify(writer)
    writer.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_2, event_id="commit-range:a..b", position=2),
        via_intent=TASK,
    )
    other = _ledger(client)
    with pytest.raises(CursorRegressionError):
        other.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
        )
    assert _document(fake)["cursors"][f"{REPO}|{REF}|{STREAM}"]["position"] == 2


def test_u05_remote_two_ledgers_race_for_the_same_lease() -> None:
    _fake_main, client = _fake()
    first = _ledger(client)
    second = _ledger(client)
    held = first.acquire_writer("scan", "cloud-runner-a", lease_seconds=600)
    with pytest.raises(LeaseConflictError) as caught:
        second.acquire_writer("scan", "cloud-runner-b", lease_seconds=600)
    assert "cloud-runner-a" in str(caught.value)
    assert held.fence and held.epoch == 1
    assert held.release() is True


def test_u05_remote_lease_takeover_is_visible_and_does_not_bump_revision() -> None:
    fake, client = _fake()
    clock = FakeClock()
    first = _ledger(client, clock=clock)
    _begin(first)
    revision = first.revision
    held = first.acquire_writer("repo:owner/target", "runner-a", lease_seconds=60)
    assert first.revision == revision
    assert held.took_over is False

    clock.advance(120)
    second = _ledger(client, clock=clock)
    taken = second.acquire_writer("repo:owner/target", "runner-b", lease_seconds=60)
    assert taken.took_over is True
    assert taken.previous_owner == "runner-a"
    assert taken.epoch == held.epoch + 1
    assert held.release() is False, "a stale fence must not release someone else's lease"
    assert taken.release() is True
    assert first.revision == revision
    assert _document(fake)["lease_epoch"] == 3


def test_u05_remote_lease_acquire_creates_the_document_on_demand() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    held = ledger.acquire_writer("scan", "solo", lease_seconds=60)
    assert STATE_REF in fake.repo(STATE_REPO).branches
    document = _document(fake)
    assert document["revision"] == 0  # leases are coordination, not content
    assert list(document["leases"]) == ["scan"]
    held.release()


# --------------------------------------------------------------------------
# idempotency and revision
# --------------------------------------------------------------------------
def test_u05_remote_idempotent_replay_writes_nothing() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    first = _begin(ledger)
    puts = _puts(fake)
    revision = ledger.revision

    assert _begin(ledger) == first
    assert ledger.revision == revision
    assert _puts(fake) == puts, "an idempotent replay must not create a commit"

    _verify(ledger)
    ledger.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
        via_intent=TASK,
    )
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
    puts = _puts(fake)
    ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
    ledger.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
        via_intent=TASK,
    )
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
    assert _puts(fake) == puts


def test_u05_remote_revision_is_monotone() -> None:
    _fake_main, client = _fake()
    ledger = _ledger(client)
    seen = [ledger.revision]
    _begin(ledger)
    seen.append(ledger.revision)
    ledger.mark_intent_creating(TASK)
    seen.append(ledger.revision)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    seen.append(ledger.revision)
    ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
    seen.append(ledger.revision)
    ledger.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
        via_intent=TASK,
    )
    seen.append(ledger.revision)
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:a..b"})
    seen.append(ledger.revision)
    assert seen == [0, 1, 2, 3, 4, 5, 6]


def test_u05_remote_identical_id_different_digest_is_refused() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger, payload={"title": "first"})
    with pytest.raises(IntentConflictError):
        _begin(ledger, payload={"title": "second"})
    assert _document(fake)["revision"] == 1


def test_u05_remote_double_create_is_detected() -> None:
    _fake_main, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    with pytest.raises(IntentConflictError):
        ledger.mark_intent_created(TASK, 8, "https://github.com/Owner/Target/issues/8")


# --------------------------------------------------------------------------
# integrity and failure handling
# --------------------------------------------------------------------------
def test_u05_remote_corrupt_document_is_refused() -> None:
    cases = {
        "unknown-version": {"schema_version": "2"},
        "bad-cursor-digest": {
            "cursors": {
                f"{REPO}|{REF}|{STREAM}": {
                    "sha": SHA_1,
                    "event_id": "e1",
                    "position": 1,
                    "updated_at": "2024-01-01T00:00:00.000000Z",
                    "digest": "0" * 64,
                }
            }
        },
        "unknown-section": {"unknown": {}},
    }
    for name, patch in cases.items():
        fake, client = _fake()
        ledger = _ledger(client)
        _begin(ledger)
        document = _document(fake)
        document.update(patch)
        _write_document(fake, encode_document(document))
        with pytest.raises(StoreCorruptionError):
            _ = ledger.revision
        assert name  # keep the parametrisation readable in the failure message

    # Duplicate keys are rejected by the strict loader, not silently last-wins.
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _write_document(fake, b'{"schema_version": "1", "revision": 0, "revision": 1}')
    with pytest.raises(StoreCorruptionError):
        _ = ledger.revision


def _write_document(fake: FakeGitHub, content: bytes) -> None:
    repo = fake.repo(STATE_REPO)
    sha = hashlib.sha256(b"blob:" + content).hexdigest()[:40]
    repo.files.setdefault(STATE_REF, {})[STATE_LEDGER_PATH] = FakeContent(sha=sha, content=content)


def test_u05_remote_executor_mode_mismatch_is_refused() -> None:
    _fake_main, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    local_mode = RemoteLedger(
        client, STATE_REPO, executor_mode="local", clock=FakeClock(), sleep=lambda _d: None
    )
    with pytest.raises(ExecutorModeError):
        _ = local_mode.revision


def test_u05_remote_local_and_remote_ledgers_are_not_interchangeable(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite"
    local = LocalLedger(path, clock=FakeClock())
    assert local.executor_mode == "local"
    local.close()
    # Re-opening the same store in the other mode is refused by the store itself.
    with pytest.raises(ExecutorModeError):
        LocalLedger(path, executor_mode="cloud", clock=FakeClock()).close()


def test_u05_remote_tolerates_a_lagging_replica_after_its_own_write() -> None:
    """A read that has not caught up with our verification must be retried, not misread."""
    fake, client = _fake()
    store = LaggingStore(client, lag=2)
    sleeps: list[float] = []
    ledger = RemoteLedger(store, STATE_REPO, clock=FakeClock(), sleep=sleeps.append, cas_attempts=5)
    _begin(ledger)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
    cursor = ledger.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
        via_intent=TASK,
    )
    assert cursor.position == 1
    assert sleeps, "the stale read should have been retried"
    assert _document(fake)["cursors"][f"{REPO}|{REF}|{STREAM}"]["position"] == 1


def test_u05_remote_gives_up_when_the_replica_never_catches_up() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    frozen_content = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content

    class StuckStore(StoreWrapper):
        def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
            entry = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH]
            return LedgerRef(ref=ref, sha=entry.sha, content=frozen_content)

    stuck = RemoteLedger(
        StuckStore(client), STATE_REPO, clock=FakeClock(), sleep=lambda _d: None, cas_attempts=2
    )
    with pytest.raises(StateError) as caught:
        stuck.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:a..b", position=1),
            via_intent=TASK,
        )
    assert "catch up" in str(caught.value) or "replica" in str(caught.value)


def test_u05_remote_b64_content_is_utf8_json_with_trailing_newline() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    request = [item for item in fake.requests if item.method == "PUT"][-1]
    body = request.json()
    decoded = base64.b64decode(body["content"], validate=True)
    assert decoded.endswith(b"\n")
    assert json.loads(decoded.decode("utf-8"))["schema_version"] == DOCUMENT_SCHEMA_VERSION
    assert body["branch"] == STATE_REF
    assert body.get("sha") is None  # first write creates the document

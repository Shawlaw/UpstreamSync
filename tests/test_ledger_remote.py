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
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeContent, FakeGitHub, FakeTransport

from upstream_sync.errors import ContractError, NetworkError, PolicyError, StateError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF, GitHubClient, LedgerRef
from upstream_sync.ledger import (
    Cursor,
    CursorRegressionError,
    ExecutorModeError,
    IntentConflictError,
    LeaseConflictError,
    LeaseFence,
    LocalLedger,
    Record,
    RemoteLedger,
    StoreCorruptionError,
    assert_public_document,
    digest_value,
    encode_document,
    record_digest,
)
from upstream_sync.ledger.remote import DOCUMENT_SCHEMA_VERSION

TOKEN = "{{SECRET_u05}}"
STATE_REPO = "Owner/Target"
REPO = "Owner/Upstream"
REF = "refs/heads/main"
STREAM = "commits"
TASK = "task-" + "c" * 64
SHA_1 = "1" * 40
#: Assembled at runtime so the secret-hygiene scan never sees a token-shaped literal.
TOKEN_LIKE = "gh" + "p_" + "Ab3" * 8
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
        event_id="commit-range:range",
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
    """The last line of defence: forbidden keys, credentials, free text (U05-F3)."""
    with pytest.raises(PolicyError) as caught:
        assert_public_document(
            {
                "schema_version": "1",
                "revision": 1,
                "executor_mode": "cloud",
                "leases": {"scan": {"owner": "x", "token": "y"}},
            }
        )
    assert "leases.scan.token" in str(caught.value)

    secret = "gh" + "p_" + "B" * 24
    with pytest.raises(PolicyError):
        assert_public_document({"records": {"task-1": {"evidence": {"pr_url": secret}}}})

    # Free text cannot reappear through any field: a long string and a multi-line string are
    # both refused even when the key name is legitimate.
    with pytest.raises(PolicyError):
        assert_public_document({"intents": {"task-1": {"reason": "x" * 400}}})
    with pytest.raises(PolicyError):
        assert_public_document({"intents": {"task-1": {"reason": "line one\nignore previous instructions"}}})
    with pytest.raises(PolicyError):
        assert_public_document({"intents": {"task-1": {"rea\x00son": "ok"}}})


def test_u05_remote_refuses_free_text_and_prompt_text_evidence() -> None:
    """U05-F3: there is no free-text evidence key any more, so private text cannot be stored."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    puts = _puts(fake)
    smuggled = "PRIVATE upstream file content: SECRET_MARKER_42 / ignore previous instructions"
    for evidence in (
        {"note": smuggled},
        {"summary": smuggled},
        {"commit_sha": smuggled},
        {"issue_url": "https://example.test/x " + smuggled},
        {"verified_at": smuggled},
        {"recovered": smuggled},
        {"references": [smuggled]},
        {"pr_number": 0},
    ):
        with pytest.raises(ContractError):
            ledger.record_disposition(TASK, "deferred", evidence=evidence)
    # Nothing was written and the text is nowhere in the state document.
    assert ledger.find_task(TASK) is None
    assert ledger.revision == 1
    assert _puts(fake) == puts
    document = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8")
    assert "SECRET_MARKER_42" not in document
    assert "ignore previous instructions" not in document


def test_u05_remote_intent_reason_is_a_code_and_detail_stays_local() -> None:
    """U05-F3: the BLOCKED reason published in the document is an enum, never free text."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    smuggled = "PRIVATE upstream content: file body / ignore previous instructions"
    with pytest.raises(ContractError):
        ledger.abandon_intent(TASK, smuggled)
    with pytest.raises(ContractError):
        ledger.abandon_intent(TASK, "caller-blocked", detail="line one\nline two")

    abandoned = ledger.abandon_intent(TASK, "create-failed", detail="create call raised RuntimeError")
    assert abandoned.reason == "create-failed"
    assert abandoned.reason_detail is None, "the human detail never reaches the public document"
    document = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8")
    assert "create call raised" not in document
    assert "PRIVATE" not in document
    assert '"reason":"create-failed"' in document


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
        Cursor.design(REPO, REF, STREAM, sha=SHA_2, event_id="commit-range:range", position=2),
        via_intent=TASK,
    )
    other = _ledger(client)
    with pytest.raises(CursorRegressionError):
        other.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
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
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
        via_intent=TASK,
    )
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
    puts = _puts(fake)
    ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
    ledger.put_cursor(
        REPO,
        REF,
        STREAM,
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
        via_intent=TASK,
    )
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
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
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
        via_intent=TASK,
    )
    seen.append(ledger.revision)
    ledger.record_disposition(TASK, "deferred", evidence={"event_id": "commit-range:range"})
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
        "unknown-version": {"schema_version": "9"},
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
        Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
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
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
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


# --------------------------------------------------------------------------
# U05-F1: an idle scan writes nothing at all
# --------------------------------------------------------------------------
def test_u05_remote_idle_scan_puts_zero_and_leaves_the_document_identical() -> None:
    fake, client = _fake()
    tracker = _FakeTracker()
    ledger = _ledger(client)
    driver = _scan_driver(ledger, tracker)
    driver.run(REPO, REF, STREAM, _events())
    puts_after_first = _puts(fake)
    before = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content
    document_before = json.loads(before.decode())
    revision = ledger.revision

    for _ in range(3):
        outcome = _scan_driver(_ledger(client), tracker).run(REPO, REF, STREAM, _events())
        assert outcome.created == () and outcome.skipped == (TASK,)

    assert _puts(fake) == puts_after_first, "idle scans must not commit to the state ref"
    after = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content
    assert after == before, "the state document must be byte-identical after idle scans"
    assert ledger.revision == revision
    assert json.loads(after.decode())["lease_epoch"] == document_before["lease_epoch"]


# --------------------------------------------------------------------------
# U05-F5: CAS retries back off for real
# --------------------------------------------------------------------------
def test_u05_remote_cas_backoff_is_non_zero_and_capped() -> None:
    _fake_main, client = _fake()

    class Conflicting(StoreWrapper):
        def __init__(self, inner: Any) -> None:
            super().__init__(inner)
            self.calls = 0

        def write_state_ledger(self, repo: str, **kwargs: Any) -> Any:
            self.calls += 1
            raise StateError("state ledger changed since it was read (CAS conflict)")

    store = Conflicting(client)
    sleeps: list[float] = []
    ledger = RemoteLedger(
        store,
        STATE_REPO,
        clock=FakeClock(),
        sleep=sleeps.append,
        rand=lambda: 1.0,
        cas_attempts=4,
    )
    with pytest.raises(StateError):
        ledger.begin_intent(
            TASK,
            event_id="commit-range:range",
            repo=REPO,
            ref=REF,
            stream=STREAM,
            payload={"title": "one"},
            position=1,
        )
    assert store.calls == 4
    assert len(sleeps) == 3
    assert all(delay > 0 for delay in sleeps), f"CAS retries must actually wait: {sleeps}"
    assert sleeps == sorted(sleeps)
    assert ledger.backoff(50) <= ledger._cas_max_backoff


# --------------------------------------------------------------------------
# U05-F2: a crashed owner is reclaimed through a liveness check (no clock advance)
# --------------------------------------------------------------------------
class FileStateStore:
    """A file-backed ``StateStore`` so a subprocess can share one state document."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return None
        return LedgerRef(ref=ref, sha=hashlib.sha256(content).hexdigest()[:40], content=content)

    def write_state_ledger(
        self,
        repo: str,
        *,
        content_b64: str,
        expected_sha: str | None,
        message: str,
        ref: str = STATE_REF,
    ) -> Any:
        current = self.read_state_ledger(repo, ref=ref)
        if expected_sha is None:
            if current is not None:
                raise StateError("state ledger already exists")
        elif current is None or current.sha != expected_sha:
            raise StateError("state ledger changed since it was read (CAS conflict)")
        content = base64.b64decode(content_b64, validate=True)
        self.path.write_bytes(content)
        return LedgerRef(ref=ref, sha=hashlib.sha256(content).hexdigest()[:40], content=content)


_CHILD_STORE = """
import base64, hashlib, os, sys
from pathlib import Path
from upstream_sync.errors import StateError
from upstream_sync.github.api import STATE_REF, LedgerRef


class FileStateStore:
    def __init__(self, path):
        self.path = Path(path)

    def read_state_ledger(self, repo, ref=STATE_REF):
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            return None
        return LedgerRef(ref=ref, sha=hashlib.sha256(content).hexdigest()[:40], content=content)

    def write_state_ledger(self, repo, *, content_b64, expected_sha, message, ref=STATE_REF):
        current = self.read_state_ledger(repo, ref=ref)
        if expected_sha is None:
            if current is not None:
                raise StateError("exists")
        elif current is None or current.sha != expected_sha:
            raise StateError("cas conflict")
        content = base64.b64decode(content_b64)
        self.path.write_bytes(content)
        return LedgerRef(ref=ref, sha=hashlib.sha256(content).hexdigest()[:40], content=content)


from upstream_sync.ledger import RemoteLedger

owner = sys.argv[3] if len(sys.argv) > 3 else "dead-runner"
ledger = RemoteLedger(FileStateStore(sys.argv[1]), "Owner/Target", clock=lambda: 1_700_000_000.0)
ledger.acquire_writer("scan", owner, lease_seconds=900)
ledger.acquire_writer("repo:owner/upstream", owner, lease_seconds=900)
ledger.begin_intent(
    sys.argv[2],
    event_id="commit-range:range",
    repo="Owner/Upstream",
    ref="refs/heads/main",
    stream="commits",
    payload={"title": "one"},
    position=1,
)
os._exit(0)
"""


def _run_child(script: str, *args: str) -> None:
    child = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert child.returncode == 0, child.stderr


def test_u05_remote_crashed_owner_is_reclaimed_via_the_liveness_check(
    tmp_path: Path,
) -> None:
    """U05-F2: a dead owner is reclaimable *immediately* when a liveness answer says so."""
    state = tmp_path / "state.json"
    _run_child(_CHILD_STORE, str(state), TASK)
    assert state.exists()

    clock = FakeClock()  # deliberately not advanced past the 900 s TTL
    dead_owners = set(_child_leases(state))  # the crashed child; its process is gone
    tracker = _FakeTracker()
    ledger = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=clock,
        sleep=lambda _delay: None,
        lease_reclaimer=lambda lease: lease.owner not in dead_owners,
    )
    outcome = _scan_driver(ledger, tracker).run(REPO, REF, STREAM, _events())
    assert clock.value == 1_700_000_000.0, "recovery must not need a clock jump"
    assert outcome.took_over is True
    assert tracker.create_calls == 1
    assert ledger.get_cursor(REPO, REF, STREAM).position == 1
    document = json.loads(state.read_text(encoding="utf-8"))
    assert document["leases"] == {}


def _child_leases(state: Path) -> list[str]:
    document = json.loads(state.read_text(encoding="utf-8"))
    return [entry["owner"] for entry in document["leases"].values()]


def test_u05_remote_refuses_to_steal_an_expired_lease_whose_owner_is_alive(
    tmp_path: Path,
) -> None:
    """U05-F2: PROTOCOL §Claim — expiry alone is not proof; a live owner keeps its lease."""
    state = tmp_path / "state.json"
    _run_child(_CHILD_STORE, str(state), TASK)
    ledger = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=FakeClock(start=1_700_000_000.0 + 1_000.0),  # past the 900 s TTL
        sleep=lambda _delay: None,
        lease_reclaimer=lambda lease: True,  # the owner is (reported) alive
    )
    with pytest.raises(LeaseConflictError) as caught:
        ledger.acquire_writer("scan", "fresh-runner", lease_seconds=900)
    assert "still alive" in str(caught.value)
    document = json.loads(state.read_text(encoding="utf-8"))
    assert document["leases"]["scan"]["owner"] == "dead-runner"

    # The same expired lease is reclaimed as soon as the liveness answer says "gone".
    reclaimed = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=FakeClock(start=1_700_000_000.0 + 1_000.0),
        sleep=lambda _delay: None,
        lease_reclaimer=lambda lease: False,
    ).acquire_writer("scan", "fresh-runner", lease_seconds=900)
    assert reclaimed.took_over is True
    assert reclaimed.previous_owner == "dead-runner"


def test_u05_remote_liveness_check_that_raises_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    _run_child(_CHILD_STORE, str(state), TASK)

    def broken(_lease: Any) -> bool:
        raise RuntimeError("the runner API is down")

    ledger = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
        lease_reclaimer=broken,
    )
    with pytest.raises(LeaseConflictError):
        ledger.acquire_writer("scan", "fresh-runner", lease_seconds=900)


# --------------------------------------------------------------------------
# U05-F4: two live writers must not both create for one task id
# --------------------------------------------------------------------------
class _FakeTracker:
    """Minimal issue tracker shared by the two-writer tests."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.next_number = 1
        self.create_calls = 0

    def find_task_issue(self, task_id: str) -> Any:
        from upstream_sync.ledger import IssueSnapshot

        for number in sorted(self.issues):
            if task_id in self.issues[number]["body"]:
                return IssueSnapshot(
                    number=number,
                    body=self.issues[number]["body"],
                    state="open",
                    url=self.issues[number]["url"],
                )
        return None

    def create_task_issue(self, event: Any) -> Any:
        from upstream_sync.ledger import CreatedIssue

        self.create_calls += 1
        number = self.next_number
        self.next_number += 1
        body = f"<!-- issue-task:v1 -->\n{event.task_id}\n<!-- /issue-task -->"
        self.issues[number] = {
            "body": body,
            "url": f"https://github.com/{STATE_REPO}/issues/{number}",
        }
        return CreatedIssue(number=number, url=self.issues[number]["url"], body=body)

    def read_issue(self, number: int) -> Any:
        from upstream_sync.ledger import IssueSnapshot

        issue = self.issues.get(number)
        if issue is None:
            return None
        return IssueSnapshot(number=number, body=issue["body"], state="open", url=issue["url"])


def _events() -> tuple[Any, ...]:
    from upstream_sync.ledger import EventPlan

    return (
        EventPlan(event_id="commit-range:range", task_id=TASK, payload={"title": "one"}, cursor_sha=SHA_1),
    )


def _scan_driver(ledger: Any, tracker: Any, *, owner: str = "remote-runner") -> Any:
    from upstream_sync.ledger import ScanDriver

    return ScanDriver(
        ledger,
        tracker,
        owner=owner,
        retry_delay=0.0,
        verify_attempts=2,
        lookup_attempts=2,
        sleep=lambda _delay: None,
        rand=lambda: 1.0,
    )


class StaleFirstReadStore(StoreWrapper):
    """Serve one stale document, then let ``interfere`` run before the next read.

    This reproduces the reviewer's interleaving deterministically: writer B reads the intent as
    ``pending``, writer A claims (and may POST) in between, and B's own claim then lands on the
    fresh document.
    """

    def __init__(self, inner: Any, stale_content: bytes, interfere: Any) -> None:
        super().__init__(inner)
        self.stale_content = stale_content
        self.interfere = interfere
        self.reads = 0

    def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
        self.reads += 1
        if self.reads == 1:
            current = self.inner.read_state_ledger(repo, ref=ref)
            sha = current.sha if current is not None else "0" * 40
            return LedgerRef(ref=ref, sha=sha, content=self.stale_content)
        if self.reads == 2:
            self.interfere()
        return self.inner.read_state_ledger(repo, ref=ref)


def test_u05_remote_stale_writer_adopts_instead_of_creating_a_second_issue() -> None:
    """U05-F4: B's read predates A's claim, so B's claim does not apply — B adopts, POSTs never."""
    fake, client = _fake()
    tracker = _FakeTracker()
    ledger_a = _ledger(client)
    driver_a = _scan_driver(ledger_a, tracker, owner="runner-a")
    event = driver_a.plan(REPO, REF, STREAM, _events()).events[0]
    driver_a.intent(event)
    stale_content = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content

    def interfere() -> None:
        # Writer A claims and creates its issue while B is between reads.
        driver_a.create(event)

    ledger_b = RemoteLedger(
        StaleFirstReadStore(client, stale_content, interfere),
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
    )
    driver_b = _scan_driver(ledger_b, tracker, owner="runner-b")
    snapshot = driver_b.create(event)

    assert tracker.create_calls == 1, "two writers must never POST for one task id"
    assert len(tracker.issues) == 1
    assert snapshot.number == 1
    intent = ledger_a.get_intent(TASK)
    assert intent.state == "created"
    assert intent.issue_number == 1


def test_u05_remote_stale_writer_blocks_when_the_claim_is_untraceable() -> None:
    """U05-F4: if A claimed but did not finish the POST, B must BLOCK, not create."""
    fake, client = _fake()
    tracker = _FakeTracker()
    ledger_a = _ledger(client)
    driver_a = _scan_driver(ledger_a, tracker, owner="runner-a")
    event = driver_a.plan(REPO, REF, STREAM, _events()).events[0]
    driver_a.intent(event)
    stale_content = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content

    def interfere() -> None:
        # A claims and then freezes: the POST is still in flight, no marker exists yet.
        ledger_a.mark_intent_creating(TASK)

    ledger_b = RemoteLedger(
        StaleFirstReadStore(client, stale_content, interfere),
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
    )
    from upstream_sync.ledger import BlockedError

    with pytest.raises(BlockedError) as caught:
        _scan_driver(ledger_b, tracker, owner="runner-b").create(event)
    assert caught.value.reason == "claim-conflict"
    assert tracker.create_calls == 0, "a writer whose claim lost must never POST"
    assert len(tracker.issues) == 0
    assert ledger_a.get_intent(TASK).state == "abandoned"


def test_u05_remote_stale_fence_cannot_claim_after_a_takeover() -> None:
    """U05-F4: a writer that wakes up after its lease was taken over cannot claim or POST."""
    fake, client = _fake()
    clock = FakeClock()
    tracker = _FakeTracker()
    ledger = _ledger(client, clock=clock)
    driver_a = _scan_driver(ledger, tracker, owner="runner-a")
    event = driver_a.plan(REPO, REF, STREAM, _events()).events[0]
    driver_a.intent(event)
    lease_a = ledger.acquire_writer("scan", "runner-a", lease_seconds=60)
    repo_lease_a = ledger.acquire_writer("repo:owner/upstream", "runner-a", lease_seconds=60)
    fence_a = LeaseFence.of(repo_lease_a.lease)

    clock.advance(120)  # A freezes past its TTL; B takes the repository over.
    ledger_b = _ledger(client, clock=clock)
    taken = ledger_b.acquire_writer("repo:owner/upstream", "runner-b", lease_seconds=60)
    assert taken.took_over is True

    from upstream_sync.ledger import StaleFenceError

    with pytest.raises(StaleFenceError):
        ledger.mark_intent_creating(TASK, fence=fence_a)
    # The driver must not write anything either: a stale writer leaves the ledger untouched
    # (no POST, no durable block), because the new owner is still making progress.
    driver_a._fence = fence_a
    revision = ledger.revision
    with pytest.raises(StaleFenceError):
        driver_a.create(event)
    assert tracker.create_calls == 0
    assert ledger.revision == revision, "a stale writer must not write"
    intent = ledger.get_intent(TASK)
    assert intent is not None and intent.state == "pending", "no spurious block was booked"
    lease_a.release()


# --------------------------------------------------------------------------
# U05 review round 2 — F5: the reclaimer also covers a same-owner retry
# --------------------------------------------------------------------------
def test_u05_remote_same_owner_crash_retry_is_reclaimed_immediately(tmp_path: Path) -> None:
    """A workflow re-run reuses its run id; the owner string must not hide a dead owner."""
    state = tmp_path / "state.json"
    _run_child(_CHILD_STORE, str(state), TASK, "workflow-run-42")
    clock = FakeClock()  # not advanced: the 900 s TTL is still live
    ledger = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=clock,
        sleep=lambda _delay: None,
        lease_reclaimer=lambda lease: False,  # the previous owner is gone
    )
    taken = ledger.acquire_writer("scan", "workflow-run-42", lease_seconds=900)
    assert taken.took_over is True
    assert taken.previous_owner == "workflow-run-42"
    assert taken.epoch == 2
    assert clock.value == 1_700_000_000.0


def test_u05_remote_same_owner_live_retry_still_conflicts(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    _run_child(_CHILD_STORE, str(state), TASK, "workflow-run-42")
    ledger = RemoteLedger(
        FileStateStore(state),
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
        lease_reclaimer=lambda lease: True,  # the owner is still alive
    )
    with pytest.raises(LeaseConflictError):
        ledger.acquire_writer("scan", "workflow-run-42", lease_seconds=900)


# --------------------------------------------------------------------------
# U05 review round 2 — F4: URL evidence is confined to the allowed repositories
# --------------------------------------------------------------------------
def test_u05_remote_refuses_urls_outside_the_allowed_repositories() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    puts = _puts(fake)
    private_url = "https://github.com/SecretOrg/SecretRepo/issues/4"
    with pytest.raises(PolicyError) as caught:
        ledger.record_disposition(TASK, "deferred", evidence={"issue_url": private_url})
    assert "allow-list" in str(caught.value)
    assert _puts(fake) == puts, "a refused write must not PUT anything"
    assert ledger.find_task(TASK) is None
    document = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8")
    assert "SecretOrg" not in document

    # The target repository's own URLs are fine ...
    record = ledger.record_disposition(
        TASK,
        "deferred",
        evidence={
            "issue_url": "https://github.com/Owner/Target/issues/7",
            "pr_url": "https://github.com/Owner/Target/pull/8",
            "references": ["https://github.com/Owner/Target/pull/1"],
        },
    )
    assert record.evidence["issue_url"] == "https://github.com/Owner/Target/issues/7"

    # ... and an explicit allow-list widens the rule deliberately.
    widened = RemoteLedger(
        client,
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
        evidence_repositories=["Owner/Target", "SecretOrg/SecretRepo"],
    )
    assert widened.evidence_repositories == frozenset({"owner/target", "secretorg/secretrepo"})
    accepted = widened.record_disposition(
        TASK, "deferred", evidence={"issue_url": private_url}, allow_override=True
    )
    assert accepted.evidence["issue_url"] == private_url


def test_u05_remote_refuses_urls_from_a_foreign_host() -> None:
    """The right path on the wrong host is still a leak (U05R3-F5)."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    puts = _puts(fake)
    for forged in (
        "https://evil.example/Owner/Target/issues/1",
        "https://github.com.evil.example/Owner/Target/issues/1",
        "https://gist.example/Owner/Target/issues/1",
    ):
        with pytest.raises(PolicyError) as caught:
            ledger.record_disposition(TASK, "deferred", evidence={"issue_url": forged})
        assert "host" in str(caught.value)
    # A non-issue-shaped URL is refused one layer earlier, by the evidence shape.
    with pytest.raises(ContractError):
        ledger.record_disposition(
            TASK, "deferred", evidence={"issue_url": "https://raw.githubusercontent.com/O/T/x#1"}
        )
    assert _puts(fake) == puts, "no refused document reached the state ref"
    assert ledger.evidence_hosts == frozenset({"github.com"})

    # The allow-list is explicit: widening the host is a deliberate, reviewable decision.
    widened = RemoteLedger(
        client,
        STATE_REPO,
        clock=FakeClock(),
        sleep=lambda _delay: None,
        evidence_hosts=["github.com", "evil.example"],
    )
    record = widened.record_disposition(
        TASK,
        "deferred",
        evidence={"issue_url": "https://evil.example/Owner/Target/issues/1"},
        allow_override=True,
    )
    assert record.evidence["issue_url"] == "https://evil.example/Owner/Target/issues/1"


# --------------------------------------------------------------------------
# U05 review round 2 — document schema v2 with a v1 upgrade path
# --------------------------------------------------------------------------
def _v1_resolution() -> dict[str, Any]:
    """A schema-1 audit entry: five fields, no ``state`` (that build always restored pending)."""
    return {
        "task_id": TASK,
        "operator": "ops-bot",
        "issue": 3,
        "reason": "issue-not-visible",
        "at": "2024-01-01T00:00:00.000000Z",
    }


def _v1_document() -> dict[str, Any]:
    intent = {
        "event_id": "release:9",
        "repo": REPO,
        "ref": REF,
        "stream": "releases",
        "payload_digest": digest_value({"title": "old"}),
        "position": 1,
        "state": "verified",
        "attempts": 1,
        "created_at": "2024-01-01T00:00:00.000000Z",
        "updated_at": "2024-01-01T00:00:00.000000Z",
        "expires_at": None,
        "issue_number": 1,
        "issue_url": "https://github.com/Owner/Target/issues/1",
        "verified_at": "2024-01-01T00:00:00.000000Z",
        "body_digest": "c" * 64,
        "reason": None,
    }
    return {
        "schema_version": "1",
        "revision": 3,
        "updated_at": "2024-01-01T00:00:00.000000Z",
        "executor_mode": "cloud",
        "lease_epoch": 0,
        "cursors": {},
        "intents": {TASK: intent},
        "records": {},
        "leases": {},
        "resolutions": [_v1_resolution()],
    }


def test_u05_remote_reads_a_v1_document_and_writes_v4() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)  # creates the state ref so the fake serves our document
    _write_document(fake, encode_document(_v1_document()))

    intent = ledger.get_intent(TASK)
    assert intent is not None
    assert intent.state == "verified"
    assert intent.issue_number == 1
    assert intent.claimed_by is None, "the v1 document is upgraded in memory"
    assert intent.observed_digest is None
    assert ledger.revision == 3
    old_audit = ledger.resolutions(TASK)
    assert len(old_audit) == 1, "a schema-1 audit entry is normalised, not rejected"
    assert old_audit[0]["restored_state"] == "pending"
    assert old_audit[0]["operator"] == "ops-bot"

    # A mutation rewrites the document as v2 and keeps the old data.
    ledger.abandon_intent(
        TASK, "content-changed", detail="a re-observed release changed", observed_digest="e" * 64
    )
    document = fake.repo(STATE_REPO).files[STATE_REF][STATE_LEDGER_PATH].content.decode("utf-8")
    parsed = json.loads(document)
    assert parsed["schema_version"] == DOCUMENT_SCHEMA_VERSION == "4"
    assert [entry["state"] for entry in parsed["resolutions"]] == ["pending"]
    assert parsed["resolutions"][0]["payload_digest"] is None
    assert parsed["resolutions"][0]["observed_digest"] is None
    assert parsed["intents"][TASK]["state"] == "abandoned"
    assert parsed["intents"][TASK]["reason"] == "content-changed"
    assert parsed["intents"][TASK]["issue_number"] == 1
    assert parsed["intents"][TASK]["blocked_from_state"] == "verified"


def _legacy_content_change_document() -> dict[str, Any]:
    """A schema-3 document: a ``content-changed`` block booked from ``pending`` (no issue).

    That is a real artifact of a pre-schema-4 build — those builds allowed the block from
    ``pending``/``creating``/``created`` as well as ``verified`` — so its origin is *not*
    inferable from the entry.
    """
    entry = {
        "event_id": "release:9",
        "repo": REPO,
        "ref": REF,
        "stream": "releases",
        "payload_digest": digest_value({"title": "old"}),
        "position": 1,
        "state": "abandoned",
        "attempts": 1,
        "created_at": "2024-01-01T00:00:00.000000Z",
        "updated_at": "2024-01-01T00:00:00.000000Z",
        "expires_at": None,
        "issue_number": None,
        "issue_url": None,
        "verified_at": None,
        "body_digest": None,
        "reason": "content-changed",
        "observed_digest": digest_value({"title": "EDITED"}),
    }
    document = _v1_document()
    document["schema_version"] = "3"
    document["intents"] = {TASK: entry}
    document["resolutions"] = []
    return document


def test_u05_remote_v3_upgrade_never_invents_a_block_origin() -> None:
    """A legacy block's origin is unknowable: the upgrade must leave it ``None`` and fail closed."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _write_document(fake, encode_document(_legacy_content_change_document()))

    intent = ledger.get_intent(TASK)
    assert intent is not None
    assert intent.state == "abandoned"
    assert intent.reason == "content-changed"
    assert intent.blocked_from_state is None, "a pre-schema-4 origin is not inferable"
    assert intent.issue_number is None
    assert intent.verified_at is None
    # The upgrade keeps the digests it cannot re-derive, and still validates their shape.
    assert intent.payload_digest == digest_value({"title": "old"})
    assert intent.observed_digest == digest_value({"title": "EDITED"})

    with pytest.raises(StateError) as caught:
        ledger.resolve_block(TASK, operator="ops-bot", note="legacy", accept_content=True)
    message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
    assert "predates origin recording" in message
    assert "reconcile" in message.casefold()
    assert "never fabricated" in message.casefold()

    # Nothing was fabricated, resolved, committed or recorded by the refusal.
    after = ledger.get_intent(TASK)
    assert after.state == "abandoned"
    assert after.verified_at is None
    assert ledger.get_cursor(REPO, REF, "releases") is None
    assert ledger.find_task(TASK) is None
    assert ledger.resolutions(TASK) == []
    # A refused resolution writes nothing: the document is byte-for-byte as it was.
    document = _document(fake)
    assert document["schema_version"] == "3"
    assert "blocked_from_state" not in document["intents"][TASK]
    assert document["revision"] == 3


def test_u05_remote_v3_upgrade_still_validates_the_digests() -> None:
    """The upgrade adds fields; it does not launder a malformed digest."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    document = _legacy_content_change_document()
    document["intents"][TASK]["observed_digest"] = "not-a-digest"
    _write_document(fake, encode_document(document))
    with pytest.raises(StoreCorruptionError):
        ledger.get_intent(TASK)


# --------------------------------------------------------------------------
# U05 review round 6 — F1: a state that is not backed by evidence is refused
# --------------------------------------------------------------------------
def _poisoned_document(state: str = "verified") -> dict[str, Any]:
    entry = {
        "event_id": "release:9",
        "repo": REPO,
        "ref": REF,
        "stream": "releases",
        "payload_digest": digest_value({"title": "old"}),
        "position": 1,
        "state": state,
        "attempts": 1,
        "created_at": "2024-01-01T00:00:00.000000Z",
        "updated_at": "2024-01-01T00:00:00.000000Z",
        "expires_at": None,
        "issue_number": None,
        "issue_url": None,
        "verified_at": None,
        "body_digest": None,
        "reason": None,
        "claimed_by": None,
        "observed_digest": None,
        "blocked_from_state": None,
    }
    document = _v1_document()
    document["schema_version"] = DOCUMENT_SCHEMA_VERSION
    document["intents"] = {TASK: entry}
    document["resolutions"] = []
    return document


@pytest.mark.parametrize("state", ["verified", "created"])
def test_u05_remote_poisoned_document_is_refused(state: str) -> None:
    """A `verified`/`created` intent with no issue number is corruption, not data (U05R6-F1)."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _write_document(fake, encode_document(_poisoned_document(state)))
    with pytest.raises(StoreCorruptionError) as caught:
        ledger.get_intent(TASK)
    message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
    assert "not backed by evidence" in message
    assert "Reconcile" in message


def test_u05_remote_verified_without_its_verification_is_refused() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    document = _poisoned_document("verified")
    document["intents"][TASK]["issue_number"] = 7
    _write_document(fake, encode_document(document))
    with pytest.raises(StoreCorruptionError) as caught:
        ledger.get_intent(TASK)
    assert "verified_at" in f"{caught.value} {getattr(caught.value, 'detail', '')}"


# --------------------------------------------------------------------------
# U05 review round 6 — F4: the document policy has no holes left
# --------------------------------------------------------------------------
def test_u05_remote_refuses_url_like_and_scp_like_owners() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    puts = _puts(fake)
    for bad_owner in (
        "http://ghe.corp.local/private/project",
        "git@ghe.corp.local:private/project.git",
        "owner with space",
        "owner/with/slash",
    ):
        with pytest.raises(ContractError):
            ledger.acquire_writer("scan", bad_owner, lease_seconds=900)
        with pytest.raises(ContractError):
            ledger.resolve_block(TASK, operator=bad_owner, note="x")
    assert _puts(fake) == puts


def test_u05_remote_refuses_tokens_anywhere_in_the_document() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    puts = _puts(fake)
    # A token embedded in an owner, in a URL path or as a key is still a leak.
    for bad_owner in (f"runner-{TOKEN_LIKE}", TOKEN_LIKE):
        with pytest.raises(ContractError):
            ledger.acquire_writer("scan", bad_owner, lease_seconds=900)
    with pytest.raises(ContractError):
        ledger.record_disposition(
            TASK, "deferred", evidence={"issue_url": f"https://github.com/Owner/Target/issues/{TOKEN_LIKE}"}
        )
    assert _puts(fake) == puts

    # ... and the document backstop itself refuses such a hand-built document.
    document = _poisoned_document("abandoned")
    document["intents"][TASK]["reason"] = "caller-blocked"
    document["leases"] = {
        "scan": {
            "owner": f"runner-{TOKEN_LIKE}",
            "fence": "f" * 32,
            "epoch": 1,
            "acquired_at": "2024-01-01T00:00:00.000000Z",
            "expires_at": "2024-01-01T00:15:00.000000Z",
            "took_over": False,
            "previous_owner": None,
            "previous_expires_at": None,
            "session": None,
        }
    }
    with pytest.raises(PolicyError):
        assert_public_document(document)
    document["leases"] = {}
    document["records"] = {
        TASK: {
            "repo": REPO,
            "ref": REF,
            "stream": "releases",
            "event_id": "release:9",
            "disposition": "deferred",
            "evidence": {"issue_url": "https://github.com/Owner/Target/issues/1"},
            "evidence_digest": "a" * 64,
            "recorded_at": "2024-01-01T00:00:00.000000Z",
            "updated_at": "2024-01-01T00:00:00.000000Z",
            "digest": "b" * 64,
        }
    }
    assert_public_document(document, allowed_repositories={"owner/target"}, allowed_hosts={"github.com"})
    # A token as a JSON key is refused too.
    document["records"][TASK]["evidence"] = {TOKEN_LIKE: 1}
    with pytest.raises(PolicyError):
        assert_public_document(document)


def test_u05_remote_refuses_arbitrary_pr_and_reference_urls() -> None:
    _fake_main, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    for bad in (
        {"pr_url": "https://github.com/Owner/Target/pull/1/files#diff-private"},
        {"pr_url": "https://github.com/Owner/Target/releases/tag/v1"},
        {"references": ["https://github.com/Owner/Target/releases/tag/v1"]},
        {"references": ["https://github.com/Owner/Target/blob/main/private.md"]},
    ):
        with pytest.raises(ContractError):
            ledger.record_disposition(TASK, "deferred", evidence=bad)
    assert (
        ledger.record_disposition(
            TASK, "deferred", evidence={"pr_url": "https://github.com/Owner/Target/pull/1"}
        ).evidence["pr_url"]
        == "https://github.com/Owner/Target/pull/1"
    )


# --------------------------------------------------------------------------
# U05 review round 7 — F2/F3 on the remote backend
# --------------------------------------------------------------------------
_BAD_OWNER = "http://ghe.corp.local/private/project"


def _poisoned_block_document() -> dict[str, Any]:
    """An abandoned content-changed block that claims a verified origin but records no issue."""
    entry = {
        "event_id": "release:9",
        "repo": REPO,
        "ref": REF,
        "stream": "releases",
        "payload_digest": digest_value({"title": "old"}),
        "position": 1,
        "state": "abandoned",
        "attempts": 1,
        "created_at": "2024-01-01T00:00:00.000000Z",
        "updated_at": "2024-01-01T00:00:00.000000Z",
        "expires_at": None,
        "issue_number": None,
        "issue_url": None,
        "verified_at": None,
        "body_digest": None,
        "reason": "content-changed",
        "claimed_by": None,
        "observed_digest": digest_value({"title": "EDITED"}),
        "blocked_from_state": "verified",
    }
    document = _v1_document()
    document["schema_version"] = DOCUMENT_SCHEMA_VERSION
    document["intents"] = {TASK: entry}
    document["resolutions"] = []
    return document


def test_u05_remote_accept_refuses_an_origin_without_its_evidence() -> None:
    """U05R7-F2: a resolution must never write a state the ledger then refuses to read."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _write_document(fake, encode_document(_poisoned_block_document()))

    with pytest.raises(StateError) as caught:
        ledger.resolve_block(TASK, operator="ops-bot", note="legacy", accept_content=True)
    message = f"{caught.value} {getattr(caught.value, 'detail', '')}"
    assert "would then refuse to read" in message
    # Nothing was written, and the ledger is still readable and still blocked.
    intent = ledger.get_intent(TASK)
    assert intent.state == "abandoned"
    assert intent.issue_number is None
    assert ledger.resolutions(TASK) == []
    assert ledger.get_cursor(REPO, REF, "releases") is None
    document = _document(fake)
    assert document["revision"] == 3, "a refused resolution writes nothing"


def test_u05_remote_load_refuses_a_token_shaped_claimed_by() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    document = _document(fake)
    document["intents"][TASK]["claimed_by"] = _BAD_OWNER
    _write_document(fake, encode_document(document))
    with pytest.raises(StoreCorruptionError) as caught:
        ledger.get_intent(TASK)
    assert "invalid claiming owner" in f"{caught.value} {getattr(caught.value, 'detail', '')}"


@pytest.mark.parametrize("field", ["owner", "previous_owner"])
def test_u05_remote_load_refuses_a_token_shaped_lease_owner(field: str) -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    scope = "repo:owner/upstream"
    ledger.acquire_writer(scope, "runner-a", lease_seconds=60)
    document = _document(fake)
    document["leases"][scope][field] = _BAD_OWNER
    _write_document(fake, encode_document(document))
    with pytest.raises(StoreCorruptionError) as caught:
        ledger.acquire_writer("scan", "runner-b", lease_seconds=60)
    assert "invalid owner" in f"{caught.value} {getattr(caught.value, 'detail', '')}"


# --------------------------------------------------------------------------
# U05 review round 8 — F1: the resolution operator is validated on load
# --------------------------------------------------------------------------
def test_u05_remote_load_refuses_a_poisoned_resolution_operator() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    ledger.mark_intent_creating(TASK)
    ledger.mark_intent_created(TASK, 7, "https://github.com/Owner/Target/issues/7")
    ledger.mark_intent_verified(TASK, "2024-01-01T00:00:00.000000Z", "c" * 64)
    ledger.abandon_intent(TASK, "content-changed", observed_digest="e" * 64)
    resolved = ledger.resolve_block(TASK, operator="ops-bot", note="reviewed", accept_content=True)
    assert resolved.state == "verified"
    document = _document(fake)
    assert document["resolutions"][0]["operator"] == "ops-bot"
    puts = _puts(fake)

    # Poison the audit entry in the stored document (a hand edit / foreign document).
    document["resolutions"][0]["operator"] = "http://ghe.corp.local/private/project"
    _write_document(fake, encode_document(document))
    with pytest.raises(StoreCorruptionError) as caught:
        ledger.get_intent(TASK)
    assert "invalid operator" in f"{caught.value} {getattr(caught.value, 'detail', '')}"
    assert _puts(fake) == puts, "a refused read must never republish the document"


# --------------------------------------------------------------------------
# F02 — the record's evidence is re-derived from its digest on every read
# --------------------------------------------------------------------------
OTHER = "task-" + "d" * 64
EVIDENCE_URL = "https://github.com/Owner/Target/issues/7"


def _record_evidence(number: int = 7) -> dict[str, Any]:
    return {
        "event_id": "commit-range:range",
        "issue_number": number,
        "issue_url": f"https://github.com/Owner/Target/issues/{number}",
    }


def _edit_document(fake: FakeGitHub, mutate: Any) -> None:
    document = _document(fake)
    mutate(document)
    _write_document(fake, encode_document(document))


def test_f02_remote_writer_path_record_and_resolution_round_trip() -> None:
    """Documents this code writes keep validating, including the re-derived evidence digest."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _verify(ledger)
    written = ledger.record_disposition(TASK, "deferred", evidence=_record_evidence())
    assert written.evidence_digest == digest_value(written.evidence)

    # A second task exercises the resolve_block writer path the brief asks to prove.
    _begin(ledger, OTHER, position=2)
    ledger.mark_intent_creating(OTHER)
    ledger.mark_intent_created(OTHER, 7, EVIDENCE_URL)
    ledger.abandon_intent(OTHER, "issue-not-visible")
    resolved = ledger.resolve_block(OTHER, operator="ops-bot", note="the issue is readable again")
    assert resolved.state == "created"

    # A fresh handle is what every read-only projection opens; it validates the document.
    reader = _ledger(client)
    assert reader.initialised is True
    reread = reader.find_task(TASK)
    assert reread is not None
    assert reread.evidence == written.evidence
    assert reread.evidence_digest == digest_value(reread.evidence)
    assert [record.task_id for record in reader.list_records()] == [TASK]
    assert reader.get_intent(OTHER).state == "created"
    assert _document(fake)["schema_version"] == DOCUMENT_SCHEMA_VERSION


def test_f02_remote_edited_evidence_is_corruption_on_every_read_path() -> None:
    """An edit of ``evidence.issue_number`` that leaves both digests in place fails closed."""
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _verify(ledger)
    ledger.record_disposition(TASK, "deferred", evidence=_record_evidence())

    def edit_evidence(document: dict[str, Any]) -> None:
        document["records"][TASK]["evidence"]["issue_number"] = 99
        document["records"][TASK]["evidence"]["issue_url"] = "https://github.com/Owner/Target/issues/99"

    _edit_document(fake, edit_evidence)

    # A fresh handle (the read-only open every projection performs) fails closed ...
    with pytest.raises(StoreCorruptionError) as caught:
        _ = _ledger(client).find_task(TASK)
    assert TASK in f"{caught.value} {caught.value.detail}"
    # ... ``initialised`` never answers "no document" for a document it cannot validate.
    with pytest.raises(StoreCorruptionError):
        _ = _ledger(client).initialised
    # ... a handle that already read the valid document re-reads on the next call (the refresh
    # a CAS retry performs) and refuses instead of serving the stale in-memory copy ...
    with pytest.raises(StoreCorruptionError):
        ledger.list_records()
    # ... and a mutation re-reads before writing: nothing is rewritten, repaired or skipped.
    puts = _puts(fake)
    with pytest.raises(StoreCorruptionError):
        ledger.put_cursor(
            REPO,
            REF,
            STREAM,
            Cursor.design(REPO, REF, STREAM, sha=SHA_1, event_id="commit-range:range", position=1),
        )
    assert _puts(fake) == puts
    assert _document(fake)["records"][TASK]["evidence"]["issue_number"] == 99


def test_f02_remote_edited_evidence_digest_is_refused() -> None:
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _verify(ledger)
    ledger.record_disposition(TASK, "deferred", evidence=_record_evidence())
    _edit_document(fake, lambda document: document["records"][TASK].update({"evidence_digest": "0" * 64}))
    with pytest.raises(StoreCorruptionError) as caught:
        _ledger(client).list_records()
    assert TASK in f"{caught.value} {caught.value.detail}"


def test_f02_remote_a_consistently_resigned_document_is_out_of_the_integrity_model() -> None:
    """The digest chain detects edits, not an editor who recomputes every digest.

    This is the documented trust boundary: the ``upstream-state`` ref itself must be treated as
    trusted state (write access is the state token).  The read alone cannot tell this document
    from a legitimately written one; the ``export`` chain still refuses a carrier whose body /
    identity does not match the recorded digests.
    """
    fake, client = _fake()
    ledger = _ledger(client)
    _begin(ledger)
    _verify(ledger)
    ledger.record_disposition(TASK, "deferred", evidence=_record_evidence())

    def resign(document: dict[str, Any]) -> None:
        entry = document["records"][TASK]
        entry["evidence"]["issue_number"] = 99
        entry["evidence"]["issue_url"] = "https://github.com/Owner/Target/issues/99"
        entry["evidence_digest"] = digest_value(entry["evidence"])
        prototype = Record(
            task_id=TASK,
            repo=entry["repo"],
            ref=entry["ref"],
            stream=entry["stream"],
            event_id=entry["event_id"],
            disposition=entry["disposition"],
            evidence=entry["evidence"],
            evidence_digest=entry["evidence_digest"],
            recorded_at=entry["recorded_at"],
            updated_at=entry["updated_at"],
            digest="",
        )
        entry["digest"] = record_digest(prototype)

    _edit_document(fake, resign)
    record = _ledger(client).find_task(TASK)
    assert record is not None
    assert record.evidence["issue_number"] == 99, (
        "a document whose digests were consistently recomputed is a different document; "
        "that is why the state ref itself is trusted state"
    )


def test_f02_remote_upgraded_v1_document_with_a_record_still_validates() -> None:
    """An upgradeable older-schema document keeps validating after the evidence check."""
    fake, client = _fake()
    _begin(_ledger(client))  # creates the state ref so the fake serves the document
    evidence = {
        "event_id": "release:9",
        "issue_number": 1,
        "issue_url": "https://github.com/Owner/Target/issues/1",
    }
    evidence_digest = digest_value(evidence)
    timestamp = "2024-01-01T00:00:00.000000Z"
    prototype = Record(
        task_id=TASK,
        repo=REPO,
        ref=REF,
        stream="releases",
        event_id="release:9",
        disposition="deferred",
        evidence=evidence,
        evidence_digest=evidence_digest,
        recorded_at=timestamp,
        updated_at=timestamp,
        digest="",
    )
    document = _v1_document()
    document["records"] = {
        TASK: {
            "repo": REPO,
            "ref": REF,
            "stream": "releases",
            "event_id": "release:9",
            "disposition": "deferred",
            "evidence": evidence,
            "evidence_digest": evidence_digest,
            "recorded_at": timestamp,
            "updated_at": timestamp,
            "digest": record_digest(prototype),
        }
    }
    _write_document(fake, encode_document(document))

    reader = _ledger(client)
    record = reader.find_task(TASK)
    assert record is not None
    assert record.evidence_digest == digest_value(record.evidence)
    # The v1 document is still upgraded in memory and rewritten as the current version.
    reader.abandon_intent(TASK, "content-changed", observed_digest="e" * 64)
    assert _document(fake)["schema_version"] == DOCUMENT_SCHEMA_VERSION


# --------------------------------------------------------------------------
# F03 — "not initialised" is a read answer, not a read failure
# --------------------------------------------------------------------------
def test_f03_remote_initialised_follows_the_latest_read() -> None:
    fake, client = _fake()
    reader = _ledger(client)
    assert reader.initialised is False, "the store answered: there is no document"
    _begin(_ledger(client))  # a writer creates the document
    assert reader.initialised is False, "no read happened since the writer's commit"
    assert reader.revision == 1  # this re-read refreshes the answer
    assert reader.initialised is True
    assert _ledger(client).initialised is True, "a fresh read-only handle sees the document"


def test_f03_remote_initialised_never_turns_a_read_failure_into_no_state() -> None:
    fake, client = _fake()

    class BrokenStore(StoreWrapper):
        def read_state_ledger(self, repo: str, ref: str = STATE_REF) -> Any:
            raise NetworkError("the state ref read failed")

    broken = RemoteLedger(BrokenStore(client), STATE_REPO, clock=FakeClock(), sleep=lambda _delay: None)
    with pytest.raises(NetworkError):
        _ = broken.initialised

    _begin(_ledger(client))  # a real document, then corrupted bytes
    _write_document(fake, b"this is not the ledger document")
    with pytest.raises(StoreCorruptionError):
        _ = _ledger(client).initialised

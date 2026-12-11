"""U08 — read-only projections: ``status``, ``export`` and ``reconcile`` (``report.py``).

No network: every GitHub call goes through the in-memory fake transport, and the durable
state is a real local SQLite ledger in ``tmp_path`` (the store the commands are allowed to
read).  The tests pin the properties the local consumer depends on:

* ``status`` reflects cursors, intents by state, record counts, BLOCKED tasks and the
  ledger revision — and never invents a live-lease verdict it cannot see;
* ``export`` emits only recorded tasks (verified intent **and** a disposition record), in
  ledger order, one validated contract task per line, and raises on a corrupted payload;
* ``reconcile`` reports every drift kind, exits 6, and repairs nothing (only GET requests);
* with no ledger at all the projections are honest and quiet (exit 0, no network).
"""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport
from support.gitgraph import make_client

from upstream_sync import contracts, report, taskgen
from upstream_sync.config import Config, load_config
from upstream_sync.errors import ContractError, StateError
from upstream_sync.ledger import Cursor, LocalLedger, Record, payload_digest
from upstream_sync.scan import run_scan

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET = "Example/Camera"
UPSTREAM = "Example/Upstream"
REF = "refs/heads/main"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_E = "e" * 40
SHA_F = "f" * 40
#: A body digest and an observed digest are 64-hex, not a SHA.
BODY_DIGEST = "0123456789abcdef" * 4
OBSERVED_DIGEST = "fedcba9876543210" * 4

_CONFIG = f"""\
schema_version = "1.0.0"
repository = "{TARGET}"
scan_owner = "local"
execution_owner = "disabled"
priority = "P2"
state_mode = "local"

[watch]
interval_hours = 6

[[upstream]]
id = "example"
repository = "{UPSTREAM}"
ref = "{REF}"
track = ["commits", "releases", "security"]
baseline = "explicit"
"""


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------
class _Clock:
    """Monotone fake clock so recorded_at values are distinct and deterministic."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self._value = start

    def __call__(self) -> float:
        self._value += 1.0
        return self._value


def _config(tmp_path: Path, text: str = _CONFIG) -> Config:
    path = tmp_path / "upstream-sync.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def _task(
    *,
    to_sha: str = SHA_B,
    from_sha: str | None = SHA_A,
    title: str = "Port the upstream range",
    repository: str = TARGET,
    upstream_repository: str = UPSTREAM,
) -> dict[str, Any]:
    return taskgen.build_task(
        source="upstream-sync",
        target_repo=repository,
        type="upstream.port",
        priority_hint="P2",
        title=title,
        requirements=["Assess the commits and port the applicable behaviour"],
        acceptance=["Record the disposition and the tests"],
        upstream=taskgen.UpstreamEvent(
            repository=upstream_repository,
            ref=REF,
            event_id="commit-range:range",
            to_sha=to_sha,
            from_sha=from_sha,
            commits=(to_sha,),
        ),
    )


def _release_task() -> dict[str, Any]:
    return taskgen.build_task(
        source="upstream-sync",
        target_repo=TARGET,
        type="upstream.port",
        priority_hint="P2",
        title="Port the published release",
        requirements=["Assess the release notes and port the applicable behaviour"],
        acceptance=["Record the disposition and the tests"],
        upstream=taskgen.UpstreamEvent(
            repository=UPSTREAM,
            ref=REF,
            event_id="release:12",
        ),
    )


def _maintainer_task() -> dict[str, Any]:
    return taskgen.build_task(
        source="maintainer",
        target_repo=TARGET,
        type="feature",
        priority_hint="P2",
        title="Hand filed request",
        requirements=["Implement the requested feature"],
        acceptance=["Tests pass"],
        maintainer_key="issue:42",
    )


def _ledger(path: Path, clock: _Clock) -> LocalLedger:
    return LocalLedger(path, clock=clock)


def _record(
    ledger: LocalLedger,
    payload: dict[str, Any],
    *,
    issue_number: int = 7,
    stream: str = "commits",
    disposition: str = "deferred",
) -> None:
    """Drive one task through the ordered protocol: intent -> created -> verified -> record."""
    task_id = payload["task_id"]
    ledger.begin_intent(
        task_id,
        event_id=payload["upstream"]["event_id"],
        repo=payload["upstream"]["repository"],
        ref=payload["upstream"]["ref"],
        stream=stream,
        payload=payload,
    )
    ledger.mark_intent_creating(task_id)
    ledger.mark_intent_created(task_id, issue_number, f"https://github.com/{TARGET}/issues/{issue_number}")
    ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", BODY_DIGEST)
    ledger.record_disposition(
        task_id,
        disposition,
        evidence={
            "event_id": payload["upstream"]["event_id"],
            "issue_number": issue_number,
            "issue_url": f"https://github.com/{TARGET}/issues/{issue_number}",
        },
    )


def _github() -> tuple[FakeGitHub, Any]:
    fake = FakeGitHub()
    fake.add_repo(UPSTREAM)
    fake.add_repo(TARGET)
    return fake, make_client(FakeTransport(fake))


def _file_state(root: Path) -> dict[str, tuple[int, int]]:
    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _stream(payload: dict[str, Any], stream: str) -> dict[str, Any]:
    for upstream in payload["upstreams"]:
        for item in upstream["streams"]:
            if item["stream"] == stream:
                return item
    raise AssertionError(f"stream {stream!r} is missing from the status payload")


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------
def test_u08_status_reports_cursors_intents_records_and_revision(tmp_path: Path) -> None:
    clock = _Clock()
    config = _config(tmp_path)
    path = tmp_path / "ledger.sqlite"
    recorded = _task(to_sha=SHA_B, title="Recorded range")
    unrecorded = _task(to_sha=SHA_C, title="Verified but unrecorded")
    blocked = _task(to_sha=SHA_D, title="Blocked range")
    pending_release = _release_task()
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_A, event_id="commit-range:range", position=2),
        )
        _record(ledger, recorded, issue_number=11)
        ledger.begin_intent(
            unrecorded["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=unrecorded,
        )
        ledger.mark_intent_creating(unrecorded["task_id"])
        ledger.mark_intent_created(unrecorded["task_id"], 12)
        ledger.mark_intent_verified(unrecorded["task_id"], "2024-01-01T00:00:00Z", BODY_DIGEST)
        ledger.begin_intent(
            blocked["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=blocked,
        )
        ledger.abandon_intent(blocked["task_id"], "content-changed", observed_digest=OBSERVED_DIGEST)
        ledger.begin_intent(
            pending_release["task_id"],
            event_id="release:12",
            repo=UPSTREAM,
            ref=REF,
            stream="releases",
            payload=pending_release,
        )
        revision = ledger.revision
    before = _file_state(tmp_path)

    reader = LocalLedger(path, read_only=True)
    try:
        payload = report.status(config, reader)
    finally:
        reader.close()

    assert payload["command"] == "status"
    assert payload["ok"] is True
    assert payload["repository"] == TARGET
    assert payload["ledger"] == {
        "available": True,
        "backend": "local-sqlite",
        "executor_mode": "local",
        "revision": revision,
        "message": None,
        "state": report.LEDGER_READY,
    }
    # The lease is never guessed: a read-only projection can only say it cannot see it.
    assert payload["lease"]["observable"] is False
    assert payload["lease"]["state"] == report.LEASE_NOT_OBSERVABLE
    assert payload["lease"]["held"] is None

    commits = _stream(payload, "commits")
    assert commits["cursor"]["sha"] == SHA_A
    assert commits["cursor"]["position"] == 2
    assert commits["cursor"]["event_id"] == "commit-range:range"
    assert commits["cursor_state"] == report.CURSOR_RECORDED
    assert commits["intents"] == {
        "pending": 0,
        "creating": 0,
        "created": 0,
        "verified": 2,
        "abandoned": 1,
    }
    assert commits["records"] == 1
    assert commits["unrecorded_verified"] == 1
    assert [item["task_id"] for item in commits["blocked"]] == [blocked["task_id"]]
    assert commits["blocked"][0]["reason"] == "content-changed"
    assert "never re-create the issue" in commits["blocked"][0]["next_action"]
    # A BLOCKED task wins the stream's single next action.
    assert commits["next_action"] == commits["blocked"][0]["next_action"]

    releases = _stream(payload, "releases")
    assert releases["cursor"] is None
    assert releases["cursor_state"] == report.CURSOR_NONE
    assert releases["intents"]["pending"] == 1
    assert releases["records"] == 0
    assert "scan --apply" in releases["next_action"]

    assert payload["totals"]["records"] == 1
    assert payload["totals"]["blocked"] == 1
    assert payload["totals"]["intents"] == {
        "pending": 1,
        "creating": 0,
        "created": 0,
        "verified": 2,
        "abandoned": 1,
    }
    # Read-only: the projection changed no byte of the store.
    assert _file_state(tmp_path) == before


def test_u08_status_without_a_ledger_is_honest(tmp_path: Path) -> None:
    config = _config(tmp_path)
    payload = report.status(config, None)
    assert payload["ledger"]["available"] is False
    assert payload["ledger"]["state"] == report.LEDGER_NOT_INITIALISED
    assert payload["ledger"]["backend"] is None
    assert payload["ledger"]["revision"] is None
    assert "no state yet" in payload["ledger"]["message"]
    for upstream in payload["upstreams"]:
        for stream in upstream["streams"]:
            assert stream["cursor"] is None
            assert stream["records"] == 0
            assert stream["blocked"] == []
            assert sum(stream["intents"].values()) == 0


def test_u08_status_marks_an_unobservable_default_branch_ref(tmp_path: Path) -> None:
    """``ref = "default"`` is only resolved by a scan; a cursor-only ledger cannot tell."""
    clock = _Clock()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_A, position=1),
        )
    config = _config(tmp_path, _CONFIG.replace(f'ref = "{REF}"', 'ref = "default"'))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.status(config, reader)
    commits = _stream(payload, "commits")
    assert commits["cursor"] is None
    assert commits["cursor_state"] == report.CURSOR_NOT_OBSERVABLE
    assert commits["observed"] is False
    assert "scan --dry-run" in commits["next_action"]


def test_u08_status_learns_the_default_branch_ref_from_the_ledger(tmp_path: Path) -> None:
    clock = _Clock()
    path = tmp_path / "ledger.sqlite"
    task = _task()
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_A, position=1),
        )
        _record(ledger, task, issue_number=3)
    config = _config(tmp_path, _CONFIG.replace(f'ref = "{REF}"', 'ref = "default"'))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.status(config, reader)
    commits = _stream(payload, "commits")
    assert commits["ref"] == REF
    assert commits["cursor_state"] == report.CURSOR_RECORDED
    assert commits["cursor"]["sha"] == SHA_A
    assert payload["upstreams"][0]["ref_kind"] == "default"


def test_u08_status_reports_ledger_rows_the_configuration_does_not_cover(tmp_path: Path) -> None:
    clock = _Clock()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.begin_intent(
            "task-" + "9" * 64,
            event_id="commit-range:range",
            repo="Example/OtherUpstream",
            ref=REF,
            stream="commits",
            payload={"title": "synthetic"},
        )
    config = _config(tmp_path)
    with LocalLedger(path, read_only=True) as reader:
        payload = report.status(config, reader)
    assert payload["unconfigured_state"] == [
        {"repository": "Example/OtherUpstream", "ref": REF, "stream": "commits"}
    ]
    assert payload["totals"]["unconfigured_streams"] == 1
    assert any("not covered by the configuration" in note for note in payload["notes"])


# --------------------------------------------------------------------------
# status notes keep the scanner and executor roles apart
# --------------------------------------------------------------------------
def _role_status_notes(tmp_path: Path, *, scan_owner: str, execution_owner: str) -> list[str]:
    text = _CONFIG.replace('scan_owner = "local"', f'scan_owner = "{scan_owner}"').replace(
        'execution_owner = "disabled"', f'execution_owner = "{execution_owner}"'
    )
    return report.status(_config(tmp_path, text), None)["notes"]


def test_roles_status_notes_cloud_scanner_does_not_mean_a_cloud_executor(tmp_path: Path) -> None:
    """cloud/local: a scanner note, and *no* "queue owned by the cloud executor" note."""
    notes = _role_status_notes(tmp_path, scan_owner="cloud", execution_owner="local")
    scanner_notes = [note for note in notes if "scan_owner = 'cloud'" in note]
    assert len(scanner_notes) == 1
    assert "reusable workflow" in scanner_notes[0]
    assert not any("queue is owned by the cloud executor" in note for note in notes), notes


def test_roles_status_notes_local_scanner_cloud_executor_reports_the_executor(tmp_path: Path) -> None:
    """local/cloud: the executor note, and no scanner note about the local scanner."""
    notes = _role_status_notes(tmp_path, scan_owner="local", execution_owner="cloud")
    executor_notes = [note for note in notes if "queue is owned by the cloud executor" in note]
    assert len(executor_notes) == 1
    assert "must not claim tasks" in executor_notes[0]
    assert not any("scan_owner = 'cloud'" in note for note in notes), notes


def test_roles_status_notes_local_local_reports_neither_role_note(tmp_path: Path) -> None:
    notes = _role_status_notes(tmp_path, scan_owner="local", execution_owner="local")
    assert not any("cloud executor" in note or "scan_owner = 'cloud'" in note for note in notes)


def test_roles_status_notes_disabled_executor_is_not_an_authorization(tmp_path: Path) -> None:
    notes = _role_status_notes(tmp_path, scan_owner="local", execution_owner="disabled")
    disabled_notes = [note for note in notes if "execution_owner = 'disabled'" in note]
    assert len(disabled_notes) == 1
    assert "no executor is authorized" in disabled_notes[0]


def test_roles_status_notes_both_cloud_roles_get_their_own_note(tmp_path: Path) -> None:
    notes = _role_status_notes(tmp_path, scan_owner="cloud", execution_owner="cloud")
    assert any("scan_owner = 'cloud'" in note and "reusable workflow" in note for note in notes)
    assert any("queue is owned by the cloud executor" in note for note in notes)


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------
def test_u08_export_emits_only_recorded_tasks_in_ledger_order(tmp_path: Path) -> None:
    clock = _Clock()
    config = _config(tmp_path)
    first = _task(to_sha=SHA_B, title="First recorded range")
    second = _task(to_sha=SHA_C, title="Second recorded range")
    third = _task(to_sha=SHA_D, title="Third recorded range")
    unrecorded = _task(to_sha=SHA_E, title="Verified but never recorded")
    retired = _task(to_sha=SHA_F, title="Verified then blocked")
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        _record(ledger, first, issue_number=1)
        _record(ledger, second, issue_number=2)
        _record(ledger, third, issue_number=3)
        _record(ledger, retired, issue_number=4)
        ledger.abandon_intent(retired["task_id"], "content-changed", observed_digest=BODY_DIGEST)
        ledger.begin_intent(
            unrecorded["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=unrecorded,
        )
        ledger.mark_intent_creating(unrecorded["task_id"])
        ledger.mark_intent_created(unrecorded["task_id"], 5)
        ledger.mark_intent_verified(unrecorded["task_id"], "2024-01-01T00:00:00Z", BODY_DIGEST)

    with LocalLedger(path, read_only=True) as reader:
        result = report.export_tasks(config, reader)
        lines = list(report.export_jsonl(config, reader))

    assert [task["task_id"] for task in result.tasks] == [
        first["task_id"],
        second["task_id"],
        third["task_id"],
    ]
    # One contract task per line: each yielded line is newline-terminated, so the concatenation
    # of all lines *is* a strict JSONL document (the exact bytes `export --format jsonl` writes).
    assert len(lines) == 3
    assert [contracts.dumps_canonical(task) + "\n" for task in result.tasks] == lines
    assert all(line.endswith("\n") for line in lines)
    assert taskgen.parse_jsonl("".join(lines)) == list(result.tasks)
    assert {item["reason"] for item in result.skipped} == {report.SKIP_NOT_VERIFIED}
    assert {item["task_id"] for item in result.skipped} == {retired["task_id"]}


def test_u08_export_raises_on_a_corrupted_payload(tmp_path: Path) -> None:
    """A recorded payload that is not a contract task is an error, never a silent skip."""
    clock = _Clock()
    config = _config(tmp_path)
    path = tmp_path / "ledger.sqlite"
    task_id = "task-" + "7" * 64
    with _ledger(path, clock) as ledger:
        ledger.begin_intent(
            task_id,
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload={"title": "not a contract task"},
        )
        ledger.mark_intent_creating(task_id)
        ledger.mark_intent_created(task_id, 9)
        ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", BODY_DIGEST)
        ledger.record_disposition(task_id, "deferred")
    with LocalLedger(path, read_only=True) as reader, pytest.raises(ContractError):
        report.export_tasks(config, reader)


class _StubLedger:
    """Duck-typed ledger for states the real store refuses to write (tampered payloads)."""

    name = "stub"
    executor_mode = "local"
    revision = 1
    initialised = True

    def __init__(self, records: list[Record], intents: dict[str, Any]) -> None:
        self._records = records
        self._intents = intents

    def list_records(self, *args: Any, **kwargs: Any) -> list[Record]:
        return list(self._records)

    def get_intent(self, task_id: str) -> Any | None:
        return self._intents.get(task_id)

    def pending_intents(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    def blocked_intents(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []

    def now(self) -> float:
        return 0.0


def _stub_record(task_id: str) -> Record:
    return Record(
        task_id=task_id,
        repo=UPSTREAM,
        ref=REF,
        stream="commits",
        event_id="commit-range:range",
        disposition="deferred",
        evidence={},
        recorded_at="2024-01-01T00:00:00Z",
        updated_at="2024-01-01T00:00:00Z",
        evidence_digest=BODY_DIGEST,
        digest=SHA_B * 2,
    )


def _stub_intent(task_id: str, payload: Any, digest: str) -> Any:
    return SimpleNamespace(
        task_id=task_id,
        state="verified",
        payload=payload,
        payload_digest=digest,
        repo=UPSTREAM,
        ref=REF,
        stream="commits",
        event_id="commit-range:range",
        issue_number=1,
    )


def test_u08_export_rejects_a_payload_whose_identity_does_not_match(tmp_path: Path) -> None:
    """Skipping ``verify_task_identity`` would export a tampered but schema-valid task."""
    config = _config(tmp_path)
    task = _task()
    tampered = copy.deepcopy(task)
    tampered["upstream"]["to_sha"] = SHA_C  # schema-valid, but the task id no longer matches
    contracts.validate(tampered, "task")
    task_id = task["task_id"]
    ledger = _StubLedger(
        records=[_stub_record(task_id)],
        intents={task_id: _stub_intent(task_id, tampered, payload_digest(tampered))},
    )
    with pytest.raises(ContractError):
        report.export_tasks(config, ledger)


def test_u08_export_reports_a_maintainer_task_as_skipped(tmp_path: Path) -> None:
    """A maintainer payload cannot be identity-verified without a trusted key: report it."""
    config = _config(tmp_path)
    task = _maintainer_task()
    task_id = task["task_id"]
    ledger = _StubLedger(
        records=[_stub_record(task_id)],
        intents={task_id: _stub_intent(task_id, task, payload_digest(task))},
    )
    result = report.export_tasks(config, ledger)
    assert result.tasks == ()
    assert [item["reason"] for item in result.skipped] == [report.SKIP_MAINTAINER]


def test_u08_export_rejects_a_payload_that_changed_after_it_was_recorded(tmp_path: Path) -> None:
    config = _config(tmp_path)
    task = _task()
    tampered = dict(task)
    tampered["title"] = "Tampered title"
    task_id = task["task_id"]
    ledger = _StubLedger(
        records=[_stub_record(task_id)],
        intents={task_id: _stub_intent(task_id, tampered, payload_digest(task))},
    )
    with pytest.raises(ContractError, match="digest"):
        report.export_tasks(config, ledger)


def test_u08_export_fails_closed_when_the_ledger_has_no_payload(tmp_path: Path) -> None:
    """A local ledger that reports no payload cannot be verified (the real store always keeps it)."""
    config = _config(tmp_path)
    task = _task()
    task_id = task["task_id"]
    ledger = _StubLedger(
        records=[_stub_record(task_id)],
        intents={task_id: _stub_intent(task_id, None, payload_digest(task))},
    )
    with pytest.raises(StateError, match="payload is not available"):
        report.export_tasks(config, ledger)


def test_u08_export_skips_a_task_for_another_repository(tmp_path: Path) -> None:
    clock = _Clock()
    config = _config(tmp_path)
    foreign = _task(repository="Example/OtherTarget")
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        _record(ledger, foreign, issue_number=1)
    with LocalLedger(path, read_only=True) as reader:
        result = report.export_tasks(config, reader)
    assert result.tasks == ()
    assert [item["reason"] for item in result.skipped] == [report.SKIP_FOREIGN]


def test_u08_export_without_a_ledger_is_an_empty_stream(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result = report.export_tasks(config, None)
    assert result.ledger_available is False
    assert result.ledger_state == report.LEDGER_NOT_INITIALISED
    assert result.tasks == ()
    assert list(result.lines()) == []
    assert result.as_dict()["task_count"] == 0
    assert result.as_dict()["ledger_state"] == report.LEDGER_NOT_INITIALISED


# --------------------------------------------------------------------------
# reconcile
# --------------------------------------------------------------------------
def _drift_fixture(tmp_path: Path) -> tuple[Config, Path, FakeGitHub, Any, dict[str, dict[str, Any]]]:
    """A ledger and a tracker that disagree in every way ``reconcile`` must report."""
    clock = _Clock()
    config = _config(tmp_path)
    recorded_ok = _task(to_sha=SHA_B, title="Healthy range")
    missing_issue = _task(to_sha=SHA_C, title="Issue vanished")
    edited_issue = _task(to_sha=SHA_D, title="Issue body edited")
    moved_issue = _task(to_sha=SHA_E, title="Id moved to another issue")
    duplicated = _task(to_sha=SHA_F, title="Duplicated envelope")
    orphan = _task(to_sha=SHA_A, from_sha=None, title="Issue without a record")
    unreferenced = _task(to_sha=SHA_A, from_sha=SHA_C, title="Record without an issue reference")
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_A, event_id="history-reset:" + SHA_C, position=9),
        )
        _record(ledger, recorded_ok, issue_number=2)
        _record(ledger, missing_issue, issue_number=3)
        _record(ledger, edited_issue, issue_number=4)
        _record(ledger, moved_issue, issue_number=5)
        _record(ledger, duplicated, issue_number=7)
        # A record written without any issue reference (no number and no URL evidence).
        ledger.begin_intent(
            unreferenced["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=unreferenced,
        )
        ledger.mark_intent_creating(unreferenced["task_id"])
        ledger.mark_intent_created(unreferenced["task_id"], 99)
        ledger.mark_intent_verified(unreferenced["task_id"], "2024-01-01T00:00:00Z", BODY_DIGEST)
        ledger.record_disposition(
            unreferenced["task_id"], "deferred", evidence={"event_id": "commit-range:range"}
        )
    fake, client = _github()
    issues = fake.repo(TARGET)
    issues.add_issue(number=1, body=taskgen.render_issue_body(orphan))
    issues.add_issue(number=2, body=taskgen.render_issue_body(recorded_ok))
    # 3: never created / deleted on the tracker.
    issues.add_issue(number=4, body="hand-edited body without any envelope")
    issues.add_issue(number=5, body="another hand-edited body")
    issues.add_issue(number=6, body=taskgen.render_issue_body(moved_issue))
    issues.add_issue(number=7, body=taskgen.render_issue_body(duplicated))
    issues.add_issue(number=8, body=taskgen.render_issue_body(duplicated))
    tasks = {
        "recorded_ok": recorded_ok,
        "missing_issue": missing_issue,
        "edited_issue": edited_issue,
        "moved_issue": moved_issue,
        "duplicated": duplicated,
        "orphan": orphan,
    }
    return config, path, fake, client, tasks


def test_u08_reconcile_reports_every_drift_kind_and_exits_6(tmp_path: Path) -> None:
    config, path, fake, client, _tasks = _drift_fixture(tmp_path)
    before = _file_state(tmp_path)
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)

    kinds = {finding["kind"] for finding in payload["findings"]}
    assert kinds == set(report.FINDING_KINDS)
    assert payload["ok"] is False
    assert payload["exit_code"] == 6
    assert payload["summary"]["findings"] == len(payload["findings"])
    assert payload["summary"]["by_kind"] == {
        kind: payload["summary"]["by_kind"][kind] for kind in sorted(payload["summary"]["by_kind"])
    }
    for finding in payload["findings"]:
        assert finding["severity"] == "error"
        assert finding["suggested_action"]
        assert finding["message"]
    assert "never repairs them" in payload["message"]
    # Read-only: only GETs, no issue created, and no state file touched.
    assert fake.requests, "reconcile must read the tracker"
    assert {request.method for request in fake.requests} == {"GET"}
    assert [issue["number"] for issue in fake.repo(TARGET).issues] == [1, 2, 4, 5, 6, 7, 8]
    assert _file_state(tmp_path) == before


def test_u08_reconcile_reports_a_clean_state_as_no_drift(tmp_path: Path) -> None:
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_B, event_id="commit-range:range", position=1),
        )
        _record(ledger, task, issue_number=2)
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    assert payload["findings"] == []
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["checked"] == {
        "issues": 1,
        "task_issues": 1,
        "unparseable_issues": 0,
        "records": 1,
        "cursors": 1,
    }
    assert {request.method for request in fake.requests} == {"GET"}


def test_u08_reconcile_without_a_ledger_does_no_network_and_invents_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    fake, client = _github()
    payload = report.reconcile(config, None, client)
    assert payload["findings"] == []
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["ledger"]["available"] is False
    assert payload["ledger"]["state"] == report.LEDGER_NOT_INITIALISED
    assert "nothing to reconcile" in payload["message"]
    assert fake.requests == []


def test_u08_reconcile_private_upstream_pair_makes_no_public_write(tmp_path: Path) -> None:
    """A private target/upstream pair is only ever read: nothing can leak into a public repo."""
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        _record(ledger, task, issue_number=2)
    fake = FakeGitHub()
    fake.add_repo(UPSTREAM, visibility="private")
    fake.add_repo(TARGET, visibility="private")
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    client = make_client(FakeTransport(fake))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    assert payload["findings"] == []
    assert {request.method for request in fake.requests} == {"GET"}
    for request in fake.requests:
        assert request.path.startswith(f"/repos/{TARGET}/")
    # No public repository exists in the fixture at all: the projection could not write
    # anywhere even if it wanted to, and the request log proves it never tried.
    assert all(request.method in {"GET"} for request in fake.requests)


def test_u08_reconcile_reports_duplicates_only_once_per_task(tmp_path: Path) -> None:
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        _record(ledger, task, issue_number=2)
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    fake.repo(TARGET).add_issue(number=3, body=taskgen.render_issue_body(task))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    duplicates = [item for item in payload["findings"] if item["kind"] == report.FINDING_TASK_ID_DUPLICATED]
    assert len(duplicates) == 1
    assert duplicates[0]["issue_number"] == 2


def test_u08_report_helpers_never_mutate_the_store(tmp_path: Path) -> None:
    """A single pass over one read-only handle cannot create or rewrite a file."""
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        _record(ledger, task, issue_number=2)
    before = _file_state(tmp_path)
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    reader = LocalLedger(path, read_only=True)
    try:
        report.status(config, reader)
        report.export_tasks(config, reader)
        report.reconcile(config, reader, client)
    finally:
        reader.close()
    assert _file_state(tmp_path) == before


def test_u08_reconcile_accepts_a_clean_first_baseline(tmp_path: Path) -> None:
    """A position-0 cursor is a baseline marker (the release floor), never drift.

    ``scan --apply --pin-head`` pins the releases cursor at ``release:<newest>`` with position 0
    and writes no disposition record for it.  A real first baseline must leave the drift gate
    green, and a later release must stay green once its record exists.
    """
    fake, client = _github()
    fake.repo(UPSTREAM).add_release("v1.0.0", release_id=12)
    config = _config(tmp_path)
    state_path = tmp_path / ".upstream-sync" / "ledger.sqlite"

    first = run_scan(config, apply=True, client=client, pin_head=True)
    assert first.exit_code == 0
    with LocalLedger(state_path, read_only=True) as reader:
        releases = reader.get_cursor(UPSTREAM, REF, "releases")
        assert releases is not None and releases.position == 0
        payload = report.reconcile(config, reader, client)
    assert payload["findings"] == []
    assert payload["ok"] is True
    assert payload["exit_code"] == 0

    fake.repo(UPSTREAM).add_release("v1.0.1", release_id=13)
    second = run_scan(config, apply=True, client=client)
    assert second.exit_code == 0
    with LocalLedger(state_path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    assert payload["findings"] == []
    assert payload["exit_code"] == 0


def test_u08_reconcile_reports_an_unreferenced_record_even_when_an_issue_carries_the_task(
    tmp_path: Path,
) -> None:
    """A record with no issue evidence is drift on its own; a carrier does not repair it."""
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.begin_intent(
            task["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=task,
        )
        ledger.mark_intent_creating(task["task_id"])
        ledger.mark_intent_created(task["task_id"], 2)
        ledger.mark_intent_verified(task["task_id"], "2024-01-01T00:00:00Z", BODY_DIGEST)
        ledger.record_disposition(task["task_id"], "deferred", evidence={"event_id": "commit-range:range"})
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    assert [item["kind"] for item in payload["findings"]] == [report.FINDING_RECORD_WITHOUT_ISSUE]
    assert payload["exit_code"] == 6


def test_u08_reconcile_warns_about_a_verified_intent_without_a_disposition_record(
    tmp_path: Path,
) -> None:
    """The crash window between verify and record must be visible to the drift gate."""
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.begin_intent(
            task["task_id"],
            event_id="commit-range:range",
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=task,
        )
        ledger.mark_intent_creating(task["task_id"])
        ledger.mark_intent_created(task["task_id"], 2)
        ledger.mark_intent_verified(task["task_id"], "2024-01-01T00:00:00Z", BODY_DIGEST)
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    findings = payload["findings"]
    assert len(findings) == 1
    assert findings[0]["kind"] == report.FINDING_ISSUE_WITHOUT_RECORD
    assert findings[0]["severity"] == "warning"
    assert findings[0]["issue_number"] == 2
    assert "scan --apply" in findings[0]["suggested_action"]
    assert payload["exit_code"] == 6


def test_u08_reconcile_errors_on_an_issue_unknown_to_the_ledger(tmp_path: Path) -> None:
    """An issue whose task id the ledger never saw is an error, not a recoverable warning."""
    clock = _Clock()
    config = _config(tmp_path)
    task = _task()
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, clock) as ledger:
        ledger.put_cursor(
            UPSTREAM,
            REF,
            "commits",
            Cursor.design(UPSTREAM, REF, "commits", sha=SHA_A, event_id="commit-range:range", position=0),
        )
    fake, client = _github()
    fake.repo(TARGET).add_issue(number=2, body=taskgen.render_issue_body(task))
    with LocalLedger(path, read_only=True) as reader:
        payload = report.reconcile(config, reader, client)
    assert [item["kind"] for item in payload["findings"]] == [report.FINDING_ISSUE_WITHOUT_RECORD]
    assert payload["findings"][0]["severity"] == "error"


# --------------------------------------------------------------------------
# F03 — the local projections classify a fresh ledger as "empty", not "not initialised"
# --------------------------------------------------------------------------
def test_f03_status_reports_a_fresh_local_ledger_as_empty(tmp_path: Path) -> None:
    config = _config(tmp_path)
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, _Clock()):  # a writer open creates the file and its schema
        pass
    with LocalLedger(path, read_only=True) as reader:
        payload = report.status(config, reader)
    assert payload["ledger"]["available"] is True
    assert payload["ledger"]["state"] == report.LEDGER_EMPTY
    assert payload["ledger"]["revision"] == 0


def test_f03_export_reports_a_fresh_local_ledger_as_empty(tmp_path: Path) -> None:
    config = _config(tmp_path)
    path = tmp_path / "ledger.sqlite"
    with _ledger(path, _Clock()):
        pass
    with LocalLedger(path, read_only=True) as reader:
        result = report.export_tasks(config, reader)
    assert result.tasks == ()
    assert result.ledger_available is True
    assert result.ledger_state == report.LEDGER_EMPTY
    assert result.as_dict()["ledger_state"] == report.LEDGER_EMPTY

"""Remote-state ``export``: recover each payload from the trusted record and its issue.

The remote ``upstream-state`` document stores public metadata only (no payload), so ``export``
must recover the payload from the target repository issue the trusted record points at and
prove the whole chain again.  These tests drive the real CLI against the in-memory fake
transport and a real :class:`~upstream_sync.ledger.RemoteLedger` document, and pin the
properties the operator relies on:

* a recorded task is exported only when *every* check passes (issue present, repository match,
  body digest, envelope parse, source, payload digest, schema, identity, one ledger revision);
* a recorded task that cannot be proven makes ``export`` exit non-zero with **no task on
  stdout** — a missing issue is an error, never a skip, and a failure is never a partial stream;
* only the ruled skip categories (``maintainer-source``, ``foreign-repository``,
  ``intent-not-verified``, ``issue-closed``) leave the exit code unchanged;
* a remote export is read-only: the recorded requests are ``GET``s and
  ``UPSTREAM_SYNC_STATE_TOKEN`` (the write token) is never read;
* a ledger that moves under the export restarts (bounded) instead of mixing two revisions;
* the local path is unchanged: byte-identical JSONL and no client at all.
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport
from support.gitgraph import make_client

from upstream_sync import contracts, report, taskgen
from upstream_sync.cli import main as cli_main
from upstream_sync.config import Config, load_config
from upstream_sync.errors import ConfigError
from upstream_sync.github.api import STATE_LEDGER_PATH, STATE_REF
from upstream_sync.ledger import (
    LocalLedger,
    RemoteLedger,
    decode_document,
    digest_text,
    encode_document,
    payload_digest,
)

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
OTHER_TARGET = "Example/OtherTarget"

_CONFIG = f"""\
schema_version = "1.0.0"
repository = "{TARGET}"
scan_owner = "cloud"
execution_owner = "local"
priority = "P2"
state_mode = "remote"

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


def _config(tmp_path: Path, *, text: str = _CONFIG, name: str = "upstream-sync.toml") -> Config:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return load_config(path)


def _task(
    *,
    to_sha: str = SHA_B,
    title: str = "Port the upstream range",
    repository: str = TARGET,
) -> dict[str, Any]:
    """A real contract task for the configured target (identity computed by the authority)."""
    return taskgen.build_task(
        source="upstream-sync",
        target_repo=repository,
        type="upstream.port",
        priority_hint="P2",
        title=title,
        requirements=["Assess the commits and port the applicable behaviour"],
        acceptance=["Record the disposition and the tests"],
        upstream=taskgen.UpstreamEvent(
            repository=UPSTREAM,
            ref=REF,
            event_id="commit-range:range",
            to_sha=to_sha,
            from_sha=SHA_A,
            commits=(to_sha,),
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


def _fake(*, page_size: int = 100) -> tuple[FakeGitHub, Any]:
    """A fake tracker with both the configured target and its upstream."""
    fake = FakeGitHub(page_size=page_size)
    fake.add_repo(UPSTREAM)
    fake.add_repo(TARGET)
    return fake, make_client(FakeTransport(fake))


def _remote(
    client: Any,
    *,
    clock: _Clock | None = None,
    cas_backoff: float = 0.0,
    rand: Any = None,
) -> RemoteLedger:
    options: dict[str, Any] = {}
    if rand is not None:
        options["rand"] = rand
    return RemoteLedger(
        client,
        TARGET,
        clock=clock or _Clock(),
        sleep=lambda _delay: None,
        cas_backoff=cas_backoff,
        **options,
    )


def _envelope(canonical: str) -> str:
    """The documented envelope around arbitrary canonical JSON text (for hostile bodies)."""
    return (
        f"{taskgen.ENVELOPE_MARKER}\n{taskgen.FENCE_OPEN}\n{canonical}\n"
        f"{taskgen.FENCE_CLOSE}\n{taskgen.ENVELOPE_END_MARKER}\n\nhuman summary\n"
    )


def _issue_body(task: dict[str, Any]) -> str:
    return taskgen.render_issue_body(task)


def _seed_record(
    ledger: RemoteLedger,
    task: dict[str, Any],
    *,
    number: int = 7,
    body: str | None = None,
    verified: bool = True,
    recorded_payload_digest: str | None = None,
    recorded_body_digest: str | None = None,
    intent_number: int | None = None,
) -> str:
    """Write one record exactly as ``scan --apply`` would (payloads stay out of the ledger).

    The two ``recorded_*`` overrides model a ledger whose recorded metadata disagrees with what
    the issue actually says (the drift cases); the defaults are the honest values.
    ``intent_number`` models an intent whose ``issue_number`` disagrees with the record's
    evidence: the record is the carrier, so the export must follow the record.
    """
    task_id = task["task_id"]
    text = body if body is not None else _issue_body(task)
    upstream = task.get("upstream")
    event_id = upstream["event_id"] if isinstance(upstream, dict) else "release:42"
    issue_url = f"https://github.com/{TARGET}/issues/{number}"
    ledger.begin_intent(
        task_id,
        event_id=event_id,
        repo=UPSTREAM,
        ref=REF,
        stream="commits",
        payload_digest=recorded_payload_digest or payload_digest(task),
    )
    ledger.mark_intent_creating(task_id)
    created_number = number if intent_number is None else intent_number
    ledger.mark_intent_created(
        task_id, created_number, f"https://github.com/{TARGET}/issues/{created_number}"
    )
    if verified:
        ledger.mark_intent_verified(
            task_id,
            "2024-01-01T00:00:00Z",
            recorded_body_digest or digest_text(text),
        )
    ledger.record_disposition(
        task_id,
        "deferred",
        evidence={"event_id": event_id, "issue_number": number, "issue_url": issue_url},
    )
    return text


def _add_issue(
    fake: FakeGitHub,
    body: str,
    *,
    number: int | None = None,
    state: str = "open",
    pull_request: bool = False,
) -> dict[str, Any]:
    return fake.repo(TARGET).add_issue(
        number=number, title="upstream task", state=state, body=body, pull_request=pull_request
    )


def _export(monkeypatch: pytest.MonkeyPatch, config: Config, client: Any, *extra: str) -> int:
    """Run the real CLI ``export`` against the fake transport (no socket, no token)."""
    monkeypatch.setattr("upstream_sync.runtime.build_client", lambda *args, **kwargs: client)
    return int(cli_main(["export", "--config", str(config.config_path), *extra]))


def _assert_empty_stdout(stdout: str, *, expect_json: bool = False) -> dict[str, Any] | None:
    """A fatal export prints no task stream; with ``--json`` only the error envelope."""
    if not expect_json:
        assert stdout == "", f"a failed export must not print a partial task stream: {stdout!r}"
        return None
    payload = json.loads(stdout)
    assert payload["ok"] is False
    assert "tasks" not in payload
    return payload


def _state_document(fake: FakeGitHub) -> dict[str, Any]:
    content = fake.repo(TARGET).files[STATE_REF][STATE_LEDGER_PATH].content
    return decode_document(content)


def _write_state_document(fake: FakeGitHub, document: dict[str, Any]) -> None:
    fake.repo(TARGET).add_file(STATE_LEDGER_PATH, encode_document(document), branch=STATE_REF)


# --------------------------------------------------------------------------
# happy path
# --------------------------------------------------------------------------
def test_u11_export_remote_happy_path_across_pages_of_issues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every recorded task is recovered from its issue, in ledger order, across all pages."""
    config = _config(tmp_path)
    fake, client = _fake(page_size=2)
    tasks = [_task(to_sha=sha, title=f"Task {index}") for index, sha in enumerate((SHA_B, SHA_C, SHA_D))]
    numbers = (10, 11, 12)
    for task, number in zip(tasks, numbers, strict=True):
        _add_issue(fake, _issue_body(task), number=number)
    # Unrelated issues (and a pull request) share the pages: complete pagination must not
    # confuse the export or stop early.
    _add_issue(fake, "plain prose, no envelope", number=1)
    _add_issue(fake, "another plain issue", number=2, state="closed")
    _add_issue(fake, _issue_body(_task(to_sha=SHA_E)), number=3, pull_request=True)
    with _remote(client) as ledger:
        for task, number in zip(tasks, numbers, strict=True):
            _seed_record(ledger, task, number=number)
        order = [record.task_id for record in ledger.list_records()]
        assert sorted(order) == sorted(task["task_id"] for task in tasks)
        expected = sorted(tasks, key=lambda task: order.index(task["task_id"]))
    fake.reset_requests()

    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert "not exported" not in captured.err
    lines = captured.out.splitlines()
    assert len(lines) == 3
    assert all(line for line in lines)
    assert taskgen.parse_jsonl(captured.out) == expected
    assert [contracts.dumps_canonical(task) for task in expected] == lines
    assert {request.method for request in fake.requests} == {"GET"}


def test_u11_export_remote_missing_document_is_not_initialised_not_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A missing state ref still exports exit 0, but JSONL says the ledger never existed."""
    config = _config(tmp_path)
    fake, client = _fake()
    with _remote(client):
        pass  # no document at all: nothing recorded
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert (
        "export: the ledger is not initialised — an empty stream here does NOT mean all tasks were processed"
    ) in captured.err
    assert {request.method for request in fake.requests} <= {"GET"}


# --------------------------------------------------------------------------
# fatal: a recorded task that cannot be proven prints no task
# --------------------------------------------------------------------------
def test_u11_export_remote_missing_issue_is_an_error_not_a_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=9)  # issue #9 is never created
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err
    assert "missing" in captured.err


def test_u11_export_remote_missing_issue_json_envelope_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=9)
    assert _export(monkeypatch, config, client, "--json") == 6
    captured = capsys.readouterr()
    payload = _assert_empty_stdout(captured.out, expect_json=True)
    assert payload is not None
    assert payload["kind"] == "state"
    assert payload["exit_code"] == "6"


def test_u11_export_remote_edited_body_outside_the_envelope_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One changed character after the closing marker still breaks the recorded body digest."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    honest = _issue_body(task)
    edited = honest + "an operator appended one line\n"
    _add_issue(fake, edited, number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, body=honest)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 3
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err
    assert "body" in captured.err and "digest" in captured.err


def test_u11_export_remote_edited_body_inside_the_envelope_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An edit inside the fenced JSON is caught by the same drift anchor."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    honest = _issue_body(task)
    tampered = copy.deepcopy(task)
    tampered["title"] = "tampered title"
    edited = _envelope(contracts.dumps_canonical(tampered))
    _add_issue(fake, edited, number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, body=honest)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 3
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err


def test_u11_export_remote_tampered_payload_with_matching_body_digest_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Even a body the ledger might have verified cannot carry a payload with another digest."""
    config = _config(tmp_path)
    fake, client = _fake()
    honest = _task()
    tampered = copy.deepcopy(honest)
    tampered["title"] = "a different title"
    contracts.validate(tampered, "task")  # schema-valid, identity still recomputes
    body = _envelope(contracts.dumps_canonical(tampered))
    _add_issue(fake, body, number=7)
    with _remote(client) as ledger:
        _seed_record(
            ledger,
            honest,
            number=7,
            body=body,
            recorded_payload_digest=payload_digest(honest),
        )
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 3
    _assert_empty_stdout(captured.out)
    assert "payload digest" in captured.err


def test_u11_export_remote_envelope_with_another_task_id_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The envelope's task id must be the record's: a self-consistent other task is refused."""
    config = _config(tmp_path)
    fake, client = _fake()
    recorded = _task(to_sha=SHA_B)
    other = _task(to_sha=SHA_C, title="Some other task")
    body = _issue_body(other)
    _add_issue(fake, body, number=7)
    with _remote(client) as ledger:
        _seed_record(
            ledger,
            recorded,
            number=7,
            body=body,
            recorded_payload_digest=payload_digest(other),
        )
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 3
    _assert_empty_stdout(captured.out)
    assert recorded["task_id"] in captured.err
    assert "identity" in captured.err


def test_u11_export_remote_record_issue_number_wins_over_a_disagreeing_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The record's evidence is the carrier: a lagging/disagreeing intent issue number is ignored.

    ``report._recorded_issue_number`` documents this: the intent's ``issue_number``/``issue_url``
    are verification bookkeeping, never the lookup key, so a pair that disagrees cannot redirect
    the export to another issue.
    """
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, intent_number=8)  # issue #8 does not exist
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert taskgen.parse_jsonl(captured.out) == [task]
    assert "not exported" not in captured.err


def test_u11_export_remote_missing_recorded_issue_never_falls_back_to_the_intent_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The record is the carrier even when the intent names a different, existing issue.

    Record #7 is absent, the intent says #8, and #8 carries an exact copy of the verified body:
    the export must fail closed on #7 (exit 6, no stream), never fall back to #8.
    """
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=8)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, intent_number=8)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "missing" in captured.err
    assert task["task_id"] in captured.err


@pytest.mark.parametrize("damage", ["marker-half-removed", "truncated-json", "no-marker"])
def test_u11_export_remote_damaged_envelope_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    honest = _issue_body(task)
    if damage == "marker-half-removed":
        body = honest.replace(taskgen.ENVELOPE_END_MARKER + "\n", "")
    elif damage == "truncated-json":
        canonical = contracts.dumps_canonical(task)
        body = _envelope(canonical[: len(canonical) // 2])
    else:  # no-marker: prose only
        body = "plain prose that carries no envelope at all\n"
    _add_issue(fake, body, number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, body=body)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 3
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err


def test_u11_export_remote_issue_url_of_another_repository_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The issue that carries the payload must be an issue of ``config.repository``."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    issue = _add_issue(fake, _issue_body(task), number=7)
    issue["html_url"] = f"https://github.com/{OTHER_TARGET}/issues/7"
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err
    assert "canonical issue" in captured.err


def test_u11_export_remote_issue_url_with_a_foreign_host_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The association is the canonical ``https://github.com/...`` issue, not just owner/repo."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    issue = _add_issue(fake, _issue_body(task), number=7)
    issue["html_url"] = f"https://mirror.example.invalid/{TARGET}/issues/7"
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "canonical issue" in captured.err


def test_u11_export_remote_pull_url_is_not_an_issue_carrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    issue = _add_issue(fake, _issue_body(task), number=7)
    issue["html_url"] = f"https://github.com/{TARGET}/pull/7"
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "canonical issue" in captured.err


def test_u11_export_remote_issue_url_with_a_query_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    issue = _add_issue(fake, _issue_body(task), number=7)
    issue["html_url"] = f"https://github.com/{TARGET}/issues/7?redirect=1"
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 6
    assert capsys.readouterr().out == ""


def test_u11_export_remote_issue_url_repository_case_is_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GitHub repository names are case-insensitive, so its canonical casing is accepted."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    issue = _add_issue(fake, _issue_body(task), number=7)
    issue["html_url"] = "https://github.com/example/camera/issues/7"
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    assert taskgen.parse_jsonl(capsys.readouterr().out) == [task]


def test_u11_export_remote_record_without_an_intent_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A record that lost its intent cannot be verified; it is corruption, not a skip."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    document = _state_document(fake)
    del document["intents"][task["task_id"]]
    _write_state_document(fake, document)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "no intent" in captured.err


def test_u11_export_remote_pull_request_is_not_an_issue_carrier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pull requests are reported by the REST issues list but never carry a task."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7, pull_request=True)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "missing" in captured.err


def test_u11_export_remote_missing_recorded_issue_is_never_replaced_by_a_forged_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The recorded issue is the carrier: a forged copy on another issue cannot stand in for it."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    honest = _issue_body(task)
    # The forged copy carries the *exact* verified envelope, but the ledger never recorded it.
    _add_issue(fake, honest, number=6)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)  # issue #7 is never created
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "missing" in captured.err
    assert task["task_id"] in captured.err


# --------------------------------------------------------------------------
# duplicates and forged carriers
# --------------------------------------------------------------------------
def test_u11_export_remote_ignores_duplicate_and_forged_carriers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the recorded issue number is a carrier; a second/forged issue is not exported."""
    config = _config(tmp_path)
    fake, client = _fake()
    recorded = _task(to_sha=SHA_B, title="The recorded task")
    honest = _issue_body(recorded)

    # A forged issue *before* the recorded one: it claims the recorded task id but carries a
    # different payload.  Searching "the issue that contains the task id" would find this first.
    forged_payload = copy.deepcopy(recorded)
    forged_payload["upstream"]["to_sha"] = SHA_C
    forged_body = _envelope(contracts.dumps_canonical(forged_payload))
    _add_issue(fake, forged_body, number=6)
    # A duplicate carrier: the exact same envelope on a second issue.
    _add_issue(fake, honest, number=8)
    # The recorded issue.
    _add_issue(fake, honest, number=7)
    # An envelope nobody recorded: ignored by export (reconcile reports it).
    _add_issue(fake, _issue_body(_task(to_sha=SHA_E, title="Unrecorded")), number=9)
    with _remote(client) as ledger:
        _seed_record(ledger, recorded, number=7)

    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert taskgen.parse_jsonl(captured.out) == [recorded]
    assert "not exported" not in captured.err


# --------------------------------------------------------------------------
# ruled skip categories (reported, exit unchanged)
# --------------------------------------------------------------------------
def test_u11_export_remote_closed_issue_is_a_reported_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7, state="closed")
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "issue-closed" in captured.err

    assert _export(monkeypatch, config, client, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_count"] == 0
    skipped = payload["skipped"]
    assert len(skipped) == 1
    assert skipped[0]["task_id"] == task["task_id"]
    assert skipped[0]["reason"] == report.SKIP_ISSUE_CLOSED
    assert "closed" in skipped[0]["detail"]


def test_u11_export_remote_unverifiable_issue_state_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An issue state the code does not understand is never treated as open."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7, state="locked")
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "unverifiable state" in captured.err


def test_u11_export_remote_intent_not_verified_is_a_reported_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, verified=False)
    assert _export(monkeypatch, config, client, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_count"] == 0
    assert [item["reason"] for item in payload["skipped"]] == [report.SKIP_NOT_VERIFIED]


def test_u11_export_remote_payload_for_another_repository_is_a_reported_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    foreign = _task(repository=OTHER_TARGET)
    _add_issue(fake, _issue_body(foreign), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, foreign, number=7)
    assert _export(monkeypatch, config, client, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_count"] == 0
    assert [item["reason"] for item in payload["skipped"]] == [report.SKIP_FOREIGN]


def test_u11_export_remote_maintainer_task_is_a_reported_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A maintainer id cannot be verified from a body alone: report, never trust it."""
    config = _config(tmp_path)
    fake, client = _fake()
    task = _maintainer_task()
    body = taskgen.render_issue_body(task, maintainer_key="issue:42")
    _add_issue(fake, body, number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7, body=body)
    assert _export(monkeypatch, config, client, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["task_count"] == 0
    assert [item["reason"] for item in payload["skipped"]] == [report.SKIP_MAINTAINER]


# --------------------------------------------------------------------------
# the ledger snapshot: never mix two revisions
# --------------------------------------------------------------------------
def _state_read_hook(fake: FakeGitHub, on_read: Any) -> None:
    """Serve the state document while letting the test act on the fake before each read."""

    def handler(request: Any, owner: str, repo: str, path: str) -> Any:
        on_read()
        target = fake.repo(f"{owner}/{repo}")
        ref = request.param("ref")
        branch = ref if ref in target.branches else target.default_branch
        entry = target.files.get(branch, {}).get(path)
        if entry is None:
            return (404, {"message": "Not Found"})
        return (
            200,
            {
                "type": "file",
                "encoding": "base64",
                "size": len(entry.content),
                "name": path.rsplit("/", 1)[-1],
                "path": path,
                "sha": entry.sha,
                "content": base64.b64encode(entry.content).decode("ascii"),
            },
        )

    fake.route("GET", "/repos/{owner}/{repo}/contents/{path:path}", handler)


def _bump_revision(fake: FakeGitHub) -> None:
    """Simulate a competing writer committing one CAS update to the document."""
    document = _state_document(fake)
    document["revision"] = int(document["revision"]) + 1
    _write_state_document(fake, document)


def test_u11_export_remote_ledger_moves_once_restarts_and_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    calls = {"reads": 0}

    def interfere() -> None:
        calls["reads"] += 1
        if calls["reads"] == 2:  # after the first revision read, during the record read
            _bump_revision(fake)

    _state_read_hook(fake, interfere)
    fake.reset_requests()
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert taskgen.parse_jsonl(captured.out) == [task]
    assert calls["reads"] >= 4, "the export must read the revision on both sides of the walk"


def test_u11_export_remote_ledger_keeps_moving_fails_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    reads = {"count": 0}

    def interfere() -> None:
        reads["count"] += 1
        _bump_revision(fake)

    _state_read_hook(fake, interfere)
    fake.reset_requests()
    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert "ledger changed during export" in captured.err
    assert "run again" in captured.err
    # Three bounded attempts, each with at least a revision read on both sides: a retry loop
    # that never gave up (or mixed revisions) would show up here.
    assert reads["count"] >= 2 * report.EXPORT_ATTEMPTS
    assert {request.method for request in fake.requests} == {"GET"}


# --------------------------------------------------------------------------
# permissions: read-only, and never the state write token
# --------------------------------------------------------------------------
def _forbidden_state_token() -> None:
    raise AssertionError("export must never read UPSTREAM_SYNC_STATE_TOKEN")


def test_u11_export_remote_restart_policy_is_pinned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Pin the literal policy: three attempts, two pauses (``backoff(1)``, ``backoff(2)``).

    ``report.EXPORT_ATTEMPTS`` is asserted literally so a mutation 3 → 5 fails here as well as on
    the paused/walked counters; a removed pause or a forced-zero delay fails the delay list.
    """
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    ledger = _remote(client, cas_backoff=0.5, rand=lambda: 0.0)
    with ledger:
        _seed_record(ledger, task, number=7)
    # The CLI builds its own RemoteLedger; hand it the deterministic one so the pause delays
    # are pinned instead of depending on the production jitter source.
    monkeypatch.setattr("upstream_sync.cli.RemoteLedger", lambda *args, **kwargs: ledger)

    def interfere() -> None:
        _bump_revision(fake)

    _state_read_hook(fake, interfere)
    fake.reset_requests()
    delays: list[float] = []
    monkeypatch.setattr("time.sleep", delays.append)

    exit_code = _export(monkeypatch, config, client, "--format", "jsonl")
    captured = capsys.readouterr()
    assert exit_code == 6
    _assert_empty_stdout(captured.out)
    assert report.EXPORT_ATTEMPTS == 3
    walks = [request for request in fake.requests if request.path.endswith("/issues")]
    assert len(walks) == 3
    # ``backoff(1) = 0.5 * 2**0`` and ``backoff(2) = 0.5 * 2**1``, un-jittered by rand=0.0.
    assert delays == [0.5, 1.0]


def test_u11_export_remote_is_get_only_and_never_reads_the_state_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    fake.reset_requests()
    monkeypatch.setenv("UPSTREAM_SYNC_STATE_TOKEN", "state-write-token-sentinel")
    monkeypatch.setattr("upstream_sync.runtime._state_token", _forbidden_state_token)

    assert _export(monkeypatch, config, client, "--format", "jsonl") == 0
    captured = capsys.readouterr()
    assert taskgen.parse_jsonl(captured.out) == [task]
    assert {request.method for request in fake.requests} == {"GET"}
    assert "state-write-token-sentinel" not in captured.out
    assert "state-write-token-sentinel" not in captured.err


def test_u11_export_remote_unreadable_contents_is_an_auth_error_not_an_empty_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A visible repository whose contents the token cannot read is exit 5, never "no tasks"."""
    config = _config(tmp_path)
    fake, client = _fake()
    fake.set_visibility(TARGET, "private")
    fake.queue("GET", f"/repos/{TARGET}/contents", (404, {"message": "Not Found"}))
    exit_code = _export(monkeypatch, config, client, "--json")
    captured = capsys.readouterr()
    assert exit_code == 5
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "auth"
    assert payload["exit_code"] == "5"
    assert "tasks" not in payload
    assert "Contents: read" in payload["detail"]


def test_u11_export_remote_without_a_client_is_a_config_error(tmp_path: Path) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
        with pytest.raises(ConfigError, match="requires a GitHub client"):
            report.export_tasks(config, ledger)


# --------------------------------------------------------------------------
# output contract: the JSON envelope and the API shape
# --------------------------------------------------------------------------
def test_u11_export_remote_json_envelope_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    assert _export(monkeypatch, config, client, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "export"
    assert payload["repository"] == TARGET
    assert payload["state_mode"] == "remote"
    assert payload["ledger_available"] is True
    assert payload["ledger_state"] == "ready"
    assert payload["format"] == "jsonl"
    assert payload["task_count"] == 1
    assert payload["tasks"] == [task]
    assert payload["skipped_count"] == 0
    assert payload["skipped"] == []


def test_u11_export_remote_report_api_returns_the_same_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    with _remote(client) as reader:
        result = report.export_tasks(config, reader, client)
        lines = list(report.export_jsonl(config, reader, client))
    assert result.tasks == (task,)
    assert result.skipped == ()
    assert result.ledger_state == report.LEDGER_READY
    assert lines == [contracts.dumps_canonical(task) + "\n"]


# --------------------------------------------------------------------------
# the local path is unchanged (and needs no client at all)
# --------------------------------------------------------------------------
_LOCAL_CONFIG = _CONFIG.replace('state_mode = "remote"', 'state_mode = "local"').replace(
    'scan_owner = "cloud"', 'scan_owner = "local"'
)


def _seed_local(
    path: Path,
    task: dict[str, Any],
    *,
    number: int = 7,
    clock: _Clock | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with LocalLedger(path, clock=clock) as ledger:
        body = _issue_body(task)
        task_id = task["task_id"]
        issue_url = f"https://github.com/{TARGET}/issues/{number}"
        ledger.begin_intent(
            task_id,
            event_id=task["upstream"]["event_id"],
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=task,
        )
        ledger.mark_intent_creating(task_id)
        ledger.mark_intent_created(task_id, number, issue_url)
        ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", digest_text(body))
        ledger.record_disposition(
            task_id,
            "deferred",
            evidence={
                "event_id": task["upstream"]["event_id"],
                "issue_number": number,
                "issue_url": issue_url,
            },
        )


def _forbidden_client(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a local export must not build a GitHub client")


def test_u11_export_local_path_is_byte_identical_and_needs_no_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path, text=_LOCAL_CONFIG)
    state_path = tmp_path / ".upstream-sync" / "ledger.sqlite"
    first = _task(to_sha=SHA_B, title="First recorded range")
    second = _task(to_sha=SHA_C, title="Second recorded range")
    clock = _Clock()
    _seed_local(state_path, first, number=1, clock=clock)
    _seed_local(state_path, second, number=2, clock=clock)
    monkeypatch.setattr("upstream_sync.runtime.build_client", _forbidden_client)

    assert _export(monkeypatch, config, None, "--format", "jsonl") == 0
    out = capsys.readouterr().out
    with LocalLedger(state_path, read_only=True) as reader:
        expected = "".join(report.export_jsonl(config, reader))
    assert out == expected
    assert [json.loads(line) for line in out.splitlines()] == [first, second]

    assert _export(monkeypatch, config, None, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state_mode"] == "local"
    assert payload["task_count"] == 2
    assert payload["ledger_state"] == "ready"


# --------------------------------------------------------------------------
# F02 — a hand-edited record fails every read-only command (exit 6, no output)
# --------------------------------------------------------------------------
def _status(monkeypatch: pytest.MonkeyPatch, config: Config, client: Any, *extra: str) -> int:
    """Run the real CLI ``status`` against the fake transport (no socket, no token)."""
    monkeypatch.setattr("upstream_sync.runtime.build_client", lambda *args, **kwargs: client)
    return int(cli_main(["status", "--config", str(config.config_path), *extra]))


def _reconcile(monkeypatch: pytest.MonkeyPatch, config: Config, client: Any, *extra: str) -> int:
    """Run the real CLI ``reconcile`` against the fake transport (no socket, no token)."""
    monkeypatch.setattr("upstream_sync.runtime.build_client", lambda *args, **kwargs: client)
    return int(cli_main(["reconcile", "--config", str(config.config_path), *extra]))


def _edit_record_evidence(fake: FakeGitHub, task_id: str, number: int) -> None:
    """Change ``evidence.issue_number`` in the stored document, leaving both digests alone."""
    document = _state_document(fake)
    document["records"][task_id]["evidence"]["issue_number"] = number
    document["records"][task_id]["evidence"]["issue_url"] = f"https://github.com/{TARGET}/issues/{number}"
    _write_state_document(fake, document)


def test_f02_remote_edited_evidence_fails_status_export_and_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    task = _task()
    _add_issue(fake, _issue_body(task), number=7)
    with _remote(client) as ledger:
        _seed_record(ledger, task, number=7)
    _edit_record_evidence(fake, task["task_id"], 9)

    # status: a failed command, never a status document
    assert _status(monkeypatch, config, client, "--json") == 6
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "corruption"
    assert "upstreams" not in payload
    assert task["task_id"] in payload["detail"]

    # export: no task on stdout, the task id is named on stderr
    assert _export(monkeypatch, config, client, "--format", "jsonl") == 6
    captured = capsys.readouterr()
    _assert_empty_stdout(captured.out)
    assert task["task_id"] in captured.err
    assert "evidence" in captured.err

    # reconcile: a failed command, never a findings document
    assert _reconcile(monkeypatch, config, client, "--json") == 6
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "corruption"
    assert "findings" not in payload
    assert task["task_id"] in payload["detail"]


# --------------------------------------------------------------------------
# F03 — the ledger state is machine-readable, and a read failure is not a state
# --------------------------------------------------------------------------
def _initialise_empty_remote_ledger(client: Any) -> None:
    """Create a real (initialised) state document that holds neither intents nor records."""
    with _remote(client) as ledger:
        ledger.acquire_writer("scan", "runner-a", lease_seconds=60).release()


def test_f03_status_distinguishes_not_initialised_empty_and_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()

    # 1. no persisted document: not-initialised, and not "available"
    assert _status(monkeypatch, config, client, "--json") == 0
    ledger_view = json.loads(capsys.readouterr().out)["ledger"]
    assert ledger_view["state"] == "not-initialised"
    assert ledger_view["available"] is False
    assert ledger_view["revision"] is None

    # 2. the document appears between two status calls: the state refreshes to "empty"
    _initialise_empty_remote_ledger(client)
    assert _status(monkeypatch, config, client, "--json") == 0
    ledger_view = json.loads(capsys.readouterr().out)["ledger"]
    assert ledger_view["state"] == "empty"
    assert ledger_view["available"] is True
    assert ledger_view["revision"] == 0

    # 3. a document with an intent is "ready"
    with _remote(client) as ledger:
        _seed_record(ledger, _task(), number=7)
    assert _status(monkeypatch, config, client, "--json") == 0
    ledger_view = json.loads(capsys.readouterr().out)["ledger"]
    assert ledger_view["state"] == "ready"
    assert ledger_view["available"] is True


def test_f03_export_json_reports_not_initialised_and_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    fake, client = _fake()
    assert _export(monkeypatch, config, client, "--json") == 0
    not_initialised = json.loads(capsys.readouterr().out)
    assert not_initialised["ledger_state"] == "not-initialised"
    assert not_initialised["ledger_available"] is False
    assert not_initialised["task_count"] == 0

    _initialise_empty_remote_ledger(client)
    assert _export(monkeypatch, config, client, "--json") == 0
    empty = json.loads(capsys.readouterr().out)
    assert empty["ledger_state"] == "empty"
    assert empty["ledger_available"] is True
    assert empty["task_count"] == 0
    assert empty["skipped"] == []


def test_f03_status_read_failure_stays_a_failed_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """403/404 on the contents root, a transport error and a corrupt document are failures."""
    config = _config(tmp_path)

    # An absent document on a repository whose contents the token cannot read is exit 5.
    fake, client = _fake()
    fake.set_visibility(TARGET, "private")
    fake.queue("GET", f"/repos/{TARGET}/contents", (404, {"message": "Not Found"}))
    assert _status(monkeypatch, config, client, "--json") == 5
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "auth"
    assert "upstreams" not in payload

    # A transport error is exit 4, not an empty status.
    fake, client = _fake()
    fake.queue("GET", f"/repos/{TARGET}/contents/{STATE_LEDGER_PATH}", OSError("socket closed"))
    assert _status(monkeypatch, config, client, "--json") == 4
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "network"
    assert "upstreams" not in payload

    # A corrupt document is exit 6, not "not initialised".
    fake, client = _fake()
    _initialise_empty_remote_ledger(client)
    fake.repo(TARGET).add_file(STATE_LEDGER_PATH, b'{"schema_version": "9"}', branch=STATE_REF)
    assert _status(monkeypatch, config, client, "--json") == 6
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["kind"] == "corruption"
    assert "upstreams" not in payload

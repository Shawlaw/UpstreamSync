"""Claim-time issue standing (``upstream_sync.report.issue_standing``).

The helper is the package half of the stale-task-authorization fix: it re-reads the **current**
state of the issue a trusted disposition record points at, with one complete read-only issue
walk, and returns a fact for every requested task id instead of raising on a hostile body.  It
must reuse the remote export chain's own rules (the canonical issue URL, ``digest_text`` and
``taskgen.parse_issue_body``) rather than implement them again.

Everything here runs against the in-memory GitHub fake (no socket, no token) and a real local
ledger; the consumer's own claim behaviour is covered in ``test_local_consumer.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport
from support.gitgraph import make_client

from upstream_sync import contracts, report, taskgen
from upstream_sync.config import Config, load_config
from upstream_sync.errors import ConfigError, NetworkError, StateError
from upstream_sync.ledger import LocalLedger, digest_text

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET = "Example/Camera"
UPSTREAM = "Example/Upstream"
REF = "refs/heads/main"
ISSUE = 7

_CONFIG = f"""\
schema_version = "1.0.0"
repository = "{TARGET}"
scan_owner = "local"
execution_owner = "local"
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
@pytest.fixture()
def config(tmp_path: Path) -> Config:
    path = tmp_path / "upstream-sync.toml"
    path.write_text(_CONFIG, encoding="utf-8")
    return load_config(path)


@pytest.fixture()
def task() -> dict[str, Any]:
    return contracts.loads_strict(
        (REPO_ROOT / "contracts" / "issue-task" / "v1" / "fixtures" / "task.valid.json").read_text(
            encoding="utf-8"
        ),
        max_bytes=None,
    )


@pytest.fixture()
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "ledger.sqlite"


def _seed(
    path: Path,
    payload: dict[str, Any],
    *,
    intent_issue: int = ISSUE,
    record_issue: int = ISSUE,
    body: str | None = None,
) -> str:
    """Record one task exactly as ``scan --apply`` would; returns the body it verified.

    ``body`` overrides the rendered envelope (used only to model a ledger whose verified body no
    longer belongs to this task).  ``intent_issue``/``record_issue`` may disagree so a test can
    prove the *record* is the carrier, never the intent.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    body = taskgen.render_issue_body(payload) if body is None else body
    task_id = payload["task_id"]
    issue_url = f"https://github.com/{TARGET}/issues/{record_issue}"
    with LocalLedger(path) as ledger:
        ledger.begin_intent(
            task_id,
            event_id=payload["upstream"]["event_id"],
            repo=UPSTREAM,
            ref=REF,
            stream="commits",
            payload=payload,
        )
        ledger.mark_intent_creating(task_id)
        ledger.mark_intent_created(
            task_id, intent_issue, f"https://github.com/{TARGET}/issues/{intent_issue}"
        )
        ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", digest_text(body))
        ledger.record_disposition(
            task_id,
            "deferred",
            evidence={
                "event_id": payload["upstream"]["event_id"],
                "issue_number": record_issue,
                "issue_url": issue_url,
            },
        )
    return body


def _second_task() -> dict[str, Any]:
    """A second, distinct upstream task for the same target (different task id)."""
    return taskgen.build_task(
        source="upstream-sync",
        target_repo=TARGET,
        type="upstream.port",
        priority_hint="P2",
        title="Port another range",
        requirements=["Port it"],
        acceptance=["Tests pass"],
        upstream=taskgen.UpstreamEvent(
            repository=UPSTREAM,
            ref=REF,
            event_id="commit-range:range",
            to_sha="d" * 40,
            from_sha="c" * 40,
            commits=("d" * 40,),
        ),
    )


def _tracker(*, issues: list[dict[str, Any]] | None = None) -> FakeGitHub:
    fake = FakeGitHub()
    repo = fake.add_repo(TARGET)
    for issue in issues or ():
        repo.issues.append(issue)
    return fake


def _standing(
    config: Config, state_path: Path, fake: FakeGitHub, task_ids: list[str]
) -> dict[str, report.IssueStanding]:
    client = make_client(FakeTransport(fake))
    with LocalLedger(state_path, read_only=True) as ledger:
        return report.issue_standing(config, task_ids, ledger, client)


# --------------------------------------------------------------------------
# the facts one walk produces
# --------------------------------------------------------------------------
def test_issue_standing_reports_an_open_issue_and_its_current_body(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    body = _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, title="upstream task", state="open", body=body)

    standing = _standing(config, state_path, fake, [task["task_id"]])

    item = standing[task["task_id"]]
    assert item.issue_number == ISSUE
    assert item.exists is True
    assert item.state == "open"
    assert item.url == f"https://github.com/{TARGET}/issues/{ISSUE}"
    assert item.canonical_url is True
    assert item.body_digest == digest_text(body)
    assert item.carries_task_id is True


def test_issue_standing_uses_one_issue_walk_for_the_whole_batch(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    second = _second_task()
    first_body = _seed(state_path, task)
    second_body = _seed(state_path, second, intent_issue=8, record_issue=8)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=first_body)
    fake.repo(TARGET).add_issue(number=8, state="open", body=second_body)

    standing = _standing(config, state_path, fake, [task["task_id"], second["task_id"]])

    assert set(standing) == {task["task_id"], second["task_id"]}
    assert all(item.exists for item in standing.values())
    issue_requests = [request for request in fake.requests if request.path.endswith("/issues")]
    assert len(issue_requests) == 1, "the batch must be answered by one complete issue walk"
    assert issue_requests[0].param("state") == "all"
    assert issue_requests[0].method == "GET"


def test_issue_standing_walks_issues_with_get_only(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    body = _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=body)

    _standing(config, state_path, fake, [task["task_id"]])

    assert fake.requests, "the walk must have happened"
    assert {request.method for request in fake.requests} == {"GET"}
    assert all(request.path == f"/repos/{TARGET}/issues" for request in fake.requests)


def test_issue_standing_ignores_pull_requests(config: Config, state_path: Path, task: dict[str, Any]) -> None:
    """The REST issues list includes pull requests; a PR is not the task's issue carrier."""
    body = _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", pull_request=True, body=body)
    fake.repo(TARGET).add_issue(number=8, state="open", body="unrelated")

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.issue_number == ISSUE
    assert item.exists is False, "a pull request at the recorded number is not the issue"


def test_issue_standing_reports_a_missing_issue_without_raising(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    _seed(state_path, task)
    fake = _tracker()

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.issue_number == ISSUE
    assert item.exists is False
    assert item.state is None
    assert item.url is None
    assert item.canonical_url is False
    assert item.body_digest is None
    assert item.carries_task_id is False


def test_issue_standing_reports_a_foreign_issue_url(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    body = _seed(state_path, task)
    fake = _tracker()
    issue = fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=body)
    issue["html_url"] = f"https://github.com/Example/Other/issues/{ISSUE}"

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.exists is True
    assert item.url == f"https://github.com/Example/Other/issues/{ISSUE}"
    assert item.canonical_url is False, "only the exact target issue URL is the canonical carrier"


def test_issue_standing_reports_an_edited_body(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    body = _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=body + "\nan operator edit\n")

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.exists is True and item.state == "open"
    assert item.body_digest != digest_text(body)
    assert item.carries_task_id is True, "the edit is outside the envelope, so it still parses"


def test_issue_standing_reports_a_replaced_envelope(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    """A body that is a valid envelope of *another* task does not carry this task id.

    The ledger digest matches here on purpose: this is the defence-in-depth case where the
    digest anchor alone would accept the body, so the envelope pin must refuse it.
    """
    other_body = taskgen.render_issue_body(_second_task())
    _seed(state_path, task, body=other_body)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=other_body)

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.body_digest == digest_text(other_body)
    assert item.carries_task_id is False


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("not an envelope at all", id="prose"),
        pytest.param(
            "<!-- issue-task:v1 -->\nbroken fence\n<!-- /issue-task -->",
            id="broken-envelope",
        ),
        pytest.param("x" * (64 * 1024 + 1), id="over-64k"),  # over the parser's 64 KiB limit
    ],
)
def test_issue_standing_tolerates_a_hostile_body(
    config: Config, state_path: Path, task: dict[str, Any], body: str
) -> None:
    """An issue body is hostile data: the outcome is a fact, never an exception."""
    _seed(state_path, task, body=body)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=body)

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.exists is True
    assert item.carries_task_id is False
    assert item.body_digest == digest_text(body)


def test_issue_standing_uses_the_record_not_the_intent_as_the_carrier(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    """The carrier is the disposition record's issue number, exactly like the remote export."""
    body = _seed(state_path, task, intent_issue=9, record_issue=ISSUE)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=body)
    fake.repo(TARGET).add_issue(number=9, state="closed", body="another body")

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.issue_number == ISSUE, "the record, not the intent, names the issue"
    assert item.exists is True
    assert item.state == "open"


def test_issue_standing_reports_an_unknown_task_id(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", body=taskgen.render_issue_body(task))

    item = _standing(config, state_path, fake, ["task-does-not-exist"])["task-does-not-exist"]

    assert item.issue_number is None
    assert item.exists is False


# --------------------------------------------------------------------------
# fail-closed inputs
# --------------------------------------------------------------------------
def test_issue_standing_requires_a_ledger(config: Config, state_path: Path, task: dict[str, Any]) -> None:
    _seed(state_path, task)
    client = make_client(FakeTransport(_tracker()))

    with pytest.raises(StateError, match="trusted ledger is missing"):
        report.issue_standing(config, [task["task_id"]], None, client)


def test_issue_standing_requires_a_validated_config(state_path: Path, task: dict[str, Any]) -> None:
    _seed(state_path, task)
    client = make_client(FakeTransport(_tracker()))

    with LocalLedger(state_path, read_only=True) as ledger, pytest.raises(ConfigError):
        report.issue_standing({"repository": TARGET}, [task["task_id"]], ledger, client)  # type: ignore[arg-type]


def test_issue_standing_propagates_a_read_failure(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    """A walk that cannot be completed raises; the caller fails closed before claiming."""
    _seed(state_path, task)
    fake = _tracker()
    fake.queue("GET", "/repos/{owner}/{repo}/issues", NetworkError("connection reset"))

    with pytest.raises(NetworkError):
        _standing(config, state_path, fake, [task["task_id"]])


def test_issue_standing_treats_a_pull_request_only_repository_as_missing(
    config: Config, state_path: Path, task: dict[str, Any]
) -> None:
    """A walk that returns only pull requests proves the issue is gone, not that it is there."""
    _seed(state_path, task)
    fake = _tracker()
    fake.repo(TARGET).add_issue(number=ISSUE, state="open", pull_request=True, body="pr body")

    item = _standing(config, state_path, fake, [task["task_id"]])[task["task_id"]]

    assert item.exists is False

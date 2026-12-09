"""U08 — the example local consumer (``examples/local-consumer/consumer.py``).

The example is a deliverable, so it is tested like one: it claims a task exactly once, refuses
a second claim while the lease is live, takes over an expired lease only with a proven
liveness check (and bumps the revision), never yields a second valid claim when only the
executor name changed, writes a hand-off snapshot that validates against
``contracts/issue-task/v1/state.schema.json``, and refuses maintainer payloads, foreign
repositories and unverifiable tasks.  Nothing it does executes a model, a shell or upstream
code — the import-surface test proves it cannot even reach ``subprocess`` or a network module.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import sqlite3
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from upstream_sync import CONTRACT_VERSION, contracts, report, taskgen
from upstream_sync.config import Config, load_config
from upstream_sync.ledger import LocalLedger

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSUMER_PATH = REPO_ROOT / "examples" / "local-consumer" / "consumer.py"
TARGET = "Example/Camera"
UPSTREAM = "Example/Upstream"
REF = "refs/heads/main"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40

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
# module loading and fixtures
# --------------------------------------------------------------------------
@pytest.fixture(scope="module")
def consumer() -> ModuleType:
    """Import ``examples/local-consumer/consumer.py`` as a module (the directory is not a package)."""
    spec = importlib.util.spec_from_file_location("u08_local_consumer", CONSUMER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["u08_local_consumer"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def task() -> dict[str, Any]:
    """The pinned contract fixture: target ``Example/Camera``, upstream ``Example/Upstream``."""
    return contracts.loads_strict(
        (REPO_ROOT / "contracts" / "issue-task" / "v1" / "fixtures" / "task.valid.json").read_text(
            encoding="utf-8"
        ),
        max_bytes=None,
    )


@pytest.fixture()
def config(tmp_path: Path) -> Config:
    path = tmp_path / "upstream-sync.toml"
    path.write_text(_CONFIG, encoding="utf-8")
    return load_config(path)


@pytest.fixture()
def state_path(tmp_path: Path) -> Path:
    return tmp_path / ".upstream-sync" / "ledger.sqlite"


def _seed_ledger(path: Path, payload: dict[str, Any], *, issue_number: int = 7) -> None:
    """Record one task exactly as ``scan --apply`` would: intent -> created -> verified -> record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    task_id = payload["task_id"]
    event_id = payload["upstream"]["event_id"]
    with LocalLedger(path) as ledger:
        ledger.begin_intent(
            task_id,
            event_id=event_id,
            repo=payload["upstream"]["repository"],
            ref=payload["upstream"]["ref"],
            stream="commits",
            payload=payload,
        )
        ledger.mark_intent_creating(task_id)
        ledger.mark_intent_created(
            task_id, issue_number, f"https://github.com/{TARGET}/issues/{issue_number}"
        )
        ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", "c" * 64)
        ledger.record_disposition(
            task_id,
            "deferred",
            evidence={
                "event_id": event_id,
                "issue_number": issue_number,
                "issue_url": f"https://github.com/{TARGET}/issues/{issue_number}",
            },
        )


def _export_line(config: Config, state_path: Path) -> str:
    """The real producer side: ``upstream-sync export --format jsonl`` output for this task."""
    with LocalLedger(state_path, read_only=True) as reader:
        return "".join(report.export_jsonl(config, reader))


def _run(
    consumer: ModuleType,
    config: Config,
    *,
    stdin: str = "",
    extra: list[str] | None = None,
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return int(consumer.main(["--config", str(config.config_path), *(extra or [])]))


def _claims(store_path: Path) -> list[sqlite3.Row]:
    with sqlite3.connect(str(store_path)) as connection:
        connection.row_factory = sqlite3.Row
        return list(connection.execute("SELECT * FROM claims ORDER BY task_id"))


def _row(store_path: Path, task_id: str) -> sqlite3.Row:
    with sqlite3.connect(str(store_path)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM claims WHERE task_id = ?", (task_id,)).fetchone()
    assert row is not None
    return row


def _line(payload: dict[str, Any]) -> str:
    return taskgen.to_jsonl([payload])


class _Tick:
    """A clock the test can move forward, so lease expiry is deterministic."""

    def __init__(self, value: float = 1_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def _upstream_event(
    to_sha: str, *, from_sha: str | None = SHA_A, repository: str = UPSTREAM
) -> taskgen.UpstreamEvent:
    return taskgen.UpstreamEvent(
        repository=repository,
        ref=REF,
        event_id="commit-range:range",
        to_sha=to_sha,
        from_sha=from_sha,
        commits=(to_sha,),
    )


# --------------------------------------------------------------------------
# claiming
# --------------------------------------------------------------------------
def test_u08_local_consumer_claims_a_task_once(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff = tmp_path / "handoff"
    code = _run(
        consumer,
        config,
        stdin=_export_line(config, state_path),
        extra=["--store", str(store), "--handoff-dir", str(handoff)],
        monkeypatch=monkeypatch,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    rows = _claims(store)
    assert len(rows) == 1
    claim = rows[0]
    assert claim["task_id"] == task["task_id"]
    assert claim["state"] == "CLAIMED"
    assert claim["revision"] == 1
    assert claim["executor"] == "local-1"

    assert sorted(path.name for path in handoff.iterdir()) == sorted(
        [f"{task['task_id']}.task.json", f"{task['task_id']}.state.json"]
    )
    task_file = contracts.loads_strict(
        (handoff / f"{task['task_id']}.task.json").read_text(encoding="utf-8"), max_bytes=None
    )
    assert task_file == task
    snapshot = contracts.loads_strict(
        (handoff / f"{task['task_id']}.state.json").read_text(encoding="utf-8"), max_bytes=None
    )
    contracts.validate(snapshot, "state")
    assert snapshot["state"] == "CLAIMED"
    assert snapshot["executor"] == "local"
    assert snapshot["repository"] == TARGET
    assert snapshot["issue_number"] == 7
    assert snapshot["lease_owner"] == "local-1"
    assert snapshot["revision"] == 1
    assert snapshot["base_sha"] == task["upstream"]["to_sha"]
    assert snapshot["head_sha"] is None
    assert snapshot["round"] == 0
    assert snapshot["attempt"] == 1
    assert snapshot["pr_number"] is None
    assert snapshot["next_eligible_at"] == snapshot["lease_until"]
    assert "stopped" in captured.out
    assert not list(tmp_path.glob("handoff/*.exec*"))


def test_u08_local_consumer_refuses_a_second_live_claim(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff = tmp_path / "handoff"
    line = _line(task)
    extra = ["--store", str(store), "--handoff-dir", str(handoff), "--executor", "first"]
    assert _run(consumer, config, stdin=line, extra=extra, monkeypatch=monkeypatch) == 0
    capsys.readouterr()
    second = [*extra[:-1], "second"]  # same store, a different executor name
    assert _run(consumer, config, stdin=line, extra=second, monkeypatch=monkeypatch) == 6
    captured = capsys.readouterr()
    assert "already claimed" in captured.err
    assert "live" in captured.err
    rows = _claims(store)
    assert len(rows) == 1
    assert (rows[0]["revision"], rows[0]["executor"]) == (1, "first")


def test_u08_local_consumer_takeover_of_an_expired_lease_needs_liveness(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    store_path = tmp_path / "claims.sqlite"
    # Seed an *expired* claim of an earlier executor (fake clock: the lease is in the past).
    store = consumer.ClaimStore(store_path, clock=lambda: 1_000_000.0)
    outcome = store.claim(
        task["task_id"],
        executor="old-machine",
        lease_seconds=60,
        snapshot_for=lambda revision, lease_until: consumer.build_handoff_snapshot(
            task,
            repository=TARGET,
            issue_number=7,
            executor="old-machine",
            lease_until=lease_until,
            revision=revision,
        ),
    )
    assert (outcome.claim.revision, outcome.claim.executor) == (1, "old-machine")

    line = _line(task)
    extra = ["--store", str(store_path), "--handoff-dir", str(tmp_path / "handoff"), "--executor", "new"]
    # No proof that the old owner is gone: fail closed.
    assert _run(consumer, config, stdin=line, extra=extra, monkeypatch=monkeypatch) == 6
    assert "liveness is unproven" in capsys.readouterr().err
    assert _row(store_path, task["task_id"])["revision"] == 1
    # The operator explicitly confirmed it (or a real hook proved it): take over and bump.
    assert (
        _run(
            consumer,
            config,
            stdin=line,
            extra=[*extra, "--take-over-expired"],
            monkeypatch=monkeypatch,
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "takeover" in captured.out
    row = _row(store_path, task["task_id"])
    assert (row["revision"], row["executor"]) == (2, "new")


def test_u08_local_consumer_liveness_hook_controls_takeover(
    consumer: ModuleType, task: dict[str, Any], tmp_path: Path
) -> None:
    """The store API refuses without a hook and takes over only when the hook says so."""
    clock = _Tick()
    store = consumer.ClaimStore(tmp_path / "claims.sqlite", clock=clock)

    def snapshot(revision: int, lease_until: str) -> dict[str, Any]:
        return consumer.build_handoff_snapshot(
            task,
            repository=TARGET,
            issue_number=7,
            executor="probe",
            lease_until=lease_until,
            revision=revision,
        )

    store.claim(task["task_id"], executor="a", lease_seconds=30, snapshot_for=snapshot)
    with pytest.raises(consumer.ClaimRefused):
        store.claim(task["task_id"], executor="b", lease_seconds=30, snapshot_for=snapshot)
    with pytest.raises(consumer.ClaimRefused):
        # Expired, but nobody proved the previous owner is gone: fail closed.
        clock.value += 120
        store.claim(task["task_id"], executor="b", lease_seconds=30, snapshot_for=snapshot)
    proven = store.claim(
        task["task_id"],
        executor="b",
        lease_seconds=30,
        snapshot_for=snapshot,
        liveness=consumer.owner_gone_asserted,
    )
    assert proven.took_over is True
    assert proven.previous is not None and proven.previous.executor == "a"
    assert proven.claim.revision == 2


def test_u08_local_consumer_switching_the_executor_never_yields_two_claims(
    consumer: ModuleType, task: dict[str, Any], tmp_path: Path
) -> None:
    """The acceptance criterion: one row per task id, whatever the executor name is."""
    clock = _Tick()
    store = consumer.ClaimStore(tmp_path / "claims.sqlite", clock=clock)

    def snapshot_for(executor: str) -> Any:
        def build(revision: int, lease_until: str) -> dict[str, Any]:
            return consumer.build_handoff_snapshot(
                task,
                repository=TARGET,
                issue_number=7,
                executor=executor,
                lease_until=lease_until,
                revision=revision,
            )

        return build

    store.claim(task["task_id"], executor="local-a", lease_seconds=900, snapshot_for=snapshot_for("local-a"))
    with pytest.raises(consumer.ClaimRefused):
        store.claim(
            task["task_id"], executor="local-b", lease_seconds=900, snapshot_for=snapshot_for("local-b")
        )
    assert len(_claims(tmp_path / "claims.sqlite")) == 1

    clock.value += 900
    takeover = store.claim(
        task["task_id"],
        executor="local-b",
        lease_seconds=900,
        snapshot_for=snapshot_for("local-b"),
        liveness=consumer.owner_gone_asserted,
    )
    assert takeover.claim.revision == 2
    rows = _claims(tmp_path / "claims.sqlite")
    assert len(rows) == 1  # still exactly one claim for this task id
    assert rows[0]["executor"] == "local-b"


# --------------------------------------------------------------------------
# refusals
# --------------------------------------------------------------------------
def test_u08_local_consumer_refuses_a_maintainer_payload(
    consumer: ModuleType,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    maintainer = taskgen.build_task(
        source="maintainer",
        target_repo=TARGET,
        type="feature",
        priority_hint="P2",
        title="Hand filed request",
        requirements=["Implement it"],
        acceptance=["Tests pass"],
        maintainer_key="issue:42",
    )
    code = _run(
        consumer,
        config,
        stdin=contracts.dumps_canonical(maintainer) + "\n",
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    captured = capsys.readouterr()
    assert code == 7
    assert "maintainer" in captured.err
    assert not (tmp_path / "claims.sqlite").exists()


def test_u08_local_consumer_refuses_another_repository(
    consumer: ModuleType,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    foreign = taskgen.build_task(
        source="upstream-sync",
        target_repo="Example/OtherTarget",
        type="upstream.port",
        priority_hint="P2",
        title="Port a range",
        requirements=["Port it"],
        acceptance=["Tests pass"],
        upstream=_upstream_event(SHA_B),
    )
    code = _run(
        consumer,
        config,
        stdin=_line(foreign),
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    assert code == 7
    assert "another repository" in capsys.readouterr().err


def test_u08_local_consumer_refuses_an_upstream_that_is_not_allowlisted(
    consumer: ModuleType,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    foreign_upstream = taskgen.build_task(
        source="upstream-sync",
        target_repo=TARGET,
        type="upstream.port",
        priority_hint="P2",
        title="Port a range",
        requirements=["Port it"],
        acceptance=["Tests pass"],
        upstream=_upstream_event(SHA_B, repository="Example/NotAllowlisted"),
    )
    code = _run(
        consumer,
        config,
        stdin=_line(foreign_upstream),
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    assert code == 7
    assert "not allow-listed" in capsys.readouterr().err


def test_u08_local_consumer_refuses_a_task_the_trusted_ledger_does_not_know(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    other = taskgen.build_task(
        source="upstream-sync",
        target_repo=TARGET,
        type="upstream.port",
        priority_hint="P2",
        title="A task that was never recorded",
        requirements=["Port it"],
        acceptance=["Tests pass"],
        upstream=_upstream_event(SHA_C),
    )
    code = _run(
        consumer,
        config,
        stdin=_line(other),
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    assert code == 6
    assert "does not know this task" in capsys.readouterr().err


def test_u08_local_consumer_refuses_a_cloud_owned_queue(
    consumer: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "cloud.toml"
    path.write_text(
        _CONFIG.replace('scan_owner = "local"', 'scan_owner = "cloud"').replace(
            'state_mode = "local"', 'state_mode = "remote"'
        ),
        encoding="utf-8",
    )
    cloud = load_config(path)
    code = _run(
        consumer,
        cloud,
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    assert code == 7
    assert "cloud executor" in capsys.readouterr().err


def test_u08_local_consumer_refuses_a_corrupted_export_line(
    consumer: ModuleType,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _run(
        consumer,
        config,
        stdin="not json at all\n",
        extra=["--store", str(tmp_path / "claims.sqlite")],
        monkeypatch=monkeypatch,
    )
    assert code == 3
    assert "contract" in capsys.readouterr().err


# --------------------------------------------------------------------------
# dry run, release and option bounds
# --------------------------------------------------------------------------
def test_u08_local_consumer_dry_run_writes_nothing(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff = tmp_path / "handoff"
    code = _run(
        consumer,
        config,
        stdin=_line(task),
        extra=["--store", str(store), "--handoff-dir", str(handoff), "--dry-run"],
        monkeypatch=monkeypatch,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "dry-run" in captured.out
    assert "claimable" in captured.out
    assert not store.exists()
    assert not handoff.exists()


def test_u08_local_consumer_release_returns_the_task_to_ready(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    extra = ["--store", str(store), "--handoff-dir", str(tmp_path / "handoff")]
    assert _run(consumer, config, stdin=_line(task), extra=extra, monkeypatch=monkeypatch) == 0
    capsys.readouterr()
    # Only the owner may release.
    assert (
        _run(
            consumer,
            config,
            extra=[*extra, "--executor", "impostor", "--release", task["task_id"]],
            monkeypatch=monkeypatch,
        )
        == 6
    )
    assert "another executor" in capsys.readouterr().err
    assert (
        _run(
            consumer,
            config,
            extra=[*extra, "--release", task["task_id"]],
            monkeypatch=monkeypatch,
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "released" in captured.out
    row = _row(store, task["task_id"])
    assert (row["state"], row["revision"]) == ("RELEASED", 2)
    snapshot = json.loads(row["snapshot"])
    contracts.validate(snapshot, "state")
    assert snapshot["state"] == "READY"
    assert snapshot["revision"] == 2
    # A released claim belongs to nobody: another executor may take it without a liveness proof.
    assert (
        _run(
            consumer,
            config,
            stdin=_line(task),
            extra=[*extra, "--executor", "next"],
            monkeypatch=monkeypatch,
        )
        == 0
    )
    row = _row(store, task["task_id"])
    assert (row["state"], row["revision"], row["executor"]) == ("CLAIMED", 3, "next")


@pytest.mark.parametrize("value", ["0", "-1", "86401", "1e400"])
def test_u08_local_consumer_rejects_an_out_of_range_lease(
    consumer: ModuleType,
    config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    code = _run(
        consumer,
        config,
        extra=["--store", str(tmp_path / "claims.sqlite"), "--lease-seconds", value],
        monkeypatch=monkeypatch,
    )
    assert code == 2
    assert "--lease-seconds" in capsys.readouterr().err


def test_u08_local_consumer_accepts_the_maximum_lease(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    code = _run(
        consumer,
        config,
        stdin=_line(task),
        extra=["--store", str(store), "--lease-seconds", "86400"],
        monkeypatch=monkeypatch,
    )
    assert code == 0
    assert _row(store, task["task_id"])["revision"] == 1


# --------------------------------------------------------------------------
# hand-off snapshot shape
# --------------------------------------------------------------------------
def test_u08_local_consumer_snapshot_matches_the_state_schema(
    consumer: ModuleType, task: dict[str, Any]
) -> None:
    snapshot = consumer.build_handoff_snapshot(
        task,
        repository=TARGET,
        issue_number=12,
        executor="lease-owner-1",
        lease_until="2026-12-08T12:00:00Z",
        revision=4,
    )
    schema = contracts.schema(None, "state")
    required = set(schema["required"])
    assert set(snapshot) == required
    properties = schema["properties"]
    assert properties["state"]["enum"].count(snapshot["state"]) == 1
    assert properties["executor"]["enum"].count(snapshot["executor"]) == 1
    contracts.validate(snapshot, "state")
    assert snapshot["schema_version"] == CONTRACT_VERSION


def test_u08_local_consumer_snapshot_uses_the_point_event_anchor(consumer: ModuleType) -> None:
    release = taskgen.build_task(
        source="upstream-sync",
        target_repo=TARGET,
        type="upstream.port",
        priority_hint="P2",
        title="Port a release",
        requirements=["Port it"],
        acceptance=["Tests pass"],
        upstream=taskgen.UpstreamEvent(repository=UPSTREAM, ref=REF, event_id="release:7"),
    )
    snapshot = consumer.build_handoff_snapshot(
        release,
        repository=TARGET,
        issue_number=3,
        executor="lease-owner",
        lease_until="2026-12-08T12:00:00Z",
        revision=1,
    )
    assert snapshot["base_sha"] == release["upstream"]["to_sha"]
    assert snapshot["base_sha"] == taskgen.point_event_anchor("release", "7")
    contracts.validate(snapshot, "state")


# --------------------------------------------------------------------------
# nothing is executed
# --------------------------------------------------------------------------
def test_u08_local_consumer_imports_only_stdlib_and_upstream_sync() -> None:
    tree = ast.parse(CONSUMER_PATH.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            roots.add(node.module.split(".", 1)[0])
    allowed = {
        "__future__",
        "argparse",
        "collections",
        "contextlib",
        "dataclasses",
        "datetime",
        "json",
        "pathlib",
        "sqlite3",
        "sys",
        "time",
        "typing",
        "upstream_sync",
    }
    assert roots <= allowed, f"unexpected imports: {sorted(roots - allowed)}"
    for forbidden in ("subprocess", "socket", "urllib", "http", "requests", "ssl", "ctypes", "os"):
        assert forbidden not in roots


def test_u08_local_consumer_never_calls_an_execution_primitive() -> None:
    tree = ast.parse(CONSUMER_PATH.read_text(encoding="utf-8"))
    forbidden_names = {"eval", "exec", "compile", "__import__", "system", "popen", "spawn"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_names, f"calls {node.func.id}()"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden_names, f"calls .{node.func.attr}()"


def test_u08_example_configuration_is_valid_and_consumable(
    consumer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The shipped example TOML must load and describe a deployment this consumer accepts."""
    example = REPO_ROOT / "examples" / "local-consumer" / "upstream-sync.toml"
    config = load_config(example)
    assert config.scan_owner == "local"
    assert config.execution_owner == "disabled"
    assert config.state_mode == "local"
    # No tasks on stdin: the deployment gate accepts the example and nothing is claimed.
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    code = consumer.main(["--config", str(example), "--store", str(tmp_path / "claims.sqlite")])
    assert code == 0
    assert "no tasks on stdin" in capsys.readouterr().err
    assert not (tmp_path / "claims.sqlite").exists()


def test_u08_local_consumer_creates_a_missing_store_directory(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A fresh ``--store <dir>/claims.sqlite`` must claim: the store parent is created first."""
    _seed_ledger(state_path, task)
    store = tmp_path / "nested" / "deeper" / "claims.sqlite"
    assert not store.parent.exists()
    code = _run(
        consumer,
        config,
        stdin=_line(task),
        extra=["--store", str(store), "--handoff-dir", str(tmp_path / "handoff")],
        monkeypatch=monkeypatch,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert store.is_file()
    assert _row(store, task["task_id"])["revision"] == 1


def test_u08_local_consumer_default_store_path_works_on_a_fresh_machine(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The documented default store (``<config dir>/.local-consumer``) is absent until claim."""
    _seed_ledger(state_path, task)
    store = tmp_path / ".local-consumer" / "claims.sqlite"
    assert not store.parent.exists()
    code = _run(consumer, config, stdin=_line(task), monkeypatch=monkeypatch)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert _row(store, task["task_id"])["revision"] == 1


# --------------------------------------------------------------------------
# hand-off directory failures (state errors, never tracebacks, never a live claim)
# --------------------------------------------------------------------------
def test_u08_local_consumer_unusable_handoff_directory_claims_nothing(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--handoff-dir` pointing at a regular file: exit 6, no traceback, no claim at all."""
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff_file = tmp_path / "handoff-file"
    handoff_file.write_text("not a directory\n", encoding="utf-8")
    extra = ["--store", str(store), "--handoff-dir", str(handoff_file)]
    assert _run(consumer, config, stdin=_line(task), extra=extra, monkeypatch=monkeypatch) == 6
    captured = capsys.readouterr()
    assert "state: the hand-off directory cannot be created" in captured.err
    assert str(handoff_file) in captured.err
    assert "Traceback" not in captured.err
    assert "task-" not in captured.err.replace(task["task_id"], "")  # no payload echo either
    assert not store.exists(), "a broken hand-off directory must not claim the task"
    # Fixing the directory lets the same task be claimed normally (revision 1, no leftovers).
    handoff_file.unlink()
    assert _run(consumer, config, stdin=_line(task), extra=extra, monkeypatch=monkeypatch) == 0
    assert _row(store, task["task_id"])["revision"] == 1
    assert (tmp_path / "handoff-file" / f"{task['task_id']}.state.json").is_file()


def test_u08_local_consumer_creates_a_nested_handoff_directory(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing nested `--handoff-dir` is created and both artefacts are written."""
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff = tmp_path / "nested" / "deeper" / "handoff"
    assert not handoff.parent.exists()
    code = _run(
        consumer,
        config,
        stdin=_line(task),
        extra=["--store", str(store), "--handoff-dir", str(handoff)],
        monkeypatch=monkeypatch,
    )
    assert code == 0
    assert handoff.is_dir()
    assert sorted(path.name for path in handoff.iterdir()) == sorted(
        [f"{task['task_id']}.task.json", f"{task['task_id']}.state.json"]
    )
    snapshot = contracts.loads_strict(
        (handoff / f"{task['task_id']}.state.json").read_text(encoding="utf-8"), max_bytes=None
    )
    contracts.validate(snapshot, "state")
    assert _row(store, task["task_id"])["revision"] == 1


def test_u08_local_consumer_releases_the_claim_when_the_handoff_write_fails(
    consumer: ModuleType,
    config: Config,
    task: dict[str, Any],
    state_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A write failure after the claim releases it (RELEASED, revision bumped) — no live lease."""
    _seed_ledger(state_path, task)
    store = tmp_path / "claims.sqlite"
    handoff = tmp_path / "handoff"
    extra = ["--store", str(store), "--handoff-dir", str(handoff)]

    class _Boom(consumer.StateError):
        pass

    with monkeypatch.context() as patched:
        patched.setattr(sys, "stdin", io.StringIO(_line(task)))
        patched.setattr(
            consumer,
            "write_handoff",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                _Boom("the hand-off artefacts cannot be written", detail=f"{handoff}: disk full")
            ),
        )
        assert consumer.main(["--config", str(config.config_path), *extra]) == 6
    captured = capsys.readouterr()
    assert "state: the claim was not handed off" in captured.err
    assert "the claim was released" in captured.err
    assert "Traceback" not in captured.err
    row = _row(store, task["task_id"])
    assert (row["state"], row["revision"]) == ("RELEASED", 2)
    released_snapshot = json.loads(row["snapshot"])
    contracts.validate(released_snapshot, "state")
    assert released_snapshot["state"] == "READY"
    assert list(handoff.iterdir()) == [], "a failed hand-off must not leave half a pair behind"

    # The released claim is claimable again without a liveness proof, and the artefacts land.
    assert _run(consumer, config, stdin=_line(task), extra=extra, monkeypatch=monkeypatch) == 0
    row = _row(store, task["task_id"])
    assert (row["state"], row["revision"]) == ("CLAIMED", 3)
    assert (handoff / f"{task['task_id']}.state.json").is_file()

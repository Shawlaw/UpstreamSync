"""CLI surface tests for the scaffold command set and U01 configuration commands."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from support.fake_github import FakeGitHub, FakeTransport
from support.gitgraph import make_client

from upstream_sync import __version__
from upstream_sync.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT = REPO_ROOT / "contracts" / "issue-task" / "v1"


def test_version_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_contract_verify_human_output(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["contract", "verify"]) == 0
    out = capsys.readouterr().out
    assert "contract OK" in out
    assert "task.schema.json" in out


def test_contract_verify_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["contract", "verify", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["contract_version"] == "1.0.0"
    assert len(payload["sha256"]) == 12


def test_contract_show_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["contract", "show"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "task.schema.json" in payload["sha256"]


def test_contract_verify_bad_path_returns_contract_exit_code(
    capsys: pytest.CaptureFixture[str], tmp_path
) -> None:
    code = main(["contract", "verify", "--path", str(tmp_path / "missing")])
    assert code == 3
    captured = capsys.readouterr()
    assert "contract" in captured.err
    assert "not found" in captured.err


def test_unknown_command_returns_usage_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["definitely-not-a-command"])
    assert excinfo.value.code == 2


def test_missing_subcommand_returns_usage_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2


def test_help_lists_contract_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "contract" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Output encoding regressions (found in review of U00)
# --------------------------------------------------------------------------
def _run_cli(args: list[str], *, env_overrides: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, **env_overrides}
    env.setdefault("PYTHONPATH", str(REPO_ROOT / "src"))
    return subprocess.run(
        [sys.executable, "-m", "upstream_sync", *args],
        capture_output=True,
        env=env,
        cwd=str(REPO_ROOT),
        check=False,
    )


@pytest.mark.parametrize("legacy_encoding", ["gbk", "cp1252"])
def test_non_ascii_contract_path_survives_legacy_stdout(tmp_path: Path, legacy_encoding: str) -> None:
    """A non-ASCII path must not turn success into ``UnicodeEncodeError``."""
    target = tmp_path / "Ünïcode-Pfad-测试" / "v1"
    shutil.copytree(CONTRACT, target)

    result = _run_cli(
        ["contract", "verify", "--json", "--path", str(target)],
        env_overrides={"PYTHONIOENCODING": legacy_encoding},
    )

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    payload = json.loads(result.stdout.decode("utf-8"))
    assert payload["ok"] is True
    assert payload["contract_dir"].endswith("v1")


@pytest.mark.parametrize("legacy_encoding", ["gbk", "cp1252"])
def test_error_reporting_keeps_exit_code_with_legacy_stdout(tmp_path: Path, legacy_encoding: str) -> None:
    """The exit-code contract must survive a failing write on the error path."""
    missing = tmp_path / "Ünïcode-测试" / "missing"

    result = _run_cli(
        ["contract", "verify", "--json", "--path", str(missing)],
        env_overrides={"PYTHONIOENCODING": legacy_encoding},
    )

    assert result.returncode == 3, result.stderr.decode("utf-8", "replace")
    payload = json.loads(result.stdout.decode("utf-8"))
    assert payload["ok"] is False
    assert payload["kind"] == "contract"


def test_contract_verify_human_output_pins_the_file_count() -> None:
    """The README quotes this line; keep them in sync or fail loudly."""
    result = _run_cli(["contract", "verify"], env_overrides={"PYTHONIOENCODING": "utf-8"})
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    first_line = result.stdout.decode("utf-8").splitlines()[0]
    assert first_line == "contract OK  version=1.0.0  files=13"
    assert "files=13" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")


# U01: configuration commands, exit codes and side effects
# --------------------------------------------------------------------------
_U01_CONFIG = """\
schema_version = "1.0.0"
repository = "Example/Consumer"
scan_owner = "local"
execution_owner = "disabled"
priority = "P2"
state_mode = "local"

[watch]
interval_hours = 6

[[upstream]]
id = "example"
repository = "Example/Upstream"
ref = "default"
track = ["commits", "releases", "security"]
baseline = "explicit"
"""


def _write_config(tmp_path: Path, text: str = _U01_CONFIG, *, name: str = "upstream-sync.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _fake_client() -> tuple[FakeGitHub, object]:
    """A fake GitHub with both the configured upstream and target repositories."""
    fake = FakeGitHub()
    fake.add_repo("Example/Upstream")
    fake.add_repo("Example/Consumer")
    return fake, make_client(FakeTransport(fake))


def _patch_client(monkeypatch: pytest.MonkeyPatch, client: object) -> None:
    """Make the CLI's scan use the fake client instead of opening a socket."""
    monkeypatch.setattr("upstream_sync.runtime.build_client", lambda *args, **kwargs: client)


def _snapshot(root: Path) -> list[str]:
    """Every path under ``root`` (files and directories), for before/after comparison."""
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))


def test_u01_help_lists_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for command in ("contract", "init", "validate", "scan", "status", "export", "reconcile"):
        assert command in out, f"{command!r} missing from top-level --help"


@pytest.mark.parametrize("command", ["init", "validate", "scan", "status", "export", "reconcile", "contract"])
def test_u01_every_subcommand_has_help(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([command, "--help"])
    assert excinfo.value.code == 0
    assert command in capsys.readouterr().out


@pytest.mark.parametrize("command", ["validate", "status", "export", "reconcile"])
def test_u01_config_commands_require_config_flag(command: str) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([command])
    assert excinfo.value.code == 2


def test_u01_validate_prints_effective_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["validate", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "config OK" in out
    assert "Example/Consumer" in out
    assert "scan_owner" in out
    assert "execution_owner" in out
    assert "upstreams             1" in out
    assert "ref=default (default branch resolved at scan)" in out


def test_u01_validate_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["validate", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "validate"
    assert payload["repository"] == "Example/Consumer"
    assert payload["scan_owner"] == "local"
    assert payload["execution_owner"] == "disabled"
    assert payload["upstream_count"] == 1
    assert payload["upstreams"][0]["id"] == "example"
    assert payload["upstreams"][0]["ref_kind"] == "default"
    assert payload["config_path"] == str(path)


def test_u01_validate_unknown_field_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = _U01_CONFIG.replace('schema_version = "1.0.0"', 'schema_version = "1.0.0"\nunexpected_key = true')
    path = _write_config(tmp_path, text)
    assert main(["validate", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert "unexpected_key: unknown key" in err
    assert str(path) in err


def test_u01_validate_bad_target_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path, _U01_CONFIG.replace("Example/Consumer", "not-a-repository"))
    assert main(["validate", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert "repository: malformed repository" in err
    assert str(path) in err


def test_u01_validate_json_error_emits_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path, 'schema_version = "9.9.9"\n')
    assert main(["validate", "--config", str(path), "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["kind"] == "config"
    assert payload["exit_code"] == "2"


def test_u01_validate_missing_config_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "missing.toml"
    assert main(["validate", "--config", str(missing)]) == 2
    assert "configuration file not found" in capsys.readouterr().err


def test_u01_init_writes_config_that_validates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = tmp_path / "upstream-sync.toml"
    assert main(["init", "--repo", "Example/Consumer", "--path", str(destination)]) == 0
    assert destination.is_file()
    assert "wrote example configuration" in capsys.readouterr().out
    assert main(["validate", "--config", str(destination)]) == 0
    capsys.readouterr()


def test_u01_init_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = tmp_path / "upstream-sync.toml"
    assert main(["init", "--repo", "Example/Consumer", "--path", str(destination), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["path"] == str(destination)
    assert payload["repository"] == "Example/Consumer"


def test_u01_init_refuses_to_overwrite_existing_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = tmp_path / "upstream-sync.toml"
    destination.write_text("sentinel = true\n", encoding="utf-8")
    assert main(["init", "--repo", "Example/Consumer", "--path", str(destination)]) == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert destination.read_text(encoding="utf-8") == "sentinel = true\n"


def test_u01_init_rejects_bad_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    destination = tmp_path / "upstream-sync.toml"
    assert main(["init", "--repo", "not-a-repository", "--path", str(destination)]) == 2
    assert "malformed repository" in capsys.readouterr().err
    assert not destination.exists()


def test_u01_scan_dry_run_creates_no_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dry run performs read-only API calls and writes no issue, cursor or file."""
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    assert main(["scan", "--config", str(path), "--dry-run"]) == 0
    assert _snapshot(tmp_path) == before
    assert fake.repo("Example/Consumer").issues == []
    out = capsys.readouterr().out
    assert "scan dry-run" in out
    assert "first-baseline" in out
    assert "not-opened" in out


def test_u01_scan_dry_run_json_creates_no_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    assert main(["scan", "--config", str(path), "--dry-run", "--json"]) == 0
    assert _snapshot(tmp_path) == before
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "dry-run"
    assert payload["state_source"] == "not-opened"
    assert payload["summary"]["created"] == 0
    assert fake.repo("Example/Consumer").issues == []
    # No hardcoded "no network/no writes" counters: the claims are verified by the
    # request log and the directory snapshots, not asserted by the payload.
    assert "network_calls" not in payload
    assert "files_written" not in payload


def test_u01_scan_apply_is_wired_and_writes_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--apply`` is no longer refused: it pins the baseline and creates the ledger."""
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path, _U01_CONFIG.replace('baseline = "explicit"', 'baseline = "head"'))
    assert main(["scan", "--config", str(path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "scan apply" in out
    assert fake.repo("Example/Consumer").issues == []
    assert (tmp_path / ".upstream-sync" / "ledger.sqlite").is_file()


def test_u01_scan_apply_validates_config_first(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A broken config is exit 2 even with --apply: config errors are not masked."""
    path = _write_config(tmp_path, _U01_CONFIG.replace('priority = "P2"', 'priority = "P9"'))
    assert main(["scan", "--config", str(path), "--apply"]) == 2
    err = capsys.readouterr().err
    assert "config:" in err
    assert "priority" in err
    assert "policy" not in err


def test_u01_scan_apply_json_reports_the_mode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path, _U01_CONFIG.replace('baseline = "explicit"', 'baseline = "head"'))
    assert main(["scan", "--config", str(path), "--apply", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "apply"
    assert payload["exit_code"] == 0
    assert payload["summary"]["created"] == 0


def test_u01_scan_apply_with_explicit_baseline_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path)
    assert main(["scan", "--config", str(path), "--apply"]) == 7
    out = capsys.readouterr().out
    assert "refused" in out
    assert "--baseline" in out
    assert fake.repo("Example/Consumer").issues == []
    assert not (tmp_path / ".upstream-sync" / "ledger.sqlite").exists()


def test_u01_scan_malformed_baseline_exits_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path)
    assert main(["scan", "--config", str(path), "--dry-run", "--baseline", "not-a-pair"]) == 2
    assert "ID=SHA" in capsys.readouterr().err
    assert fake.requests == []


def test_u01_scan_requires_exactly_one_mode(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    for argv in (
        ["scan", "--config", str(path)],
        ["scan", "--config", str(path), "--dry-run", "--apply"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            main(argv)
        assert excinfo.value.code == 2


def test_u01_scan_help_documents_the_modes_and_baseline_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["scan", "--help"])
    assert excinfo.value.code == 0
    # argparse wraps help text, so compare on normalised whitespace.
    help_text = " ".join(capsys.readouterr().out.split())
    for flag in ("--dry-run", "--apply", "--baseline", "--pin-head", "--state", "--json"):
        assert flag in help_text


def test_u01_scan_dry_run_makes_no_write_calls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run now performs real reads, but every request is a GET and nothing is written."""
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    monkeypatch.chdir(tmp_path)
    path = _write_config(tmp_path)
    before = _snapshot(tmp_path)
    assert main(["scan", "--config", str(path), "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert fake.requests, "the dry run must perform the real read-only API calls"
    assert {request.method for request in fake.requests} == {"GET"}
    assert fake.repo("Example/Consumer").issues == []
    assert _snapshot(tmp_path) == before


def test_u01_scan_dry_run_reads_the_existing_local_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCAN-R1-F2: after an --apply the dry run must print the plan --apply would execute."""
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path, _U01_CONFIG.replace('baseline = "explicit"', 'baseline = "head"'))
    assert main(["scan", "--config", str(path), "--apply"]) == 0
    capsys.readouterr()
    pinned = fake.repo("Example/Upstream").head
    fake.repo("Example/Upstream").add_chain(2)
    before = _snapshot(tmp_path)

    assert main(["scan", "--config", str(path), "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state_source"] == "ledger"
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["anomaly"] == "fast-forward"
    assert stream["planned"] == 1
    assert stream["cursor_before"]["sha"] == pinned
    assert fake.repo("Example/Consumer").issues == []
    assert _snapshot(tmp_path) == before, "the read-only open must not create or touch a file"


def test_u01_scan_dry_run_reports_a_blocked_ledger_intent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCAN-R1-F3: a dry run over a wedged stream must not report green."""
    from upstream_sync.ledger import LocalLedger

    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path, _U01_CONFIG.replace('baseline = "explicit"', 'baseline = "head"'))
    assert main(["scan", "--config", str(path), "--apply"]) == 0
    capsys.readouterr()
    state_path = tmp_path / ".upstream-sync" / "ledger.sqlite"
    task_id = "task-" + "5" * 64
    with LocalLedger(state_path) as ledger:
        ledger.begin_intent(
            task_id,
            event_id="commit-range:range",
            repo="Example/Upstream",
            ref="refs/heads/main",
            stream="commits",
            payload={"title": "synthetic blocked event"},
        )
        ledger.abandon_intent(task_id, "verify-failed")

    assert main(["scan", "--config", str(path), "--dry-run", "--json"]) == 6
    payload = json.loads(capsys.readouterr().out)
    stream = payload["upstreams"][0]["streams"][0]
    assert stream["status"] == "blocked"
    assert stream["blocked"][0]["task_id"] == task_id
    assert fake.repo("Example/Consumer").issues == []


def test_u01_scan_rejects_state_with_remote_mode(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ruling (c): --state with state_mode=remote is a usage error, never silently ignored."""
    path = _write_config(tmp_path, _U01_CONFIG.replace('state_mode = "local"', 'state_mode = "remote"'))
    assert main(["scan", "--config", str(path), "--dry-run", "--state", str(tmp_path / "x.sqlite")]) == 2
    assert "--state" in capsys.readouterr().err


def test_u01_scan_invalid_config_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path, _U01_CONFIG.replace('priority = "P2"', 'priority = "P9"'))
    assert main(["scan", "--config", str(path), "--dry-run"]) == 2
    assert "priority" in capsys.readouterr().err


def test_u01_status_reports_empty_ledger_honestly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["status", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "no state yet" in out
    assert "nothing recorded" not in out
    assert "not-observable" in out  # a read-only projection never guesses the live lease


def test_u01_status_json_reports_empty_ledger(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["status", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["ledger"]["available"] is False
    assert payload["ledger"]["state"] == "not-initialised"
    assert payload["ledger"]["revision"] is None
    assert payload["lease"]["observable"] is False
    assert payload["upstreams"][0]["streams"][0]["records"] == 0


def test_u01_status_invalid_config_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path, _U01_CONFIG.replace('state_mode = "local"', 'state_mode = "db"'))
    assert main(["status", "--config", str(path)]) == 2
    assert "state_mode" in capsys.readouterr().err


def test_u01_export_jsonl_emits_no_fabricated_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["export", "--config", str(path), "--format", "jsonl"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""  # an empty ledger is an empty stream, never invented records
    # F03: a ledger that was never created must not look like a complete, empty task stream.
    assert "the ledger is not initialised" in captured.err
    assert "does NOT mean all tasks were processed" in captured.err


def test_u01_export_json_format_reports_empty_task_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["export", "--config", str(path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["task_count"] == 0
    assert payload["tasks"] == []
    assert payload["ledger_state"] == "not-initialised"
    assert payload["ledger_available"] is False


def test_u01_export_json_flag_reports_empty_task_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["export", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tasks"] == []
    assert payload["ledger_state"] == "not-initialised"
    assert payload["ledger_available"] is False


def test_u01_export_rejects_unknown_format(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["export", "--config", str(path), "--format", "csv"])
    assert excinfo.value.code == 2


def test_u01_reconcile_reports_nothing_to_reconcile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["reconcile", "--config", str(path)]) == 0
    assert "nothing to reconcile" in capsys.readouterr().out


def test_u01_reconcile_json_reports_no_changes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["reconcile", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert payload["ledger"]["available"] is False
    assert payload["ledger"]["state"] == "not-initialised"
    assert payload["findings"] == []


# --------------------------------------------------------------------------
# U01 output encoding regressions on legacy-encoded consoles (review U01-F1)
#
# U00 fixed the stream handling in main(); these tests pin the U01 commands,
# whose output always contains the user-supplied (and possibly non-ASCII) config
# path.  They run the real CLI as a subprocess because PYTHONIOENCODING only
# affects a process at startup.
# --------------------------------------------------------------------------
_U01_LEGACY_ENCODINGS = ["gbk", "cp1252"]
_U01_NON_ASCII_DIR = "u01-🚀-测试"


def _u01_unicode_config(tmp_path: Path) -> Path:
    config_path = tmp_path / _U01_NON_ASCII_DIR / "upstream-sync.toml"
    config_path.parent.mkdir()
    config_path.write_text(_U01_CONFIG, encoding="utf-8")
    return config_path


@pytest.mark.parametrize("legacy_encoding", _U01_LEGACY_ENCODINGS)
def test_u01_commands_survive_legacy_stdout_with_non_ascii_path(tmp_path: Path, legacy_encoding: str) -> None:
    config_path = _u01_unicode_config(tmp_path)
    env = {"PYTHONIOENCODING": legacy_encoding}
    commands = [
        ["validate", "--config", str(config_path)],
        ["validate", "--config", str(config_path), "--json"],
        ["status", "--config", str(config_path), "--json"],
        ["export", "--config", str(config_path), "--json"],
        ["reconcile", "--config", str(config_path), "--json"],
    ]
    for argv in commands:
        result = _run_cli(argv, env_overrides=env)
        assert result.returncode == 0, (argv, result.stderr.decode("utf-8", "replace"))
        out = result.stdout.decode("utf-8")
        if "--json" in argv:
            payload = json.loads(out)
            assert payload["ok"] is True
        else:
            assert "config OK" in out
            assert _U01_NON_ASCII_DIR in out


@pytest.mark.parametrize("legacy_encoding", _U01_LEGACY_ENCODINGS)
def test_u01_validate_error_keeps_exit_code_with_legacy_stdout(tmp_path: Path, legacy_encoding: str) -> None:
    missing = tmp_path / _U01_NON_ASCII_DIR / "missing.toml"
    env = {"PYTHONIOENCODING": legacy_encoding}
    for extra in ((), ("--json",)):
        result = _run_cli(["validate", "--config", str(missing), *extra], env_overrides=env)
        assert result.returncode == 2, result.stderr.decode("utf-8", "replace")
        assert b"Traceback" not in result.stderr
        if extra:
            payload = json.loads(result.stdout.decode("utf-8"))
            assert payload["ok"] is False
            assert payload["kind"] == "config"
            assert payload["exit_code"] == "2"
        else:
            assert str(missing) in result.stderr.decode("utf-8")


@pytest.mark.parametrize("legacy_encoding", _U01_LEGACY_ENCODINGS)
def test_u01_init_non_ascii_path_survives_legacy_stdout(tmp_path: Path, legacy_encoding: str) -> None:
    destination = tmp_path / _U01_NON_ASCII_DIR / "generated.toml"
    env = {"PYTHONIOENCODING": legacy_encoding}
    result = _run_cli(["init", "--repo", "Owner/Name", "--path", str(destination)], env_overrides=env)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert destination.is_file()
    assert "wrote example configuration" in result.stdout.decode("utf-8")
    validate = _run_cli(["validate", "--config", str(destination), "--json"], env_overrides=env)
    assert validate.returncode == 0, validate.stderr.decode("utf-8", "replace")
    assert json.loads(validate.stdout.decode("utf-8"))["repository"] == "Owner/Name"


# --------------------------------------------------------------------------
# U08: status / export / reconcile are read-only projections of real state
# --------------------------------------------------------------------------
_U08_CONFIG = """\
schema_version = "1.0.0"
repository = "Example/Consumer"
scan_owner = "local"
execution_owner = "disabled"
priority = "P2"
state_mode = "local"

[watch]
interval_hours = 6

[[upstream]]
id = "example"
repository = "Example/Upstream"
ref = "refs/heads/main"
track = ["commits", "releases", "security"]
baseline = "explicit"
"""


def _u08_config(tmp_path: Path) -> Path:
    path = tmp_path / "u08.toml"
    path.write_text(_U08_CONFIG, encoding="utf-8")
    return path


def _u08_task(*, to_sha: str = "b" * 40, from_sha: str | None = "a" * 40, title: str = "U08 range"):
    from upstream_sync import taskgen

    return taskgen.build_task(
        source="upstream-sync",
        target_repo="Example/Consumer",
        type="upstream.port",
        priority_hint="P2",
        title=title,
        requirements=["Port the applicable behaviour"],
        acceptance=["Record the disposition and the tests"],
        upstream=taskgen.UpstreamEvent(
            repository="Example/Upstream",
            ref="refs/heads/main",
            event_id="commit-range:range",
            to_sha=to_sha,
            from_sha=from_sha,
            commits=(to_sha,),
        ),
    )


def _u08_seed(state_path: Path, payload, *, issue_number: int = 11) -> None:
    from upstream_sync.ledger import LocalLedger

    state_path.parent.mkdir(parents=True, exist_ok=True)
    task_id = payload["task_id"]
    with LocalLedger(state_path) as ledger:
        ledger.begin_intent(
            task_id,
            event_id=payload["upstream"]["event_id"],
            repo=payload["upstream"]["repository"],
            ref=payload["upstream"]["ref"],
            stream="commits",
            payload=payload,
        )
        ledger.mark_intent_creating(task_id)
        ledger.mark_intent_created(
            task_id, issue_number, f"https://github.com/Example/Consumer/issues/{issue_number}"
        )
        ledger.mark_intent_verified(task_id, "2024-01-01T00:00:00Z", "c" * 64)
        ledger.record_disposition(
            task_id,
            "deferred",
            evidence={
                "event_id": payload["upstream"]["event_id"],
                "issue_number": issue_number,
                "issue_url": f"https://github.com/Example/Consumer/issues/{issue_number}",
            },
        )


def test_u08_status_reports_real_state_from_the_local_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _u08_config(tmp_path)
    task = _u08_task()
    _u08_seed(tmp_path / ".upstream-sync" / "ledger.sqlite", task)
    assert main(["status", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ledger"]["available"] is True
    assert payload["ledger"]["backend"] == "local-sqlite"
    assert isinstance(payload["ledger"]["revision"], int)
    commits = payload["upstreams"][0]["streams"][0]
    assert commits["stream"] == "commits"
    assert commits["intents"]["verified"] == 1
    assert commits["records"] == 1
    assert main(["status", "--config", str(path)]) == 0
    out = capsys.readouterr().out
    assert "revision=" in out
    assert "verified 1" in out


def test_u08_status_state_option_reads_another_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _u08_config(tmp_path)
    other = tmp_path / "elsewhere" / "ledger.sqlite"
    _u08_seed(other, _u08_task())
    assert main(["status", "--config", str(path), "--state", str(other), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ledger"]["available"] is True
    assert not (tmp_path / ".upstream-sync").exists()


def test_u08_export_cli_emits_the_recorded_task(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from upstream_sync import taskgen

    path = _u08_config(tmp_path)
    task = _u08_task()
    _u08_seed(tmp_path / ".upstream-sync" / "ledger.sqlite", task)
    assert main(["export", "--config", str(path), "--format", "jsonl"]) == 0
    out = capsys.readouterr().out
    assert taskgen.parse_jsonl(out) == [task]
    assert main(["export", "--config", str(path), "--format", "json"]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert (envelope["task_count"], envelope["tasks"][0]["task_id"]) == (1, task["task_id"])
    assert main(["export", "--config", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["task_count"] == 1


def test_u08_projections_create_no_file_and_make_no_request(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no ledger the three commands are silent, exit 0 and touch nothing."""
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _u08_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(tmp_path)
    assert main(["status", "--config", str(path), "--json"]) == 0
    assert main(["export", "--config", str(path), "--format", "jsonl"]) == 0
    assert main(["reconcile", "--config", str(path), "--json"]) == 0
    capsys.readouterr()
    assert _snapshot(tmp_path) == before
    assert fake.requests == []


def test_u08_reconcile_exits_6_on_drift_and_repairs_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from upstream_sync import taskgen

    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    from support.fake_github import FakeGitHub

    fake = FakeGitHub()
    fake.add_repo("Example/Upstream")
    fake.add_repo("Example/Consumer")
    _patch_client(monkeypatch, make_client(FakeTransport(fake)))
    path = _u08_config(tmp_path)
    recorded = _u08_task()
    orphan = _u08_task(to_sha="d" * 40, from_sha="c" * 40, title="Unrecorded range")
    state_path = tmp_path / ".upstream-sync" / "ledger.sqlite"
    _u08_seed(state_path, recorded)
    fake.repo("Example/Consumer").add_issue(number=11, body=taskgen.render_issue_body(recorded))
    fake.repo("Example/Consumer").add_issue(number=12, body=taskgen.render_issue_body(orphan))
    before = _snapshot(tmp_path)
    assert main(["reconcile", "--config", str(path), "--json"]) == 6
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert [item["kind"] for item in payload["findings"]] == ["issue-without-record"]
    assert [request.method for request in fake.requests] and {
        request.method for request in fake.requests
    } == {"GET"}
    assert [issue["number"] for issue in fake.repo("Example/Consumer").issues] == [11, 12]
    assert _snapshot(tmp_path) == before
    # The human rendering names the finding and the suggested action.
    assert main(["reconcile", "--config", str(path)]) == 6
    out = capsys.readouterr().out
    assert "issue-without-record" in out
    assert "fix:" in out


@pytest.mark.parametrize("command", ["status", "export", "reconcile"])
def test_u08_projections_reject_state_with_remote_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    text = _U08_CONFIG.replace('scan_owner = "local"', 'scan_owner = "cloud"').replace(
        'state_mode = "local"', 'state_mode = "remote"'
    )
    path = tmp_path / "remote.toml"
    path.write_text(text, encoding="utf-8")
    assert main([command, "--config", str(path), "--state", str(tmp_path / "x.sqlite")]) == 2
    assert "--state" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["status", "export", "reconcile"])
def test_u08_read_only_commands_document_the_state_option(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([command, "--help"])
    assert excinfo.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--state" in help_text
    assert "read-only" in help_text.lower()


def test_u08_export_jsonl_writes_one_task_per_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Regression (U08-R1-F1): two recorded tasks must produce two parseable JSONL lines."""
    from upstream_sync import taskgen

    path = _u08_config(tmp_path)
    first = _u08_task()
    second = _u08_task(to_sha="d" * 40, from_sha="c" * 40, title="Second U08 range")
    state_path = tmp_path / ".upstream-sync" / "ledger.sqlite"
    _u08_seed(state_path, first, issue_number=11)
    _u08_seed(state_path, second, issue_number=12)
    assert main(["export", "--config", str(path), "--format", "jsonl"]) == 0
    out = capsys.readouterr().out
    assert out.endswith("\n")
    assert len(out.splitlines()) == 2
    parsed = taskgen.parse_jsonl(out)  # the strict parser is what the consumer runs
    assert [task["task_id"] for task in parsed] == [first["task_id"], second["task_id"]]


# --------------------------------------------------------------------------
# U09: contract verify --against proves consumer compatibility (or names every difference)
# --------------------------------------------------------------------------
def _vendored_copy(tmp_path: Path) -> Path:
    destination = tmp_path / "vendored" / "issue-task" / "v1"
    shutil.copytree(CONTRACT, destination)
    return destination


def _rewrite_sums_for(copy: Path, name: str) -> None:
    """Make the copy internally consistent after changing ``name`` (updated SHA256SUMS)."""
    sums_path = copy / "SHA256SUMS"
    digest = hashlib.sha256((copy / name).read_bytes()).hexdigest()
    lines = sums_path.read_bytes().split(b"\n")
    for index, line in enumerate(lines):
        if line.endswith(b"  " + name.encode()):
            lines[index] = digest.encode() + b"  " + name.encode()
    sums_path.write_bytes(b"\n".join(lines))


def test_u09_contract_verify_against_identical_copy_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    assert main(["contract", "verify", "--against", str(copy)]) == 0
    out = capsys.readouterr().out
    assert "contract OK" in out
    assert "against OK" in out


def test_u09_contract_verify_against_identical_copy_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    assert main(["contract", "verify", "--against", str(copy), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["against"]["identical"] is True
    assert payload["against"]["file_count"] == payload["file_count"]
    assert payload["against"]["contract_dir"] == str(copy)


def test_u09_contract_verify_against_changed_byte_exits_three_and_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A changed byte with a stale SHA256SUMS must name the tampered file."""
    copy = _vendored_copy(tmp_path)
    protocol = copy / "PROTOCOL.md"
    protocol.write_bytes(protocol.read_bytes() + b"\n")
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    err = capsys.readouterr().err
    assert "PROTOCOL.md" in err
    assert "mismatch" in err


def test_u09_contract_verify_against_consistent_but_different_copy_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A copy that verifies internally but differs from the authority must still be exit 3."""
    copy = _vendored_copy(tmp_path)
    protocol = copy / "PROTOCOL.md"
    protocol.write_bytes(protocol.read_bytes() + b"\n")
    _rewrite_sums_for(copy, "PROTOCOL.md")
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    err = capsys.readouterr().err
    assert "different content: PROTOCOL.md" in err


def test_u09_contract_verify_against_missing_file_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    (copy / "PROTOCOL.md").unlink()
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    assert "PROTOCOL.md" in capsys.readouterr().err


def test_u09_contract_verify_against_extra_file_names_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    (copy / "UNEXPECTED.txt").write_text("planted\n", encoding="utf-8")
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    assert "UNEXPECTED.txt" in capsys.readouterr().err


def test_u09_contract_verify_against_without_the_flag_still_works(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The compatibility flag is optional: the original command surface is unchanged."""
    assert main(["contract", "verify"]) == 0
    out = capsys.readouterr().out
    assert "against OK" not in out


def test_u09_contract_verify_help_documents_against(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["contract", "verify", "--help"])
    assert excinfo.value.code == 0
    assert "--against" in " ".join(capsys.readouterr().out.split())


# --------------------------------------------------------------------------
# U09 review round 2: SHA256SUMS is compared byte-for-byte by --against
# --------------------------------------------------------------------------
def test_u09_contract_verify_against_reordered_manifest_exits_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    manifest = copy / "SHA256SUMS"
    lines = manifest.read_bytes().splitlines()
    manifest.write_bytes(b"\n".join(reversed(lines)) + b"\n")
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    assert "different content: SHA256SUMS" in capsys.readouterr().err


def test_u09_contract_verify_against_crlf_manifest_exits_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_copy(tmp_path)
    manifest = copy / "SHA256SUMS"
    manifest.write_bytes(manifest.read_bytes().replace(b"\n", b"\r\n"))
    assert main(["contract", "verify", "--against", str(copy)]) == 3
    assert "different content: SHA256SUMS" in capsys.readouterr().err


# --------------------------------------------------------------------------
# U09 review round 2: documented exit codes are pinned to the code
# --------------------------------------------------------------------------
def test_u09_documented_exit_codes_match_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every concrete example in docs/error-handling.md is executed here."""
    from upstream_sync import cli as cli_module

    # exit 7: an explicit first baseline without --baseline is a refused upstream (policy).
    fake, client = _fake_client()
    _patch_client(monkeypatch, client)
    path = _write_config(tmp_path)
    assert main(["scan", "--config", str(path), "--apply"]) == 7
    capsys.readouterr()

    # exit 2 inside Actions: a cloud scanner configured with local state (no shared ledger).
    cloud = _write_config(
        tmp_path,
        _U01_CONFIG.replace('scan_owner = "local"', 'scan_owner = "cloud"'),
        name="cloud.toml",
    )
    monkeypatch.setattr("upstream_sync.runtime.in_github_actions", lambda: True)
    assert main(["scan", "--config", str(cloud), "--apply"]) == 2
    capsys.readouterr()

    # exit 7 outside Actions: the same cloud scan must run through the reusable workflow.
    monkeypatch.setattr("upstream_sync.runtime.in_github_actions", lambda: False)
    assert main(["scan", "--config", str(cloud), "--apply"]) == 7
    assert "must run through the reusable workflow" in capsys.readouterr().err

    # exit 6: a missing upstream ref is caught inside scan and reported as ref-missing.
    missing_ref = _write_config(
        tmp_path,
        _U01_CONFIG.replace('ref = "default"', 'ref = "refs/heads/does-not-exist"'),
        name="missing-ref.toml",
    )
    assert main(["scan", "--config", str(missing_ref), "--dry-run", "--json"]) == 6
    payload = json.loads(capsys.readouterr().out)
    assert payload["upstreams"][0]["streams"][0]["blocked"][0]["reason"] == "ref-missing"

    # exit 3: a contract violation keeps its code.
    assert main(["contract", "verify", "--path", str(tmp_path / "missing")]) == 3
    capsys.readouterr()

    # exit 130: an interrupted command is reported as interrupted, never as success.
    monkeypatch.setattr(cli_module, "cmd_validate", lambda args: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert main(["validate", "--config", str(path)]) == 130
    capsys.readouterr()


def test_u09_workflow_state_token_preflight_exits_one() -> None:
    """docs/error-handling.md says the preflight is a shell step exit 1, not CLI exit 5."""
    text = (REPO_ROOT / ".github" / "workflows" / "watch.yml").read_text(encoding="utf-8")
    marker = "State token preflight (fail closed)"
    assert text.count(marker) == 2
    for block in text.split(marker)[1:]:
        assert "exit 1" in block[:2500], "the state-token preflight must fail closed with exit 1"

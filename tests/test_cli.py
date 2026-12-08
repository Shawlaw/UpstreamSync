"""CLI surface tests for the scaffold command set and U01 configuration commands."""

from __future__ import annotations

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


def _write_config(tmp_path: Path, text: str = _U01_CONFIG) -> Path:
    path = tmp_path / "upstream-sync.toml"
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
    assert "nothing recorded" in out
    assert "not implemented in this milestone" in out


def test_u01_status_json_reports_empty_ledger(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write_config(tmp_path)
    assert main(["status", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["task_count"] == 0
    assert payload["tasks"] == []
    assert payload["ledger"]["available"] is False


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
    assert "nothing recorded" in captured.err


def test_u01_export_json_format_reports_empty_task_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["export", "--config", str(path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["task_count"] == 0
    assert payload["tasks"] == []


def test_u01_export_json_flag_reports_empty_task_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path)
    assert main(["export", "--config", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tasks"] == []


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
    assert payload["ledger_available"] is False
    assert payload["changes"] == []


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

"""CLI surface tests for the scaffold command set."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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

"""CLI surface tests for the scaffold command set."""

from __future__ import annotations

import json

import pytest

from upstream_sync import __version__
from upstream_sync.cli import main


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

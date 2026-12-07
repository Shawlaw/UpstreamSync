"""Repository hygiene guarantees that must hold in every checkout.

These are not style checks: each one protects a property that a later mistake
would silently break (byte-pinned contract, private material staying private).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_FILES = [
    "contracts/issue-task/v1/PROTOCOL.md",
    "contracts/issue-task/v1/INTEGRATION.md",
    "contracts/issue-task/v1/SHA256SUMS",
    "contracts/issue-task/v1/task.schema.json",
    "contracts/issue-task/v1/fixtures/task.valid.json",
    "contracts/issue-task/v1/verify_contract.py",
]


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


def _attr(path: str, attribute: str) -> str:
    output = subprocess.run(
        ["git", "check-attr", "-z", attribute, "--", path],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    fields = output.split("\0")
    # format: path\0attribute\0value\0
    return fields[2] if len(fields) >= 3 else ""


@pytest.mark.parametrize("path", CONTRACT_FILES)
def test_contract_files_are_excluded_from_eol_conversion(path: str) -> None:
    """``SHA256SUMS`` pins bytes; a CRLF rewrite would break every consumer."""
    assert _attr(path, "text") == "unset", f"{path} is subject to text conversion"


def test_no_private_agent_material_is_tracked() -> None:
    tracked = _git("ls-files").splitlines()
    forbidden = (".agent-local/", "_scratch/", ".dsh/", "taskpack/")
    offenders = [name for name in tracked if name.startswith(forbidden)]
    assert not offenders, f"private material tracked: {offenders}"


def test_local_scratch_directory_is_ignored() -> None:
    """Other clones do not have ``.git/info/exclude``; ``.gitignore`` must cover it."""
    (REPO_ROOT / ".agent-local").mkdir(exist_ok=True)
    probe = REPO_ROOT / ".agent-local" / "probe.txt"
    probe.write_text("x", encoding="utf-8")
    try:
        ignored = subprocess.run(
            ["git", "check-ignore", "-v", str(probe)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert ignored.returncode == 0, ".agent-local/probe.txt is not ignored"
    finally:
        probe.unlink(missing_ok=True)


def test_license_and_readme_exist() -> None:
    assert (REPO_ROOT / "LICENSE").is_file()
    assert "MIT License" in (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert (REPO_ROOT / "README.md").is_file()
    assert (REPO_ROOT / "AGENTS.md").is_file()

"""Every ``upstream-sync`` command line shown in public documentation must be a real invocation.

A documented flag combination that argparse rejects (for example ``--dry-run`` together with
``--apply``) is a documentation bug a reader only discovers by trying it. This test extracts the
concrete command lines from the public docs and README, parses each one with the shipped parser
(offline: parsing needs no network and no token), and runs the core offline subset end to end in
a scratch directory. Syntax notation (``[--json]``, ``<path>``, ``…``) and shell pipelines are
skipped deliberately: they are not invocations.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Public files whose backtick/console snippets are documentation a reader may copy.
DOCUMENTED_FILES = (
    "README.md",
    "CHANGELOG.md",
    *sorted(path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "docs").glob("*.md")),
    *sorted(path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "examples").rglob("*.toml")),
    *sorted(path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / "examples").rglob("*.md")),
)

_CONSOLE_LINE = re.compile(r"^\s*(?:\$|#)?\s*(?:\./)?(?:bin/)?upstream-sync(?:\.exe)?\s+(.+)$")
_SYNTAX = ("…", "...", "<", ">", "[", "]", "|", "TASK_ID", "PATH", "DIR", "OWNER")
_SUBCOMMANDS = frozenset({"contract", "init", "validate", "scan", "status", "export", "reconcile"})


def _strip_inline_comment(line: str) -> str:
    return re.split(r"\s+#", line, maxsplit=1)[0].strip()


def documented_commands() -> list[tuple[str, int, list[str]]]:
    """``(file, line_number, argv)`` for every concrete documented invocation."""
    commands: list[tuple[str, int, list[str]]] = []
    for name in DOCUMENTED_FILES:
        path = REPO_ROOT / name
        if not path.is_file():
            continue
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            match = _CONSOLE_LINE.match(line)
            if match is None:
                continue
            command = _strip_inline_comment(match.group(1))
            if not command or any(token in command for token in _SYNTAX):
                continue
            if ">>" in command or "&&" in command or ";" in command or "$(" in command:
                continue
            argv = command.split()
            # Console output that happens to start with the program name is not an invocation.
            if not argv[0].startswith("--") and argv[0] not in _SUBCOMMANDS:
                continue
            commands.append((name, line_number, argv))
    return commands


def test_documented_commands_were_found() -> None:
    commands = documented_commands()
    assert len(commands) >= 15, f"expected the docs' concrete command lines, found {len(commands)}"


def test_every_documented_command_parses_offline() -> None:
    from upstream_sync.cli import build_parser

    parser = build_parser()
    failures: list[str] = []
    for name, line_number, argv in documented_commands():
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(argv)
        except SystemExit as exc:
            if exc.code != 0:
                failures.append(f"{name}:{line_number}: upstream-sync {' '.join(argv)}")
    assert not failures, "documented command lines are not valid invocations:\n" + "\n".join(failures)


def test_no_documented_command_combines_dry_run_and_apply() -> None:
    """The impossible combination found in review must never be documented again."""
    for name, line_number, argv in documented_commands():
        assert not ("--dry-run" in argv and "--apply" in argv), f"{name}:{line_number}"


def _cli(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GITHUB_TOKEN", "GH_TOKEN", "UPSTREAM_SYNC_STATE_TOKEN", "UPSTREAM_SYNC_CONTRACT_DIR"}
    }
    return subprocess.run(
        [sys.executable, "-m", "upstream_sync", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
    )


def test_core_documented_commands_run_offline(tmp_path: Path) -> None:
    """The offline subset of the documented flow really executes: no network, no token."""
    from upstream_sync import __version__

    version = _cli(["--version"], cwd=REPO_ROOT)
    assert version.returncode == 0, version.stderr
    # The reported version is the one the metadata fixes; a second hard-coded copy would
    # have to be bumped by hand at every release and could drift silently.
    assert __version__ in version.stdout

    config = tmp_path / "upstream-sync.toml"
    init = _cli(["init", "--repo", "Owner/Target", "--path", str(config)], cwd=REPO_ROOT)
    assert init.returncode == 0, init.stderr
    assert config.is_file()

    for argv in (
        ["validate", "--config", str(config)],
        ["status", "--config", str(config), "--json"],
        ["export", "--config", str(config), "--format", "jsonl"],
        ["reconcile", "--config", str(config), "--json"],
        ["contract", "verify"],
        ["contract", "verify", "--against", "contracts/issue-task/v1"],
    ):
        result = _cli(argv, cwd=REPO_ROOT)
        assert result.returncode == 0, (argv, result.stderr)

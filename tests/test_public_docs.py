"""Executable check: public files must never contain internal project material.

The repository is published, so a private task brief, an agent name, a model route or a host
path leaking into ``README.md``/``docs/``/``src/`` is a disclosure, not a style problem.  This
test turns that rule into something CI can fail on: it scans every public file (tracked or about
to be committed) for the markers that only internal material contains, and it also proves that
the scanner itself can fail by planting each marker in synthetic text.

The allow-list is deliberate: ``CamDeck``, ``AgentLoop`` and ``go2rtc`` are named in the already
public contract (``contracts/issue-task/v1/INTEGRATION.md`` and ``REFERENCES.md``), so they are
not forbidden here.  If a marker moves into that category, remove it from :data:`FORBIDDEN`
*and* say why in the commit message.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
#: Directories whose full contents are public.
PUBLIC_DIRECTORIES = ("docs", "examples", "src")
#: Single public files at the repository root.
PUBLIC_FILES = ("README.md", "CHANGELOG.md", "AGENTS.md")

#: Strings that must never appear in a public file.  Matching is case-insensitive unless the
#: marker is listed in :data:`CASE_SENSITIVE` (``handoff`` is legitimate public terminology; the
#: internal ``HANDOFF`` document name is not).
FORBIDDEN: tuple[str, ...] = (
    # private agent workspace / task material
    ".agent-local",
    "taskpack",
    "PROGRESS.json",
    "HANDOFF",
    "HIGH_GATE",
    "blocking_high_gate",
    "worker_tier",
    "review_tier",
    "max_repair_rounds",
    "WAIT_DEPENDENCY",
    "START_PROMPT",
    "START_HERE",
    "REVIEW_PROMPT",
    "BOOTSTRAP.md",
    "AGENT_RULES",
    "RESUME.md",
    # names used only by the internal multi-agent process
    "impl-u09",
    "review-u09",
    "agent-1",
    "agent-2",
    "subagent",
    # model / route names that must not appear in public documentation
    "glm-",
    "freefirstly",
    "gpt-6",
    "zhipu",
    "magpie",
    "codex",
    # host paths and worktree names
    "UpstreamSync-wt",
    "LocalAgentWorkspace",
    # operator instruction text
    "operator instruction",
    "binding brief",
    "this brief",
    "Do not push, merge or open PRs",
)

#: Markers that are matched case-sensitively.  ``HANDOFF`` (an internal document) is distinct
#: from ``handoff``/``HANDOFF_DIRECTORY`` (public terminology in the consumer example).
CASE_SENSITIVE = frozenset({"HANDOFF", "HIGH_GATE"})

#: Structural agent names (``impl-u09``, ``review-u07``, ...), not just the literal examples.
AGENT_NAME_PATTERN = re.compile(r"\b(?:impl|review|rev|fix|test)-u[0-9]{2}\b", re.IGNORECASE)


def _contains(text: str, marker: str) -> bool:
    if marker in CASE_SENSITIVE:
        if marker.isidentifier():
            # Whole identifier only: HANDOFF must not fire on HANDOFF_DIRECTORY.
            return re.search(rf"(?<![A-Za-z0-9_]){re.escape(marker)}(?![A-Za-z0-9_])", text) is not None
        return marker in text
    return marker.lower() in text.lower()


def scan_text(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, marker)`` for every forbidden marker in ``text``."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for marker in FORBIDDEN:
            if _contains(line, marker):
                findings.append((line_number, marker))
        for match in AGENT_NAME_PATTERN.finditer(line):
            findings.append((line_number, match.group(0)))
    return findings


def public_files() -> list[Path]:
    """Every public file on disk (tracked, plus new files not committed yet)."""
    files: set[Path] = set()
    for directory_name in PUBLIC_DIRECTORIES:
        directory = REPO_ROOT / directory_name
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            files.add(path)
    for name in PUBLIC_FILES:
        path = REPO_ROOT / name
        if path.is_file():
            files.add(path)
    return sorted(files)


def scan_files(files: Iterable[Path]) -> list[str]:
    """Human-readable violations for a set of files."""
    violations: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:  # pragma: no cover - only an unreadable tree hits this
            violations.append(f"{path}: unreadable ({exc})")
            continue
        try:
            label = path.relative_to(REPO_ROOT).as_posix()
        except ValueError:  # pragma: no cover - tmp_path in a test
            label = str(path)
        for line_number, marker in scan_text(text):
            violations.append(f"{label}:{line_number}: forbidden marker {marker!r}")
    return violations


# --------------------------------------------------------------------------
# the repository as it is committed
# --------------------------------------------------------------------------
def test_public_tree_contains_no_internal_material() -> None:
    violations = scan_files(public_files())
    assert not violations, "internal material found in public files:\n" + "\n".join(violations)


def test_every_tracked_public_file_is_scanned() -> None:
    """The scanner's file set must cover everything git tracks in the public paths.

    Without this, a new public directory could be added and silently never scanned.
    """
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--",
            *PUBLIC_DIRECTORIES,
            *PUBLIC_FILES,
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    tracked = {name for name in result.stdout.split("\0") if name}
    scanned = {
        path.relative_to(REPO_ROOT).as_posix() for path in public_files() if path.is_relative_to(REPO_ROOT)
    }
    missing = sorted(tracked - scanned)
    assert not missing, f"tracked public files are not scanned: {missing}"


def test_required_public_documents_exist() -> None:
    expected = {
        "README.md",
        "CHANGELOG.md",
        "AGENTS.md",
        "docs/architecture.md",
        "docs/workflow.md",
        "docs/local-consumer.md",
        "docs/runbook.md",
        "docs/upgrading.md",
        "docs/error-handling.md",
        "docs/PINS.md",
        "examples/tools.lock.toml",
    }
    existing = {
        path.relative_to(REPO_ROOT).as_posix() for path in public_files() if path.is_relative_to(REPO_ROOT)
    }
    missing = sorted(expected - existing)
    assert not missing, f"required public documents are missing: {missing}"


# --------------------------------------------------------------------------
# the scanner itself must be able to fail
# --------------------------------------------------------------------------
@pytest.mark.parametrize("marker", FORBIDDEN)
def test_scanner_detects_every_forbidden_marker(marker: str) -> None:
    findings = scan_text(f"first line\nplanted {marker} marker\nlast line")
    assert (2, marker) in findings, f"the scanner does not detect {marker!r}"


@pytest.mark.parametrize("agent_name", ["impl-u09", "review-u07", "impl-u01"])
def test_scanner_detects_agent_names(agent_name: str) -> None:
    findings = scan_text(f"{agent_name} handled this")
    assert findings and findings[0][0] == 1


def test_planted_marker_in_a_scanned_file_is_reported(tmp_path: Path) -> None:
    planted = tmp_path / "planted.md"
    planted.write_text("harmless\nthis mentions taskpack and codex\n", encoding="utf-8")
    violations = scan_files([planted])
    assert len(violations) >= 2
    assert "taskpack" in "\n".join(violations)
    assert "codex" in "\n".join(violations)


def test_scanner_does_not_flag_public_contract_names() -> None:
    """CamDeck, AgentLoop and go2rtc are named in the public contract, so they are allowed."""
    assert scan_text("CamDeck consumes AgentLoop tasks for go2rtc footage") == []


def test_handoff_is_only_forbidden_in_the_internal_spelling() -> None:
    """``hand-off`` is public terminology; the internal ``HANDOFF`` document name is not."""
    assert scan_text("the hand-off directory holds the task files") == []
    assert scan_text("HANDOFF notes for the next session") != []

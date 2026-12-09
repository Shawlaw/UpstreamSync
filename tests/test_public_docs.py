"""Executable check: public files must never contain internal project material.

The repository is published, so a private task brief, an agent name, a model route, a host
path, an internal task id or a review label leaking into a public file is a disclosure, not a
style problem.  The rule has two scopes:

* **hard markers** (``.agent-local``, ``taskpack``, ``TASKS.json``, agent names, model/route
  names, host paths, operator instruction text) apply to *every scanned file* — ``docs/``,
  ``examples/``, ``src/``, ``tests/``, the workflow files and the root documents;
* **internal task ids and review labels** (``U05``, ``U07-F2``, ``review round 3``, ``review F1``)
  apply only to the **public-facing** set — ``README.md``, ``CHANGELOG.md``, ``AGENTS.md``,
  ``docs/**``, ``examples/**`` and ``.github/workflows/**``.  Source and test modules keep their
  ``(task U05)``-style history; those are not public-facing prose.

The test also proves both rules can fail by planting each marker and each label in synthetic text,
and by planting a file on disk.  A few guard files are exempt from the *hard* markers because
their whole job is to name the forbidden material (the marker list itself, the repository-hygiene
guard, the secret-hygiene guard and the CI audit step); every other file — including every other
test — is scanned.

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
#: Directories whose full contents are scanned for hard markers.
SCANNED_DIRECTORIES = ("docs", "examples", "src", "tests", ".github/workflows")
#: Single scanned files at the repository root.
SCANNED_FILES = ("README.md", "CHANGELOG.md", "AGENTS.md")
#: Prefixes of the public-facing set, where internal task ids and review labels are also forbidden.
PUBLIC_FACING_PREFIXES = ("docs/", "examples/", ".github/workflows/")
#: Files that must contain the hard markers to do their job, so the hard-marker rule exempts them:
#: the marker list itself, the repository-hygiene guard, the secret-hygiene guard and the CI audit
#: step that greps for private directories.  They are still subject to the public-facing label rule.
SELF_REFERENTIAL_FILES = frozenset(
    {
        "tests/test_public_docs.py",
        "tests/test_repo_hygiene.py",
        "tests/test_secrets_hygiene.py",
        ".github/workflows/ci.yml",
    }
)

#: Strings that must never appear in a scanned file.  Matching is case-insensitive unless the
#: marker is listed in :data:`CASE_SENSITIVE` (``handoff`` is legitimate public terminology; the
#: internal ``HANDOFF`` document name is not, and ``TASKS.json`` (the internal task file) is
#: distinct from the lower-case ``tasks.json`` export artefact).
FORBIDDEN: tuple[str, ...] = (
    # private agent workspace / task material
    ".agent-local",
    "taskpack",
    "PROGRESS.json",
    "TASKS.json",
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
CASE_SENSITIVE = frozenset({"HANDOFF", "HIGH_GATE", "TASKS.json"})

#: Structural agent names (``impl-u09``, ``review-u07``, ...), not just the literal examples.
AGENT_NAME_PATTERN = re.compile(r"\b(?:impl|review|rev|fix|test)-u[0-9]{2}\b", re.IGNORECASE)

#: Internal task ids and review labels.  Deliberately case-sensitive (an internal ``U05`` is not
#: a lower-case ``u05``) and public-facing only: source/test docstrings may keep ``(task U05)``.
#: The suffixed form comes first so ``U07-F1`` is reported whole rather than as ``U07``.
INTERNAL_LABEL_PATTERN = re.compile(r"\bU\d\d-[A-Z0-9-]+\b|\bU(0\d|10)\b|\breview (round \d|F\d)")


def _contains(text: str, marker: str) -> bool:
    if marker in CASE_SENSITIVE:
        if marker.isidentifier():
            # Whole identifier only: HANDOFF must not fire on HANDOFF_DIRECTORY.
            return re.search(rf"(?<![A-Za-z0-9_]){re.escape(marker)}(?![A-Za-z0-9_])", text) is not None
        return marker in text
    return marker.lower() in text.lower()


def scan_text(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, marker)`` for every hard marker in ``text``."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for marker in FORBIDDEN:
            if _contains(line, marker):
                findings.append((line_number, marker))
        for match in AGENT_NAME_PATTERN.finditer(line):
            findings.append((line_number, match.group(0)))
    return findings


def scan_labels(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, label)`` for every internal task id / review label in ``text``."""
    findings: list[tuple[int, str]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        findings.extend((line_number, match.group(0)) for match in INTERNAL_LABEL_PATTERN.finditer(line))
    return findings


def is_public_facing(label: str) -> bool:
    """True for the prose/workflow files a consumer reads (not source or test modules)."""
    return label in SCANNED_FILES or label.startswith(PUBLIC_FACING_PREFIXES)


def scanned_files() -> list[Path]:
    """Every file on disk subject to the hard-marker rule (tracked or about to be committed)."""
    files: set[Path] = set()
    for directory_name in SCANNED_DIRECTORIES:
        directory = REPO_ROOT / directory_name
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            files.add(path)
    for name in SCANNED_FILES:
        path = REPO_ROOT / name
        if path.is_file():
            files.add(path)
    return sorted(files)


def scan_files(files: Iterable[Path], *, root: Path | None = None) -> list[str]:
    """Human-readable violations for a set of files (hard markers, plus labels for public prose)."""
    base = REPO_ROOT if root is None else root
    violations: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:  # pragma: no cover - only an unreadable tree hits this
            violations.append(f"{path}: unreadable ({exc})")
            continue
        try:
            label = path.relative_to(base).as_posix()
        except ValueError:  # pragma: no cover - tmp_path in a test
            label = str(path)
        if label not in SELF_REFERENTIAL_FILES:
            for line_number, marker in scan_text(text):
                violations.append(f"{label}:{line_number}: forbidden marker {marker!r}")
        if is_public_facing(label):
            for line_number, found in scan_labels(text):
                violations.append(f"{label}:{line_number}: forbidden internal label {found!r}")
    return violations


# --------------------------------------------------------------------------
# the repository as it is committed
# --------------------------------------------------------------------------
def test_public_tree_contains_no_internal_material_or_task_labels() -> None:
    violations = scan_files(scanned_files())
    assert not violations, "internal material found in public files:\n" + "\n".join(violations)


def test_every_tracked_scanned_file_is_scanned() -> None:
    """The scanner's file set must cover everything git tracks in the scanned paths.

    Without this, a new directory could be added and silently never scanned.
    """
    result = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--",
            *SCANNED_DIRECTORIES,
            *SCANNED_FILES,
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    tracked = {name for name in result.stdout.split("\0") if name}
    scanned = {
        path.relative_to(REPO_ROOT).as_posix() for path in scanned_files() if path.is_relative_to(REPO_ROOT)
    }
    missing = sorted(tracked - scanned)
    assert not missing, f"tracked files are not scanned: {missing}"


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
        path.relative_to(REPO_ROOT).as_posix() for path in scanned_files() if path.is_relative_to(REPO_ROOT)
    }
    missing = sorted(expected - existing)
    assert not missing, f"required public documents are missing: {missing}"


# --------------------------------------------------------------------------
# the scanner itself must be able to fail (hard markers)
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


def test_tasks_json_marker_is_case_sensitive() -> None:
    """The internal ``TASKS.json`` is forbidden; the lower-case export artefact is public."""
    assert scan_text("write the export to tasks.json") == []
    assert scan_text("the internal TASKS.json lists the work") != []


# --------------------------------------------------------------------------
# the scanner itself must be able to fail (internal task ids / review labels)
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "label",
    ["U00", "U09", "U10", "U07-F1", "U05-R1-F2", "review round 3", "review F1"],
)
def test_scanner_detects_internal_task_labels(label: str) -> None:
    findings = scan_labels(f"first line\nthe {label} label survived\nlast line")
    assert findings == [(2, label)], f"the label scanner does not detect {label!r} exactly"


def test_label_scanner_ignores_ordinary_text() -> None:
    assert scan_labels("upstream v1.0.0rc1 ships contracts/issue-task/v1") == []
    assert scan_labels("task U05-style history in a source docstring") != []
    assert scan_labels("lowercase u05 is not an internal task id") == []


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("README.md", True),
        ("CHANGELOG.md", True),
        ("AGENTS.md", True),
        ("docs/architecture.md", True),
        ("examples/tools.lock.toml", True),
        (".github/workflows/watch.yml", True),
        ("src/upstream_sync/taskgen.py", False),
        ("tests/test_taskgen.py", False),
        ("tests/support/gitgraph.py", False),
    ],
)
def test_public_facing_classification(label: str, expected: bool) -> None:
    assert is_public_facing(label) is expected


def test_planted_label_in_a_public_facing_file_is_reported(tmp_path: Path) -> None:
    """The integration point, not just the regex: a planted id under docs/ must fail the scan."""
    planted = tmp_path / "docs" / "planted.md"
    planted.parent.mkdir()
    planted.write_text("harmless prose\nsee (U09) for the changelog entry\n", encoding="utf-8")
    violations = scan_files([planted], root=tmp_path)
    assert any("forbidden internal label" in violation and "U09" in violation for violation in violations)


def test_label_rule_does_not_apply_to_source_or_test_files(tmp_path: Path) -> None:
    """``(task U05)`` is allowed in code; it is only forbidden in public-facing prose."""
    planted = tmp_path / "src" / "module.py"
    planted.parent.mkdir()
    planted.write_text('"""Module (task U05)."""\n', encoding="utf-8")
    assert scan_files([planted], root=tmp_path) == []

    test_module = tmp_path / "tests" / "test_module.py"
    test_module.parent.mkdir()
    test_module.write_text('"""Regression (U05-R1-F1)."""\n', encoding="utf-8")
    assert scan_files([test_module], root=tmp_path) == []


def test_self_referential_modules_are_exempt_from_hard_markers_only() -> None:
    """The guards that name forbidden material are exempt; they are not public-facing prose."""
    assert "tests/test_repo_hygiene.py" in SELF_REFERENTIAL_FILES
    assert ".github/workflows/ci.yml" in SELF_REFERENTIAL_FILES
    assert not is_public_facing("tests/test_repo_hygiene.py")
    assert is_public_facing(".github/workflows/ci.yml")

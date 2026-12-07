"""Secret-hygiene guard for the test suite (U02 follow-up).

CI's "No credential-shaped strings in the working tree" job greps every tracked
file for GitHub token shapes and PEM private-key headers.  PR #4 proved the
suite needs its own guard: a fixture token with a real-looking ``ghp_`` prefix
tripped the scanner even though it was synthetic.  This test mirrors the CI
patterns over the repository's Python sources so a fixture cannot silently
regress into a scanner finding.

Scope: every ``*.py`` file under the repository root, read through
:mod:`pathlib`.  ``contracts/`` is frozen and hash-pinned (and holds no Python),
and ``.agent-local/`` is untracked private agent material, so both are skipped
along with tooling directories such as ``.venv`` and ``.git``.

The guard never prints the matched value: CI logs are a leak surface too, so a
finding reports only ``path:line`` and the shape name.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Exactly the shapes the CI audit greps for (``.github/workflows/ci.yml``).
CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github-fine-grained-pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("private-key-header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

#: Directories that are frozen, ignored, or tooling internals — never scanned.
SKIPPED_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        ".agent-local",
        ".dsh",
        "_scratch",
        "__pycache__",
        "contracts",
    }
)


def _python_files() -> list[Path]:
    """All Python files in the worktree that the secret audit must cover."""
    files: list[Path] = []
    for path in sorted(REPO_ROOT.rglob("*.py")):
        relative = path.relative_to(REPO_ROOT)
        if any(part in SKIPPED_DIRECTORIES for part in relative.parts[:-1]):
            continue
        files.append(path)
    return files


def test_u02_no_credential_shaped_strings_in_tests() -> None:
    files = _python_files()
    # A silent empty scan would make this guard vacuous.
    assert files, (
        f"no Python files found under {REPO_ROOT}; the secret hygiene guard is not scanning the tree"
    )

    findings: list[str] = []
    for path in files:
        contents = path.read_text(encoding="utf-8", errors="replace")
        for line_number, line in enumerate(contents.splitlines(), start=1):
            for shape, pattern in CREDENTIAL_PATTERNS:
                if pattern.search(line):
                    findings.append(f"{path.relative_to(REPO_ROOT).as_posix()}:{line_number}: {shape}")

    assert findings == [], "credential-shaped strings must not be committed:\n" + "\n".join(findings)

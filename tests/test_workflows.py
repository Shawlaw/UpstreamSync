"""Static checks for the GitHub Actions workflows.

These tests catch the class of mistake that cannot be caught by ``pytest``
alone once a workflow is already pushed: a YAML syntax error makes GitHub run
zero jobs and report only a generic failure.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

WORKFLOW_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml"))
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def _load(path: Path) -> dict:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} is not a mapping"
    # ``on`` is parsed as the boolean True by YAML 1.1 parsers.
    if True in document and "on" not in document:
        document["on"] = document.pop(True)
    return document


def test_workflow_directory_is_not_empty() -> None:
    assert WORKFLOWS, "no workflow files found"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_parses(path: Path) -> None:
    document = _load(path)
    assert "on" in document, f"{path.name} has no trigger"
    assert "jobs" in document, f"{path.name} has no jobs"
    assert document["jobs"], f"{path.name} has no jobs"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_job_declares_runner_and_steps(path: Path) -> None:
    document = _load(path)
    for name, job in document["jobs"].items():
        if "uses" in job:  # reusable-workflow caller: GitHub forbids runs-on/steps here
            assert "runs-on" not in job and not job.get("steps"), f"{path.name}:{name}"
            continue
        assert "runs-on" in job, f"{path.name}:{name} has no runs-on"
        assert job.get("steps"), f"{path.name}:{name} has no steps"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_declares_explicit_permissions(path: Path) -> None:
    document = _load(path)
    if "permissions" in document:
        if document["permissions"]:
            return
        # ``permissions: {}`` is the strictest declaration there is: it removes the default token
        # permissions from every job. It is accepted only when every job then declares its own
        # permissions, so no job can silently rely on an inherited default (``release.yml``: the
        # build job requests contents/id-token/attestations, the publish job contents: write).
        for name, job in document["jobs"].items():
            assert "permissions" in job, f"{path.name}:{name} relies on the inherited empty default"
        return
    for name, job in document["jobs"].items():
        assert "permissions" in job, f"{path.name}:{name} inherits default token permissions"


def test_ci_test_matrix_covers_macos() -> None:
    """macOS is a supported platform, so the suite must really run there on both minors."""
    document = _load(WORKFLOW_DIR / "ci.yml")
    test_job = document["jobs"]["test"]
    matrix = test_job["strategy"]["matrix"]
    assert "macos-latest" in matrix["os"], "the test matrix does not run on macOS"
    assert "ubuntu-latest" in matrix["os"] and "windows-latest" in matrix["os"]
    assert {"3.12", "3.13"} <= set(matrix["python"])
    assert test_job["strategy"].get("fail-fast") is False


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_third_party_actions_are_pinned_to_full_shas(path: Path) -> None:
    document = _load(path)
    unpinned: list[str] = []
    for job_name, job in document["jobs"].items():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if not uses or uses.startswith("./"):
                continue
            reference = uses.rsplit("@", 1)[-1]
            if not FULL_SHA.match(reference):
                unpinned.append(f"{job_name}: {uses}")
    assert not unpinned, "actions must be pinned to a full commit SHA:\n" + "\n".join(unpinned)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_credential_shaped_strings(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"gh[pousr]_[A-Za-z0-9]{20,}", text)
    assert not re.search(r"github_pat_[A-Za-z0-9_]{20,}", text)

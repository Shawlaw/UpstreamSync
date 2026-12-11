"""Contract tests for ``.github/workflows/release.yml``: the only place release artefacts come from.

Why this file exists
    A release workflow is a security boundary, not automation convenience: it holds an OIDC
    identity that can sign an attestation, it can write a GitHub release, and whatever it builds
    is what a consumer installs. A grep-only test cannot tell a fail-closed guard from an inverted
    one, so every rule below is executable, and every rule is shown to be **load-bearing** by a
    mutation table: the named edit is applied to a copy of the real file and the named check must
    fail. A rule without a mutation is not a rule, only a comment.

The rules (each has its own test below)
    * exactly one trigger, ``workflow_dispatch``, with an optional ``tag``, an optional ``ref``
      (a full commit SHA) and a ``mode`` choice that defaults to the non-publishing ``build-only``.
      Exactly one of ``tag``/``ref`` must be given; ``publish`` requires the tag and refuses a ref;
    * top-level ``permissions: {}``; the build job requests exactly ``contents: read``,
      ``id-token: write`` and ``attestations: write``; the publish job exactly ``contents: write``;
    * the publish job needs the build job, is gated on ``inputs.mode == 'publish'`` with a tag and
      runs behind ``environment: release``;
    * no package index, no upload token and no repository secret anywhere: the job token
      (``github.token``) and OIDC are the only credentials;
    * every action is one of the five approved ones, pinned to its exact 40-hex commit and
      carrying a version comment;
    * no expression is interpolated into a ``run:`` block (inputs travel through ``env:``) and no
      expression appears outside ``with:``/``env:``/``if:``;
    * the tag path verifies shape, annotated tag object, checkout equal to the tag's commit and
      ``pyproject.toml`` version equal to the tag without its ``v``; the ref path verifies a full
      40-hex commit and that the checkout equals it, and skips **only** the tag-specific checks; the
      tag guards are gated on the tag input, so the ref path cannot run them and the tag path
      cannot skip them (proven statically and by executing the step in a scratch repository);
    * the build job builds with ``tools/release.py``, proves the fresh install, asserts that
      ``SHA256SUMS`` covers the wheel and the sdist, attests every file in ``dist/`` and uploads
      ``dist/``; the publish job downloads that artefact, re-verifies ``SHA256SUMS``, refuses an
      existing release, and creates the release with ``--verify-tag`` from the artefact files;
    * the workflow never moves, replaces or deletes a tag or a release;
    * the file is LF, and the generic lint in ``tests/test_workflows.py`` accepts it.

Mutation evidence is the parametrised ``test_every_rule_is_load_bearing``: its ids are the table.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
RELEASE = WORKFLOW_DIR / "release.yml"
GENERIC_LINT = REPO_ROOT / "tests" / "test_workflows.py"
RELEASE_DOC = REPO_ROOT / "docs" / "release.md"

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"^v[0-9]+(?:\.[0-9]+)*$")
USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(?P<action>[^@\s]+)@(?P<ref>\S+?)(?:\s+#\s*(?P<comment>.*))?$")
EXPRESSION = "${{"

#: The only actions the release procedure approved, each at its exact commit.
EXPECTED_PINS: dict[str, str] = {
    "actions/checkout": "11bd71901bbe5b1630ceea73d27597364c9af683",
    "actions/setup-python": "42375524e23c412d93fb67b49958b491fce71c38",
    "actions/attest-build-provenance": "e8998f949152b193b063cb0ec769d69d929409be",
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
    "actions/download-artifact": "d3f86a106a0bac45b974a628896c90dbdf5c8093",
}
BUILD_PERMISSIONS = {"contents": "read", "id-token": "write", "attestations": "write"}
PUBLISH_PERMISSIONS = {"contents": "write"}

#: Whole script lines the tag guard must carry (the tag and version logic, not a comment).
TAG_GUARD_LINES = (
    r"tag_pattern='^v[0-9]+\.[0-9]+\.[0-9]+$'",
    'if ! git rev-parse --verify --quiet "refs/tags/${TAG}" > /dev/null; then',
    'tag_kind="$(git cat-file -t "refs/tags/${TAG}")"',
    'if [ "$tag_kind" != "tag" ]; then',
    'if [ "$tag_commit" != "$checkout_commit" ]; then',
    'tag_version="${TAG#v}"',
    'if [ "$declared_version" != "$tag_version" ]; then',
)

#: Whole script lines the ref path must carry: a full commit SHA, checked out exactly.
REF_GUARD_LINES = (
    r"ref_pattern='^[0-9a-f]{40}$'",
    'if ! printf \'%s\\n\' "$REF" | grep -Eq "$ref_pattern"; then',
    'if [ "$checkout_commit" != "$REF" ]; then',
)

#: Whole script lines that pin the dispatch contract (exactly one source; publish needs the tag).
DISPATCH_LINES = (
    'if [ -n "${TAG}" ] && [ -n "${REF}" ]; then',
    'if [ -z "${TAG}" ] && [ -z "${REF}" ]; then',
    'if [ -z "${TAG}" ]; then',
    'if [ -n "${TAG}" ]; then',
)

#: The build step that verifies the tag or the pinned commit.
VALIDATION_STEP = "Verify the tag or the pinned commit"
TAG_CHECKOUT_CONDITION = "inputs.tag != ''"
REF_CHECKOUT_CONDITION = "inputs.tag == ''"


# --------------------------------------------------------------------------
# parsed-document helpers
# --------------------------------------------------------------------------
def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _document(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(_text(path))
    assert isinstance(document, dict), f"{path.name} is not a mapping"
    # ``on`` is parsed as the boolean True by YAML 1.1 parsers.
    if True in document and "on" not in document:
        document["on"] = document.pop(True)
    return document


def _steps(document: dict[str, Any], job: str) -> list[dict[str, Any]]:
    steps = document["jobs"][job].get("steps") or []
    assert isinstance(steps, list) and steps, f"{job} has no steps"
    return steps


def _run_scripts(document: dict[str, Any]) -> list[tuple[str, str]]:
    """``(job/step label, script)`` for every ``run:`` block in the workflow."""
    scripts: list[tuple[str, str]] = []
    for job_name, job in document["jobs"].items():
        for index, step in enumerate(job.get("steps") or []):
            script = step.get("run")
            if script:
                scripts.append((f"{job_name}:{step.get('name') or index}", script))
    return scripts


def _run_lines(document: dict[str, Any]) -> set[str]:
    return {line.strip() for _label, script in _run_scripts(document) for line in script.splitlines()}


def _uses(document: dict[str, Any]) -> list[tuple[str, str]]:
    """``(job name, uses value)`` for every step that uses an action."""
    return [
        (job_name, str(step["uses"]))
        for job_name, job in document["jobs"].items()
        for step in job.get("steps") or []
        if step.get("uses")
    ]


# --------------------------------------------------------------------------
# individual rules: each returns human-readable problems, never raises
# --------------------------------------------------------------------------
def check_triggers(path: Path) -> list[str]:
    problems: list[str] = []
    document = _document(path)
    trigger = document.get("on")
    if not isinstance(trigger, dict):
        return [f"the workflow must be dispatchable only, found trigger {trigger!r}"]
    if list(trigger) != ["workflow_dispatch"]:
        problems.append("the only trigger must be workflow_dispatch, found " + ", ".join(sorted(trigger)))
    text = _text(path)
    for forbidden in ("pull_request", "push:"):
        if forbidden in text:
            problems.append(f"the workflow must never be triggered by {forbidden!r}")
    return problems


def check_inputs(path: Path) -> list[str]:
    problems: list[str] = []
    dispatch = _document(path)["on"]["workflow_dispatch"]
    inputs = dispatch.get("inputs") or {}
    if set(inputs) != {"tag", "ref", "mode"}:
        return [f"the dispatch inputs must be exactly tag, ref and mode, found {sorted(inputs)}"]
    tag = inputs["tag"]
    ref = inputs["ref"]
    mode = inputs["mode"]
    # A tag is one of two ways to name the source, so neither input may be mandatory: build-only
    # proves a pinned commit before a tag exists, and publish names the tag.
    if tag.get("required") is not False:
        problems.append("the tag input must be optional: a build-only proof names ref instead")
    if tag.get("type") != "string":
        problems.append(f"the tag input must be a string, found {tag.get('type')!r}")
    if ref.get("required") is not False:
        problems.append("the ref input must be optional")
    if ref.get("type") != "string":
        problems.append(f"the ref input must be a string, found {ref.get('type')!r}")
    description = str(ref.get("description") or "")
    if "40-character" not in description or "commit" not in description:
        problems.append("the ref input must document that it is a full 40-character commit SHA")
    if mode.get("type") != "choice":
        problems.append(f"the mode input must be a choice, found {mode.get('type')!r}")
    if set(mode.get("options") or []) != {"build-only", "publish"}:
        problems.append(f"the mode options must be build-only and publish, found {mode.get('options')!r}")
    if mode.get("default") != "build-only":
        problems.append(
            "the mode default must be build-only: a dispatch that does not ask to publish "
            f"must not publish, found {mode.get('default')!r}"
        )
    return problems


def check_top_level_permissions(path: Path) -> list[str]:
    document = _document(path)
    if "permissions" not in document:
        return ["the workflow must declare top-level permissions: {}"]
    if document["permissions"] != {}:
        return [f"top-level permissions must be exactly {{}}, found {document['permissions']!r}"]
    return []


def check_job_permissions(path: Path) -> list[str]:
    problems: list[str] = []
    jobs = _document(path)["jobs"]
    if set(jobs) != {"build", "publish"}:
        problems.append(f"the workflow must have exactly the build and publish jobs, found {sorted(jobs)}")
        return problems
    build = jobs["build"].get("permissions")
    if build != BUILD_PERMISSIONS:
        problems.append(
            "the build job must request exactly contents: read, id-token: write and "
            f"attestations: write, found {build!r}"
        )
    publish = jobs["publish"].get("permissions")
    if publish != PUBLISH_PERMISSIONS:
        problems.append(f"the publish job must request exactly contents: write, found {publish!r}")
    return problems


def check_publish_guards(path: Path) -> list[str]:
    problems: list[str] = []
    jobs = _document(path)["jobs"]
    publish = jobs.get("publish") or {}
    needs = publish.get("needs")
    if not (needs == "build" or needs == ["build"]):
        problems.append(f"the publish job must need the build job, found {needs!r}")
    condition = str(publish.get("if") or "").strip()
    if "inputs.mode == 'publish'" not in condition:
        problems.append(f"the publish job must be gated on inputs.mode == 'publish', found {condition!r}")
    if "inputs.tag != ''" not in condition:
        problems.append(
            "the publish job must require the tag input: a pinned commit is never published, "
            f"found {condition!r}"
        )
    if publish.get("environment") != "release":
        problems.append(
            "the publish job must run behind environment: release (the operator's protection "
            f"rule), found {publish.get('environment')!r}"
        )
    for job_name in ("build", "publish"):
        runner = (jobs.get(job_name) or {}).get("runs-on")
        if runner != "ubuntu-latest":
            problems.append(f"the {job_name} job must run on ubuntu-latest, found {runner!r}")
    return problems


def check_checkout(path: Path) -> list[str]:
    problems: list[str] = []
    document = _document(path)
    checkouts = [
        step
        for step in _steps(document, "build")
        if str(step.get("uses") or "").startswith("actions/checkout@")
    ]
    if len(checkouts) != 2:
        return [
            "the build job must check out exactly twice (the tag path and the ref path), "
            f"found {len(checkouts)}"
        ]
    tag_checkout = next(
        (step for step in checkouts if (step.get("with") or {}).get("ref") == "${{ inputs.tag }}"),
        None,
    )
    ref_checkout = next(
        (step for step in checkouts if (step.get("with") or {}).get("ref") == "${{ inputs.ref }}"),
        None,
    )
    if tag_checkout is None:
        problems.append("the tag path must check out the tag's commit (ref: ${{ inputs.tag }})")
    else:
        if str(tag_checkout.get("if") or "").strip() != TAG_CHECKOUT_CONDITION:
            problems.append(
                f"the tag checkout must be gated on {TAG_CHECKOUT_CONDITION}, "
                f"found {tag_checkout.get('if')!r}"
            )
        _check_checkout_step(problems, tag_checkout, "tag")
    if ref_checkout is None:
        problems.append("the ref path must check out the requested commit (ref: ${{ inputs.ref }})")
    else:
        if str(ref_checkout.get("if") or "").strip() != REF_CHECKOUT_CONDITION:
            problems.append(
                f"the ref checkout must be gated on {REF_CHECKOUT_CONDITION}, "
                f"found {ref_checkout.get('if')!r}"
            )
        _check_checkout_step(problems, ref_checkout, "ref")
    for name, value in (
        ("TAG", "${{ inputs.tag }}"),
        ("REF", "${{ inputs.ref }}"),
        ("MODE", "${{ inputs.mode }}"),
    ):
        env_value = next(
            (
                (step.get("env") or {}).get(name)
                for step in _steps(document, "build")
                if name in (step.get("env") or {})
            ),
            None,
        )
        if env_value != value:
            problems.append(f"{name} must reach the shell through env: {name}, found {env_value!r}")
    return problems


def _check_checkout_step(problems: list[str], step: dict[str, Any], label: str) -> None:
    with_ = step.get("with") or {}
    if with_.get("persist-credentials") is not False:
        problems.append(f"the {label} checkout must not persist credentials in .git/config")
    # The tag path needs the tag objects and the ref path needs the full history to resolve the
    # pinned commit; a shallow checkout would make the verification lie or fail.
    if with_.get("fetch-depth") != 0:
        problems.append(f"the {label} checkout must fetch full history (fetch-depth: 0)")


def check_actions_are_pinned(path: Path) -> list[str]:
    problems: list[str] = []
    found: set[str] = set()
    for line in _text(path).splitlines():
        if "uses:" not in line:
            continue
        match = USES_LINE.match(line)
        if match is None:
            problems.append(f"malformed uses line: {line.strip()!r}")
            continue
        action, reference, comment = match.group("action"), match.group("ref"), match.group("comment")
        found.add(action)
        approved = EXPECTED_PINS.get(action)
        if approved is None:
            problems.append(f"unexpected action: {action}")
            continue
        if not FULL_SHA.match(reference):
            problems.append(f"{action} is not pinned to a full commit SHA: {reference!r}")
        elif reference != approved:
            problems.append(f"action {action} is not the approved pin: {reference} != {approved}")
        if not comment or not VERSION_COMMENT.match(comment.strip()):
            problems.append(f"action {action} has no version comment")
    missing = sorted(set(EXPECTED_PINS) - found)
    if missing:
        problems.append(f"the workflow no longer uses: {', '.join(missing)}")
    return problems


def check_expressions(path: Path) -> list[str]:
    """Expressions live only under ``with:``/``env:``/``if:``; never inside a ``run:`` block."""
    problems: list[str] = []

    def walk(node: Any, trail: tuple[str, ...]) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, (*trail, str(key)))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, (*trail, str(index)))
        elif isinstance(node, str) and EXPRESSION in node:
            containers = {"with", "env", "if"}.intersection(trail)
            if not containers:
                problems.append(f"expression outside with/env/if: {'.'.join(trail)}")

    document = _document(path)
    walk(document, ())
    for label, script in _run_scripts(document):
        if EXPRESSION in script:
            problems.append(f"{label}: a run: block interpolates an expression")
    return problems


def check_no_credentials(path: Path) -> list[str]:
    problems: list[str] = []
    text = _text(path)
    lowered = text.lower()
    for forbidden in ("pypi", "twine"):
        if forbidden in lowered:
            problems.append(
                f"the workflow must not mention {forbidden!r}: this release has no package-index step"
            )
    if "secrets." in lowered or re.search(r"\bsecrets\b", lowered):
        problems.append("the workflow must reference no repository secret")
    # Comments in a run: block are not executed, so only the executable lines are scanned.
    scripts = "\n".join(
        line
        for _label, script in _run_scripts(_document(path))
        for line in script.splitlines()
        if not line.strip().startswith("#")
    ).lower()
    if "upload" in scripts:
        problems.append("a run: block must not upload anything: the artefact upload is an action")
    for forbidden in ("twine", "pypi", "pip upload", "gh release upload", "gh release edit"):
        if forbidden in scripts:
            problems.append(f"a run: block must not run {forbidden!r}")
    return problems


def _validation_script(path: Path) -> str:
    """The build job's source-verification step, which every dispatch passes through."""
    document = _document(path)
    for step in _steps(document, "build"):
        if step.get("name") == VALIDATION_STEP:
            return str(step["run"])
    raise AssertionError(f"the build job has no {VALIDATION_STEP!r} step")


def check_tag_guard(path: Path) -> list[str]:
    lines = _run_lines(_document(path))
    return [f"the tag guard line is missing: {line}" for line in TAG_GUARD_LINES if line not in lines]


def check_dispatch_selection(path: Path) -> list[str]:
    """Exactly one source, and the tag/ref guards may only run on their own path.

    The tag-specific checks are *skipped* on the ref path, so they must sit inside the
    ``if [ -n "${TAG}" ]`` branch: a tag guard that drifted outside it would either run without a
    tag (nonsense) or stop running on the tag path (a silent weakening). The ref guards sit in the
    ``else`` branch for the same reason. The dispatch guards themselves must exist as whole lines.
    """
    problems: list[str] = []
    stripped = [line.strip() for line in _validation_script(path).splitlines()]
    problems.extend(
        f"the dispatch guard line is missing: {line}" for line in DISPATCH_LINES if line not in stripped
    )
    try:
        start = stripped.index('if [ -n "${TAG}" ]; then')
        fence = stripped.index("else", start)
    except ValueError:
        problems.append("the validation step must branch on the tag input (one if/else over TAG and REF)")
        return problems
    tag_window = stripped[start:fence]
    ref_window = stripped[fence:]
    problems.extend(
        f"the tag guard is not gated on the tag input: {line}"
        for line in TAG_GUARD_LINES
        if line not in tag_window
    )
    problems.extend(
        f"the ref guard is missing from the ref branch: {line}"
        for line in REF_GUARD_LINES
        if line not in ref_window
    )
    return problems


def check_artefacts(path: Path) -> list[str]:
    problems: list[str] = []
    document = _document(path)
    build_steps = _steps(document, "build")
    publish_steps = _steps(document, "publish")
    scripts = "\n".join(script for _label, script in _run_scripts(document))

    for command in ("python tools/release.py build --out dist", "python tools/release.py verify --dir dist"):
        if command not in scripts:
            problems.append(f"the build job must run: {command}")
    if "SHA256SUMS does not cover" not in scripts:
        problems.append("the build job must assert that SHA256SUMS covers the wheel and the sdist")

    attestation = [
        step
        for step in build_steps
        if str(step.get("uses") or "").startswith("actions/attest-build-provenance@")
    ]
    if len(attestation) != 1:
        problems.append(f"the build job must attest the artefacts exactly once, found {len(attestation)}")
    elif (attestation[0].get("with") or {}).get("subject-path") != "dist/*":
        problems.append(
            "the attestation subject-path must be dist/* so every artefact file is attested, found "
            f"{(attestation[0].get('with') or {}).get('subject-path')!r}"
        )

    upload = [
        step for step in build_steps if str(step.get("uses") or "").startswith("actions/upload-artifact@")
    ]
    if len(upload) != 1:
        problems.append(f"the build job must upload the artefacts exactly once, found {len(upload)}")
    elif (upload[0].get("with") or {}) != {
        "name": "release-dist",
        "path": "dist/",
        "if-no-files-found": "error",
        "retention-days": 30,
    }:
        problems.append(
            f"the upload must carry exactly dist/ as release-dist, found {upload[0].get('with')!r}"
        )

    download = [
        step for step in publish_steps if str(step.get("uses") or "").startswith("actions/download-artifact@")
    ]
    if len(download) != 1:
        problems.append(f"the publish job must download the artefact exactly once, found {len(download)}")
    elif (download[0].get("with") or {}) != {"name": "release-dist", "path": "dist"}:
        problems.append(
            f"the download must restore release-dist into dist/, found {download[0].get('with')!r}"
        )

    if any(
        str(step.get("uses") or "").startswith(
            ("actions/attest-build-provenance@", "actions/upload-artifact@")
        )
        for step in publish_steps
    ):
        problems.append("the publish job must publish the attested bytes, never re-attest or re-upload")
    return problems


def check_publish_mechanics(path: Path) -> list[str]:
    problems: list[str] = []
    document = _document(path)
    lines = _run_lines(document)
    text = _text(path)
    if not any("sha256sum --check --strict SHA256SUMS" in line for line in lines):
        problems.append("the publish job must re-verify SHA256SUMS on the downloaded bytes")
    if not any('gh release create "$TAG"' in line for line in lines):
        problems.append("the publish job must create the release with gh release create")
    if not any("--verify-tag" in line for line in lines):
        problems.append("gh release create must use --verify-tag")
    if not any('--notes-file "$RUNNER_TEMP/release-notes.txt"' in line for line in lines):
        problems.append("the release must use the generated notes file")
    if not any(line == "dist/*" for line in lines):
        problems.append("the release must attach the artefact files (dist/*)")
    if not any("already exists" in line and line.startswith('echo "::error::') for line in lines):
        problems.append("the publish job must refuse a release that already exists")
    if not any("gh attestation verify" in line for line in lines):
        problems.append("the workflow must print how a consumer verifies the attestation")
    if "no section for {version}" not in text:
        problems.append("the notes generator must refuse a version without a CHANGELOG section")
    if '"${{ github.token }}"' not in text and "github.token" not in text:
        problems.append("the publish job must authenticate with the job token (github.token)")
    return problems


def check_no_tag_mutation(path: Path) -> list[str]:
    problems: list[str] = []
    scripts = "\n".join(script for _label, script in _run_scripts(_document(path)))
    for forbidden in (
        "git tag ",
        "git push",
        "--force",
        "gh release edit",
        "gh release delete",
        "gh release upload",
    ):
        if forbidden in scripts:
            problems.append(f"the workflow must not manipulate the tag or the release ({forbidden!r})")
    return problems


def check_concurrency(path: Path) -> list[str]:
    problems: list[str] = []
    concurrency = _document(path).get("concurrency")
    if not isinstance(concurrency, dict):
        return ["the workflow must declare a release concurrency group"]
    if concurrency.get("group") != "upstream-sync-release":
        problems.append(
            f"the concurrency group must be upstream-sync-release, found {concurrency.get('group')!r}"
        )
    if concurrency.get("cancel-in-progress") is not False:
        problems.append("a running release must never be cancelled (cancel-in-progress: false)")
    return problems


def check_line_endings(path: Path) -> list[str]:
    if b"\r" in path.read_bytes():
        return ["the workflow file must use LF line endings"]
    return []


#: Every check, in the order a reviewer reads the file.
CHECKS = (
    check_triggers,
    check_inputs,
    check_top_level_permissions,
    check_job_permissions,
    check_publish_guards,
    check_checkout,
    check_actions_are_pinned,
    check_expressions,
    check_no_credentials,
    check_tag_guard,
    check_dispatch_selection,
    check_artefacts,
    check_publish_mechanics,
    check_no_tag_mutation,
    check_concurrency,
    check_line_endings,
)


def all_problems(path: Path) -> list[str]:
    """Every violation of every rule, for one workflow file."""
    return [problem for check in CHECKS for problem in check(path)]


# --------------------------------------------------------------------------
# the real file satisfies every rule
# --------------------------------------------------------------------------
def test_the_release_workflow_satisfies_every_rule() -> None:
    assert all_problems(RELEASE) == []


def test_the_release_workflow_exists_and_the_other_workflows_keep_their_pins() -> None:
    assert RELEASE.is_file()
    # Permission isolation: only release.yml may carry an elevated permission.
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        if path == RELEASE:
            continue
        text = path.read_text(encoding="utf-8")
        for elevated in ("id-token:", "attestations:", "contents: write"):
            assert elevated not in text, f"{path.name} must not request {elevated!r}"


def test_the_generic_workflow_lint_collects_the_release_workflow() -> None:
    lint = _generic_lint_module()
    assert RELEASE in lint.WORKFLOWS, "the generic lint must not silently skip release.yml"


def test_the_generic_lint_accepts_the_release_workflow() -> None:
    """The generic lint is extended for `permissions: {}`; it must accept the real file."""
    lint = _generic_lint_module()
    lint.test_workflow_parses(RELEASE)
    lint.test_every_job_declares_runner_and_steps(RELEASE)
    lint.test_workflow_declares_explicit_permissions(RELEASE)
    lint.test_third_party_actions_are_pinned_to_full_shas(RELEASE)


def test_the_empty_top_level_permissions_escape_hatch_is_load_bearing(tmp_path: Path) -> None:
    """`permissions: {}` is only accepted when every job declares its own permissions."""
    lint = _generic_lint_module()
    document = {
        "on": "workflow_dispatch",
        "permissions": {},
        "jobs": {"build": {"runs-on": "ubuntu-latest", "steps": [{"run": "true"}]}},
    }
    path = tmp_path / "escape.yml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    with pytest.raises(AssertionError):
        lint.test_workflow_declares_explicit_permissions(path)


def _generic_lint_module() -> Any:
    spec = importlib.util.spec_from_file_location("release_generic_workflow_lint", GENERIC_LINT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------
# the operator procedure is documented next to the workflow
# --------------------------------------------------------------------------
def test_the_operator_procedure_is_documented() -> None:
    assert RELEASE_DOC.is_file(), "docs/release.md must document the operator procedure"
    text = RELEASE_DOC.read_text(encoding="utf-8")
    lowered = text.lower()
    for needle in (
        ".github/workflows/release.yml",
        "workflow_dispatch",
        "build-only",
        "publish",
        "environment",
        "protection rule",
        "gh workflow run release.yml",
        "-f tag=",
        "-f ref=",
        "-f mode=build-only",
        "-f mode=publish",
        "gh attestation verify",
        "annotated tag",
        "sha256sums",
        "developer machine",
        "no package index",
        "no secret",
        "write access",
        "unreleased",
        "docs/PINS.md",
    ):
        assert needle.lower() in lowered, f"docs/release.md does not mention {needle!r}"
    assert "pypi" in lowered, "docs/release.md must state that this release publishes no PyPI package"


# --------------------------------------------------------------------------
# executed behaviour: the verification step really branches on tag vs ref
# --------------------------------------------------------------------------
#: ``(id, tag, ref kind, mode, checked-out commit, expected exit)`` for the executed cases.
#: The repository fixture has one commit carrying an annotated ``v1.0.0`` (the declared version),
#: an annotated ``v3.0.0`` (a mismatched version), a lightweight ``v2.0.0``, and a second commit.
TAG_PATH_CASES = (
    ("annotated-tag", "v1.0.0", "", "build-only", "first", 0),
    ("annotated-tag-publish", "v1.0.0", "", "publish", "first", 0),
    ("tag-bad-shape", "1.0.0", "", "build-only", "first", 2),
    ("tag-branch-name", "main", "", "build-only", "first", 2),
    ("tag-missing", "v9.9.9", "", "build-only", "first", 3),
    ("tag-lightweight", "v2.0.0", "", "build-only", "first", 3),
    ("tag-version-mismatch", "v3.0.0", "", "build-only", "first", 4),
    ("tag-checkout-is-not-the-tag", "v1.0.0", "", "build-only", "second", 3),
)
REF_PATH_CASES = (
    ("ref-pinned-commit", "", "first", "build-only", "first", 0),
    ("ref-publish-refused", "", "first", "publish", "first", 2),
    ("ref-branch-name", "", "branch", "build-only", "first", 2),
    ("ref-short-sha", "", "short", "build-only", "first", 2),
    ("ref-uppercase-sha", "", "upper", "build-only", "first", 2),
    ("ref-is-not-the-checkout", "", "first", "build-only", "second", 3),
    ("both-tag-and-ref", "v1.0.0", "first", "build-only", "first", 2),
    ("neither-tag-nor-ref", "", "", "build-only", "first", 2),
)


def _bash() -> str:
    """The POSIX bash to execute the step with, or ``""`` when there is none.

    On Windows ``shutil.which("bash")`` may return the WSL launcher, which is not a POSIX shell,
    so every candidate is probed instead of trusted.
    """
    candidates: list[str] = []
    resolved = shutil.which("bash")
    if resolved:
        candidates.append(resolved)
    candidates.extend(
        [
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            "/bin/bash",
            "/usr/bin/bash",
        ]
    )
    for candidate in candidates:
        if "system32" in candidate.casefold() or "sysnative" in candidate.casefold():
            continue
        path = candidate if os.path.isabs(candidate) else shutil.which(candidate)
        if not path or not os.path.isfile(path):
            continue
        try:
            probe = subprocess.run([path, "-c", "printf ok"], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - broken shell
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "ok":
            return path
    return ""


def _require_shell() -> str:
    if shutil.which("git") is None:
        pytest.skip("git is not installed, so the tag/ref validation cannot be executed here")
    bash = _bash()
    if not bash:  # pragma: no cover - only on a machine without POSIX bash
        pytest.skip(
            "no POSIX bash on this machine, so the workflow's shell guards cannot be executed "
            "here; GitHub's ubuntu/macos/windows runners have one"
        )
    return bash


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=UpstreamSync tests", "-c", "user.email=tests@example.invalid", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def _scratch_repository(tmp_path: Path) -> tuple[Path, str, str]:
    """A disposable repository: two commits, one annotated tag, one mismatched, one lightweight."""
    repo = tmp_path / "repo"
    repo.mkdir()
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "upstream-sync"\nversion = "1.0.0"\n', encoding="utf-8", newline="\n"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "first")
    first = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "tag", "-a", "v1.0.0", "-m", "release 1.0.0", first)
    _git(repo, "tag", "-a", "v3.0.0", "-m", "wrong version", first)
    _git(repo, "tag", "v2.0.0", first)
    pyproject.write_text(
        '[project]\nname = "upstream-sync"\nversion = "1.0.0"\n# second cite\n',
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "second")
    second = _git(repo, "rev-parse", "HEAD").strip()
    return repo, first, second


def _ref_value(kind: str, first: str, second: str) -> str:
    values = {
        "": "",
        "first": first,
        "second": second,
        "branch": "main",
        "short": first[:39],
        "upper": first.upper(),
    }
    assert kind in values, kind
    return values[kind]


def _run_validation(
    repo: Path, tmp_path: Path, *, tag: str, ref: str, mode: str
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "UPSTREAM_SYNC_STATE_TOKEN"):
        environment.pop(name, None)
    environment["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), environment.get("PATH", "")])
    environment["HOME"] = str(tmp_path)
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment["TAG"] = tag
    environment["REF"] = ref
    environment["MODE"] = mode
    return subprocess.run(
        [_require_shell(), "-c", _validation_script(RELEASE)],
        cwd=str(repo),
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


@pytest.mark.parametrize(
    ("tag", "ref_kind", "mode", "checkout", "expected"),
    [case[1:] for case in TAG_PATH_CASES + REF_PATH_CASES],
    ids=[case[0] for case in TAG_PATH_CASES + REF_PATH_CASES],
)
def test_the_source_validation_executes(
    tag: str, ref_kind: str, mode: str, checkout: str, expected: int, tmp_path: Path
) -> None:
    """The real verification step, executed in a scratch repository, for both sources."""
    repo, first, second = _scratch_repository(tmp_path)
    _git(repo, "checkout", "-q", first if checkout == "first" else second)
    result = _run_validation(repo, tmp_path, tag=tag, ref=_ref_value(ref_kind, first, second), mode=mode)
    message = result.stdout + result.stderr
    assert result.returncode == expected, message
    if expected:
        assert "::error::" in result.stdout, "a refusal must print an ::error:: annotation"


def test_the_tag_guards_run_on_the_tag_path_and_are_skipped_only_on_the_ref_path(tmp_path: Path) -> None:
    """Same commit, two sources: the tag guards refuse the tag, the ref path accepts the commit.

    ``v3.0.0`` is an annotated tag on the first commit whose version the tree does not declare
    (it says 1.0.0), so the tag path must exit 4. The identical commit is a valid build-only proof,
    which proves the tag-shape/annotated/version checks are skipped on the ref path - and the cases
    above prove they still run on the tag path.
    """
    repo, first, _second = _scratch_repository(tmp_path)
    _git(repo, "checkout", "-q", first)
    tag_result = _run_validation(repo, tmp_path, tag="v3.0.0", ref="", mode="build-only")
    ref_result = _run_validation(repo, tmp_path, tag="", ref=first, mode="build-only")
    assert tag_result.returncode == 4, tag_result.stdout + tag_result.stderr
    assert "pyproject.toml declares version" in tag_result.stdout
    assert ref_result.returncode == 0, ref_result.stdout + ref_result.stderr
    assert "the tag-specific checks do not apply" in ref_result.stdout


# --------------------------------------------------------------------------
# mutation table: every rule must be able to fail
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Mutation:
    """One edit to the real workflow text and the problem substring that edit must cause."""

    label: str
    old: str
    new: str
    expected: str


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "trigger-push",
        "on:\n  workflow_dispatch:",
        "on:\n  push:\n  workflow_dispatch:",
        "the only trigger must be workflow_dispatch",
    ),
    Mutation(
        "trigger-pull-request",
        "on:\n  workflow_dispatch:",
        "on:\n  pull_request:\n  workflow_dispatch:",
        "the only trigger must be workflow_dispatch",
    ),
    Mutation(
        "top-level-permissions",
        "\npermissions: {}\n",
        "\npermissions:\n  contents: write\n",
        "top-level permissions must be exactly",
    ),
    Mutation(
        "build-permissions-drop-attestations",
        "      contents: read\n      id-token: write\n      attestations: write",
        "      contents: read\n      id-token: write",
        "the build job must request exactly",
    ),
    Mutation(
        "publish-permissions-add-id-token",
        "    permissions:\n      contents: write",
        "    permissions:\n      contents: write\n      id-token: write",
        "the publish job must request exactly contents: write",
    ),
    Mutation(
        "publish-mode-guard",
        "    if: inputs.mode == 'publish' && inputs.tag != ''",
        "    if: always()",
        "gated on inputs.mode == 'publish'",
    ),
    Mutation(
        "publish-requires-the-tag-input",
        " && inputs.tag != ''",
        "",
        "the publish job must require the tag input",
    ),
    Mutation(
        "publish-environment",
        "    environment: release\n",
        "",
        "environment: release",
    ),
    Mutation(
        "publish-needs-build",
        "    needs: build\n",
        "",
        "the publish job must need the build job",
    ),
    Mutation(
        "checkout-ref-is-the-tag",
        "          ref: ${{ inputs.tag }}",
        "          ref: main",
        "check out the tag's commit",
    ),
    Mutation(
        "checkout-persist-credentials",
        "          ref: ${{ inputs.tag }}\n          fetch-depth: 0\n          persist-credentials: false",
        "          ref: ${{ inputs.tag }}\n          fetch-depth: 0\n          persist-credentials: true",
        "must not persist credentials",
    ),
    Mutation(
        "ref-checkout-ref",
        "          ref: ${{ inputs.ref }}",
        "          ref: main",
        "must check out the requested commit",
    ),
    Mutation(
        "tag-checkout-full-history",
        "          ref: ${{ inputs.tag }}\n          fetch-depth: 0",
        "          ref: ${{ inputs.tag }}\n          fetch-depth: 1",
        "must fetch full history",
    ),
    Mutation(
        "action-pin-drift",
        "e8998f949152b193b063cb0ec769d69d929409be",
        "e8998f949152b193b063cb0ec769d69d929409bf",
        "is not the approved pin",
    ),
    Mutation(
        "action-unpinned",
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4",
        "actions/upload-artifact@v4",
        "is not pinned to a full commit SHA",
    ),
    Mutation(
        "action-without-version-comment",
        "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093 # v4.3.0",
        "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093",
        "has no version comment",
    ),
    Mutation(
        "expression-in-run",
        'tag_version="${TAG#v}"',
        'tag_version="${{ inputs.tag }}"',
        "a run: block interpolates an expression",
    ),
    Mutation(
        "expression-outside-containers",
        "    name: build, verify and attest",
        "    name: build ${{ inputs.tag }}",
        "expression outside with/env/if",
    ),
    Mutation(
        "no-secret",
        "          GH_TOKEN: ${{ github.token }}\n          GH_REPO: ${{ github.repository }}\n"
        "        run: |\n          set -euo pipefail\n          response=",
        "          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n          GH_REPO: ${{ github.repository }}\n"
        "        run: |\n          set -euo pipefail\n          response=",
        "must reference no repository secret",
    ),
    Mutation(
        "no-package-index",
        "      - name: Install the build backend",
        "      - name: Publish to the index\n        run: |\n          set -euo pipefail\n"
        "          python -m twine upload dist/*\n      - name: Install the build backend",
        "must not mention 'twine'",
    ),
    Mutation(
        "tag-regex",
        r"tag_pattern='^v[0-9]+\.[0-9]+\.[0-9]+$'",
        "tag_pattern='.*'",
        "the tag guard line is missing",
    ),
    Mutation(
        "tag-exists",
        'if ! git rev-parse --verify --quiet "refs/tags/${TAG}" > /dev/null; then',
        "if ! true; then",
        "the tag guard line is missing",
    ),
    Mutation(
        "tag-is-annotated",
        'if [ "$tag_kind" != "tag" ]; then',
        "if false; then",
        "the tag guard line is missing",
    ),
    Mutation(
        "tag-version-equality",
        'if [ "$declared_version" != "$tag_version" ]; then',
        "if false; then",
        "the tag guard line is missing",
    ),
    Mutation(
        "checkout-is-the-tag-commit",
        'if [ "$tag_commit" != "$checkout_commit" ]; then',
        "if false; then",
        "the tag guard line is missing",
    ),
    Mutation(
        "release-verify-tag",
        "            --verify-tag \\\n",
        "",
        "--verify-tag",
    ),
    Mutation(
        "release-already-exists-refusal",
        '              echo "::error::a GitHub release for $TAG already exists; this workflow never '
        'replaces, moves or deletes an existing tag or release"\n              exit 1',
        '              echo "recreating the release"',
        "must refuse a release that already exists",
    ),
    Mutation(
        "publish-reverifies-sha256sums",
        "          sha256sum --check --strict SHA256SUMS",
        "          true",
        "must re-verify SHA256SUMS",
    ),
    Mutation(
        "attestation-subject",
        "          subject-path: dist/*",
        "          subject-path: dist/*.whl",
        "attestation subject-path must be dist/*",
    ),
    Mutation(
        "upload-path",
        "          path: dist/\n          if-no-files-found: error",
        "          path: src/\n          if-no-files-found: error",
        "the upload must carry exactly dist/",
    ),
    Mutation(
        "download-artefact",
        "          name: release-dist\n          path: dist\n",
        "          name: something-else\n          path: dist\n",
        "the download must restore release-dist",
    ),
    Mutation(
        "no-tag-mutation",
        '          gh release create "$TAG" \\',
        '          git tag -f "$TAG"\n          gh release create "$TAG" \\',
        "must not manipulate the tag or the release",
    ),
    Mutation(
        "concurrency-cancel",
        "  cancel-in-progress: false",
        "  cancel-in-progress: true",
        "must never be cancelled",
    ),
    Mutation(
        "concurrency-group",
        "  group: upstream-sync-release",
        "  group: release-${{ github.ref }}",
        "concurrency group must be upstream-sync-release",
    ),
    Mutation(
        "mode-default-publishes",
        "        default: build-only",
        "        default: publish",
        "the mode default must be build-only",
    ),
    Mutation(
        "tag-input-must-stay-optional",
        "        required: false\n        type: string\n      ref:",
        "        required: true\n        type: string\n      ref:",
        "the tag input must be optional",
    ),
    Mutation(
        "both-tag-and-ref-refused",
        '          if [ -n "${TAG}" ] && [ -n "${REF}" ]; then',
        "          if false; then",
        'if [ -n "${TAG}" ] && [ -n "${REF}" ]; then',
    ),
    Mutation(
        "neither-tag-nor-ref-refused",
        '          if [ -z "${TAG}" ] && [ -z "${REF}" ]; then',
        "          if false; then",
        'if [ -z "${TAG}" ] && [ -z "${REF}" ]; then',
    ),
    Mutation(
        "publish-needs-a-tag-not-a-ref",
        '              if [ -z "${TAG}" ]; then',
        "              if false; then",
        'if [ -z "${TAG}" ]; then',
    ),
    Mutation(
        "ref-must-be-a-full-sha",
        r"            ref_pattern='^[0-9a-f]{40}$'",
        r"            ref_pattern='.*'",
        r"ref_pattern='^[0-9a-f]{40}$'",
    ),
    Mutation(
        "ref-must-be-the-checkout",
        '            if [ "$checkout_commit" != "$REF" ]; then',
        "            if false; then",
        'if [ "$checkout_commit" != "$REF" ]; then',
    ),
    Mutation(
        "tag-guards-gated-on-the-tag-input",
        '          if [ -n "${TAG}" ]; then',
        "          if true; then",
        'if [ -n "${TAG}" ]; then',
    ),
    Mutation(
        "tag-and-ref-paths-stay-separate",
        "\n          else\n",
        "\n",
        "must branch on the tag input",
    ),
    Mutation(
        "build-runs-release-tool",
        "          python tools/release.py build --out dist",
        "          python -m build --outdir dist",
        "the build job must run: python tools/release.py build --out dist",
    ),
    Mutation(
        "build-fresh-install-proof",
        "          python tools/release.py verify --dir dist",
        "          echo skipped",
        "the build job must run: python tools/release.py verify --dir dist",
    ),
    Mutation(
        "notes-require-a-changelog-section",
        '              raise SystemExit(f"CHANGELOG.md has no section for {version}; '
        'write the release notes before tagging")',
        "              pass",
        "must refuse a version without a CHANGELOG section",
    ),
    Mutation(
        "sha256sums-coverage-assertion",
        '          if missing:\n              raise SystemExit(f"SHA256SUMS does not cover {missing}")',
        '          if missing:\n              print(f"missing {missing}")',
        "must assert that SHA256SUMS covers",
    ),
)


@pytest.mark.parametrize("mutation", MUTATIONS, ids=[mutation.label for mutation in MUTATIONS])
def test_every_rule_is_load_bearing(mutation: Mutation, tmp_path: Path) -> None:
    """Apply one edit to a copy of the real workflow: the named rule must fail."""
    original = _text(RELEASE)
    assert original.count(mutation.old) == 1, f"the mutation anchor is not unique: {mutation.label}"
    mutated = original.replace(mutation.old, mutation.new, 1)
    assert mutated != original, mutation.label
    path = tmp_path / "release.yml"
    path.write_text(mutated, encoding="utf-8", newline="")
    problems = all_problems(path)
    assert any(mutation.expected in problem for problem in problems), (mutation.label, problems)


def test_a_benign_edit_is_not_reported(tmp_path: Path) -> None:
    """The checks are not vacuous: a cosmetic edit must leave the file clean."""
    original = _text(RELEASE)
    mutated = original.replace("    name: build, verify and attest", "    name: build and attest", 1)
    assert mutated != original
    path = tmp_path / "release.yml"
    path.write_text(mutated, encoding="utf-8", newline="")
    assert all_problems(path) == []


def test_the_workflow_file_is_lf(tmp_path: Path) -> None:
    path = tmp_path / "release.yml"
    path.write_bytes(_text(RELEASE).replace("\n", "\r\n").encode("utf-8"))
    assert check_line_endings(path), "CRLF must be reported"
    assert "LF" in check_line_endings(path)[0]


def test_the_workflow_does_not_reference_an_unapproved_action_set() -> None:
    """The approved pin set is closed: adding an action fails even when it is pinned."""
    found = {action for _job, uses in _uses(_document(RELEASE)) for action in [uses.rsplit("@", 1)[0]]}
    assert found == set(EXPECTED_PINS)

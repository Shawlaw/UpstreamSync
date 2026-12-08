"""Contract checks for the U07 GitHub Actions artifacts.

The reusable workflow, the sandbox self-test, the documented caller example and the
sandbox configuration are security surface, not prose: a future edit could unpin an
action, grant an over-broad permission, drop the fail-closed state-token preflight or
accept a branch as ``tool_ref`` without any *other* test noticing.  Every rule the
brief states for those files is therefore an executable check here.

Mutation evidence (each change was applied to the artifacts by hand and made the named
test fail; the transcript is in the commit message):

* ``actions/checkout@<sha>`` unpinned to ``@v4``:
  ``test_u07_every_third_party_action_is_pinned_to_a_full_sha``
* ``permissions: write-all`` at workflow level:
  ``test_u07_permissions_are_explicit_and_minimal``
* the ``state-token-preflight`` step deleted:
  ``test_u07_state_token_preflight_fails_closed``
* the ``tool_ref`` check loosened to accept a branch name:
  ``test_u07_tool_ref_is_validated_by_the_first_step``
* ``repository: Shawlaw/UpstreamSync`` added to the checkout:
  ``test_u07_checkout_is_the_callers_repository``
* ``cancel-in-progress: true``:
  ``test_u07_concurrency_serialises_scans``
* a ``schedule`` trigger added to the self-test:
  ``test_u07_self_test_is_manual_only``
* ``${{ inputs.tool_ref }}`` interpolated into a ``run:`` block:
  ``test_u07_run_blocks_never_interpolate_expressions``
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
WATCH = WORKFLOW_DIR / "watch.yml"
SELF_TEST = WORKFLOW_DIR / "self-test.yml"
CALLER_EXAMPLE = REPO_ROOT / "examples" / "workflows" / "scheduler-caller.yml"
SELF_TEST_CONFIG = REPO_ROOT / "examples" / "self-test.toml"
DOCS = REPO_ROOT / "docs" / "workflow.md"
GENERIC_LINT = REPO_ROOT / "tests" / "test_workflows.py"

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
TOOL_SHA_PATTERN = "^[0-9a-f]{40}$"

#: The pins the repository already uses in ``ci.yml`` (``AGENTS.md`` / ``SECURITY.md``).
PINNED_CHECKOUT = "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683"
PINNED_SETUP_PYTHON = "actions/setup-python@42375524e23c412d93fb67b49958b491fce71c38"
PIN_VERSION_COMMENTS = {PINNED_CHECKOUT: "# v4.2.2", PINNED_SETUP_PYTHON: "# v5.4.0"}

TOOL_REPOSITORY = "Shawlaw/UpstreamSync"
TOOL_GIT_URL = f"git+https://github.com/{TOOL_REPOSITORY}@"
CONCURRENCY_GROUP = "upstream-sync-${{ github.repository }}"
CALLER_WORKFLOW_PATH = "./.github/workflows/watch.yml"

#: The job/steps pipeline the brief mandates, in order.
EXPECTED_STEP_ORDER = [
    "tool-ref",
    "checkout",
    "setup-python",
    "install",
    "contract-verify",
    "validate-config",
    "state-token-preflight",
    "scan",
    "summary",
]

#: The steps that run a pinned action instead of a shell command.
ACTION_STEP_IDS = frozenset({"checkout", "setup-python"})

#: Keys GitHub accepts on a normal job, a reusable-workflow caller job and a step.
#: A typo here is a workflow-load error, so the shape is checked instead of assumed.
JOB_KEYS = frozenset(
    {
        "name",
        "needs",
        "if",
        "runs-on",
        "permissions",
        "environment",
        "concurrency",
        "strategy",
        "timeout-minutes",
        "env",
        "defaults",
        "steps",
        "outputs",
        "continue-on-error",
        "container",
        "services",
    }
)
CALLER_JOB_KEYS = frozenset(
    {"name", "needs", "if", "uses", "with", "secrets", "permissions", "strategy", "concurrency"}
)
STEP_KEYS = frozenset(
    {
        "id",
        "name",
        "if",
        "uses",
        "run",
        "with",
        "env",
        "shell",
        "working-directory",
        "continue-on-error",
        "timeout-minutes",
    }
)

#: Contexts GitHub exposes inside ``jobs.<job_id>.if`` — and the ones it does not.
JOB_IF_CONTEXTS = ("github", "needs", "vars", "inputs")
UNAVAILABLE_IN_JOB_IF = ("secrets", "env", "matrix", "steps", "strategy", "job", "runner")

#: Permissions a scan workflow must never request (``SECURITY.md``).
FORBIDDEN_PERMISSIONS = (
    "pull-requests",
    "actions",
    "id-token",
    "checks",
    "packages",
    "security-events",
    "attestations",
    "deployments",
    "statuses",
    "pages",
    "discussions",
    "repository-projects",
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _load(path: Path) -> dict[str, Any]:
    """Parse a (possibly example) workflow file and normalise its ``on`` key."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} is not a mapping"
    # YAML 1.1 parsers read the ``on:`` key as the boolean ``True``.
    if True in document and "on" not in document:
        document["on"] = document.pop(True)
    return document


def _steps(document: dict[str, Any], job_name: str) -> list[dict[str, Any]]:
    steps = document["jobs"][job_name].get("steps") or []
    assert isinstance(steps, list) and steps, f"{job_name} has no steps"
    return steps


def _step(document: dict[str, Any], job_name: str, step_id: str) -> dict[str, Any]:
    for step in _steps(document, job_name):
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"{job_name} has no step with id {step_id!r}")


def _normalised_permissions(value: object, where: str) -> dict[str, str]:
    """An explicit permissions mapping: no shorthands, no inheritance."""
    assert isinstance(value, dict), f"{where}: permissions must be an explicit mapping (got {value!r})"
    normalised: dict[str, str] = {}
    for scope, level in value.items():
        assert isinstance(scope, str), f"{where}: permission scope {scope!r} is not a string"
        assert isinstance(level, str), f"{where}: permission {scope} must be read/write (got {level!r})"
        assert level in {"read", "write"}, f"{where}: permission {scope}={level!r} is not read/write"
        normalised[scope] = level
    return normalised


def _heredoc(script: str, marker: str = "PY") -> str:
    """Extract the body of the ``python - ... <<'PY'`` block embedded in a step."""
    lines = script.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if line.rstrip().endswith(f"<<'{marker}'")),
        None,
    )
    assert start is not None, "no embedded python heredoc found"
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].strip() == marker),
        None,
    )
    assert end is not None, "the embedded python heredoc is not terminated"
    return "\n".join(lines[start + 1 : end]) + "\n"


def _generic_lint_module():
    """Load ``tests/test_workflows.py`` so its lint can be exercised directly."""
    spec = importlib.util.spec_from_file_location("u07_generic_workflow_lint", GENERIC_LINT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_workflow(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# watch.yml: triggers, inputs, secret
# --------------------------------------------------------------------------
def test_u07_watch_is_callable_and_dispatchable() -> None:
    document = _load(WATCH)
    assert set(document["on"]) == {"workflow_call", "workflow_dispatch"}
    # Both triggers must expose the same interface so the sandbox can run it directly.
    assert set(document["on"]["workflow_call"]["inputs"]) == set(
        document["on"]["workflow_dispatch"]["inputs"]
    )


def test_u07_watch_inputs_and_defaults() -> None:
    document = _load(WATCH)
    call = document["on"]["workflow_call"]["inputs"]
    dispatch = document["on"]["workflow_dispatch"]["inputs"]
    expected = {
        "config_path": {"required": False, "default": "upstream-sync.toml"},
        "mode": {"required": False, "default": "dry-run"},
        "tool_ref": {"required": True},
        "python_version": {"required": False, "default": "3.12"},
        "verbose": {"required": False, "default": False},
    }
    assert set(call) == set(dispatch) == set(expected)
    for name, spec in expected.items():
        for trigger, inputs in (("workflow_call", call), ("workflow_dispatch", dispatch)):
            entry = inputs[name]
            where = f"{trigger}.inputs.{name}"
            assert entry.get("required", False) is spec["required"], where
            assert isinstance(entry.get("description"), str) and entry["description"], where
            if "default" in spec:
                assert entry.get("default") == spec["default"], where
            else:
                assert "default" not in entry, f"{where}: a required input must not have a default"
    # `mode` is a closed set for a manual run and a free string for a caller, so the
    # workflow itself re-validates it before use.
    assert dispatch["mode"]["type"] == "choice"
    assert set(dispatch["mode"]["options"]) == {"dry-run", "apply"}
    assert call["mode"]["type"] == "string"
    assert call["tool_ref"]["type"] == "string"
    assert call["verbose"]["type"] == "boolean" and dispatch["verbose"]["type"] == "boolean"
    assert dispatch["config_path"]["type"] == "string"
    assert dispatch["python_version"]["type"] == "string"
    # The state token is optional at the callable interface.
    token = document["on"]["workflow_call"]["secrets"]["state_token"]
    assert token.get("required") is False
    assert isinstance(token.get("description"), str) and "fine-grained" in token["description"]


@pytest.mark.parametrize("job_name", ["dry-run", "apply"])
def test_u07_tool_ref_is_validated_by_the_first_step(job_name: str) -> None:
    document = _load(WATCH)
    steps = _steps(document, job_name)
    first = steps[0]
    assert first.get("id") == "tool-ref", "tool_ref must be validated before anything runs"
    assert "uses" not in first, "the validation step must not run an action"
    assert "tool_ref" in first["name"].lower()
    env = first.get("env") or {}
    assert env.get("TOOL_REF") == "${{ inputs.tool_ref }}", "the input must reach the shell via env"
    script = first["run"]
    assert "${{" not in script
    # A full-match (not substring) check against ^[0-9a-f]{40}$ ...
    assert f"'{TOOL_SHA_PATTERN}'" in script
    assert "grep -Eq" in script
    # ... which genuinely rejects everything that is not a lowercase full SHA ...
    pattern = re.compile(TOOL_SHA_PATTERN)
    assert pattern.fullmatch("a" * 40)
    for rejected in ("main", "master", "latest", "v1.2.3", "HEAD", "a" * 39, "a" * 41, "A" * 40):
        assert pattern.fullmatch(rejected) is None, rejected
    # ... and fails the job when it does not match.
    assert "::error::" in script
    assert re.search(r"^\s*exit 1\s*$", script, re.MULTILINE)


def test_u07_every_third_party_action_is_pinned_to_a_full_sha() -> None:
    for path in (WATCH, SELF_TEST):
        document = _load(path)
        third_party: set[str] = set()
        for job_name, job in document["jobs"].items():
            for step in job.get("steps") or []:
                uses = step.get("uses")
                if not uses:
                    continue
                assert isinstance(uses, str), f"{path.name}:{job_name}: malformed uses"
                if uses.startswith("./"):
                    continue
                reference = uses.rsplit("@", 1)[-1] if "@" in uses else ""
                assert FULL_SHA.fullmatch(reference), (
                    f"{path.name}:{job_name}: {uses!r} is not pinned to a full commit SHA"
                )
                third_party.add(uses)
        if path is WATCH:
            assert third_party == {PINNED_CHECKOUT, PINNED_SETUP_PYTHON}
        else:
            assert third_party == set(), "the self-test must call the reusable workflow, not actions"
    text = WATCH.read_text(encoding="utf-8")
    for pin, comment in PIN_VERSION_COMMENTS.items():
        assert f"{pin} {comment}" in text, f"{pin} must carry the {comment} version comment"


def test_u07_no_artifact_upload_and_no_extra_actions() -> None:
    text = WATCH.read_text(encoding="utf-8")
    lowered = text.lower()
    # A public repository's artifacts are public, so the report is never uploaded.
    assert "upload-artifact" not in lowered
    assert "download-artifact" not in lowered
    assert "actions/cache" not in lowered
    assert "secrets: inherit" not in text


def test_u07_permissions_are_explicit_and_minimal() -> None:
    document = _load(WATCH)
    assert _normalised_permissions(document.get("permissions"), "watch.yml") == {"contents": "read"}
    jobs = document["jobs"]
    assert set(jobs) == {"dry-run", "apply"}
    dry = _normalised_permissions(jobs["dry-run"].get("permissions"), "watch.yml:dry-run")
    apply_ = _normalised_permissions(jobs["apply"].get("permissions"), "watch.yml:apply")
    assert dry == {"contents": "read"}
    assert apply_ == {"contents": "read", "issues": "write"}
    assert "issues" not in dry, "the dry-run job must not be able to write issues"
    text = WATCH.read_text(encoding="utf-8")
    assert "write-all" not in text and "read-all" not in text
    for scope in FORBIDDEN_PERMISSIONS:
        assert scope not in dry and scope not in apply_, f"watch.yml requests {scope}"
    # The self-test caller is equally explicit and minimal.
    self_test = _load(SELF_TEST)
    assert _normalised_permissions(self_test.get("permissions"), "self-test.yml") == {"contents": "read"}
    (job,) = self_test["jobs"].values()
    assert _normalised_permissions(job.get("permissions"), "self-test.yml:self-test") == {
        "contents": "read",
        "issues": "write",
    }
    caller = _load(CALLER_EXAMPLE)
    assert _normalised_permissions(caller.get("permissions"), "scheduler-caller.yml") == {"contents": "read"}
    (caller_job,) = caller["jobs"].values()
    assert _normalised_permissions(caller_job.get("permissions"), "scheduler-caller.yml:scan") == {
        "contents": "read",
        "issues": "write",
    }


@pytest.mark.parametrize("path", [WATCH, SELF_TEST, CALLER_EXAMPLE], ids=lambda path: path.name)
def test_u07_concurrency_serialises_scans(path: Path) -> None:
    document = _load(path)
    concurrency = document.get("concurrency")
    assert isinstance(concurrency, dict), f"{path.name} declares no concurrency"
    assert concurrency.get("group") == CONCURRENCY_GROUP
    assert concurrency.get("cancel-in-progress") is False


# --------------------------------------------------------------------------
# watch.yml: the token boundary
# --------------------------------------------------------------------------
def test_u07_state_token_reaches_only_the_ledger_steps() -> None:
    document = _load(WATCH)
    carriers: list[tuple[str, str]] = []
    for job_name, job in document["jobs"].items():
        assert "secrets.state_token" not in json.dumps(job.get("env")), (
            "a job-level env would hand the ledger token to checkout/setup-python/pip"
        )
        for step in job.get("steps") or []:
            blob = json.dumps(step)
            if "secrets.state_token" not in blob:
                continue
            assert "uses" not in step, "the state token must never reach an action"
            assert blob.count("secrets.state_token") == 1, "the secret is referenced more than once"
            env = step.get("env") or {}
            assert env.get("UPSTREAM_SYNC_STATE_TOKEN") == "${{ secrets.state_token }}"
            assert "secrets.state_token" not in (step.get("run") or ""), (
                "never interpolate it into a run block"
            )
            carriers.append((job_name, str(step.get("id"))))
    assert carriers == [("apply", "state-token-preflight"), ("apply", "scan")], carriers
    dry_env = _step(document, "dry-run", "scan").get("env") or {}
    assert "UPSTREAM_SYNC_STATE_TOKEN" not in dry_env, "a dry run needs no ledger token"
    text = WATCH.read_text(encoding="utf-8")
    assert "secrets: inherit" not in text


@pytest.mark.parametrize("path", [WATCH, SELF_TEST, CALLER_EXAMPLE], ids=lambda path: path.name)
def test_u07_jobs_and_steps_only_use_github_keys(path: Path) -> None:
    document = _load(path)
    for job_name, job in document["jobs"].items():
        allowed = CALLER_JOB_KEYS if "uses" in job else JOB_KEYS
        unknown = sorted(set(job) - allowed)
        assert not unknown, f"{path.name}:{job_name}: unknown job keys {unknown}"
        for step in job.get("steps") or []:
            unknown = sorted(set(step) - STEP_KEYS)
            assert not unknown, f"{path.name}:{job_name}:{step.get('name')}: unknown step keys {unknown}"
            assert "uses" in step or "run" in step, f"{path.name}:{job_name}: a step does nothing"


def test_u07_expressions_use_only_contexts_available_where_they_sit() -> None:
    """``jobs.<job_id>.if`` resolves `github`, `needs`, `vars` and `inputs` only."""
    document = _load(WATCH)
    assert document["jobs"]["dry-run"]["if"] == "inputs.mode == 'dry-run'"
    assert document["jobs"]["apply"]["if"] == "inputs.mode == 'apply'"
    for job_name, job in document["jobs"].items():
        condition = str(job.get("if") or "")
        assert condition, f"{job_name}: a scan job must select its mode"
        for context in UNAVAILABLE_IN_JOB_IF:
            assert not re.search(rf"\b{context}\b", condition), f"{job_name}.if uses {context}"
        for step in job.get("steps") or []:
            assert str(step.get("if") or "") in {"", "always()"}, f"{step.get('id')}: unexpected condition"


@pytest.mark.parametrize("job_name", ["dry-run", "apply"])
def test_u07_state_token_preflight_fails_closed(job_name: str) -> None:
    document = _load(WATCH)
    ids = [step.get("id") for step in _steps(document, job_name)]
    assert "state-token-preflight" in ids, "the fail-closed preflight step is missing"
    assert ids.index("state-token-preflight") < ids.index("scan"), "the preflight must run before the scan"
    preflight = _step(document, job_name, "state-token-preflight")
    script = preflight["run"]
    assert "${{" not in script
    # It reads state_mode from the *validated* configuration summary ...
    validate = _step(document, job_name, "validate-config")
    assert "validate --config" in validate["run"] and "--json" in validate["run"]
    assert "upstream-sync-config.json" in validate["run"]
    assert "upstream-sync-config.json" in script
    assert "state_mode" in script
    # ... applies no token rule to a dry run ...
    assert re.search(r"dry-run\)", script)
    assert re.search(r"exit 0", script)
    # ... and refuses an apply on remote state without the dedicated token.
    assert "${UPSTREAM_SYNC_STATE_TOKEN:-}" in script
    assert re.search(r"^\s*exit 1\s*$", script, re.MULTILINE)
    assert "::error::" in script
    lowered = script.lower()
    for instruction in ("state_token", "fine-grained", "contents: read and write", "auto apply", "secrets"):
        assert instruction in lowered, f"the fail-closed message must explain {instruction!r}"
    assert re.search(r"^\s*exit 2\s*$", script, re.MULTILINE), "an invalid mode is a usage error"


def test_u07_checkout_is_the_callers_repository() -> None:
    document = _load(WATCH)
    for job_name in ("dry-run", "apply"):
        checkout = next(
            (
                step
                for step in _steps(document, job_name)
                if str(step.get("uses", "")).startswith("actions/checkout@")
            ),
            None,
        )
        assert checkout is not None, f"{job_name}: no checkout step"
        assert checkout["uses"] == PINNED_CHECKOUT
        with_ = checkout.get("with") or {}
        assert "repository" not in with_, "never check out the tool repository instead of the caller"
        assert "token" not in with_
        assert with_.get("persist-credentials") is False, "the job token must not stay in .git/config"
    text = WATCH.read_text(encoding="utf-8")
    assert f"repository: {TOOL_REPOSITORY}" not in text


# --------------------------------------------------------------------------
# watch.yml: install, flags, summary, exit codes
# --------------------------------------------------------------------------
@pytest.mark.parametrize("job_name", ["dry-run", "apply"])
def test_u07_tool_is_installed_from_the_pinned_tool_ref(job_name: str) -> None:
    document = _load(WATCH)
    install = _step(document, job_name, "install")
    env = install.get("env") or {}
    assert env.get("TOOL_REF") == "${{ inputs.tool_ref }}"
    script = install["run"]
    assert "${{" not in script
    assert f"{TOOL_GIT_URL}${{TOOL_REF}}" in script, "the tool must be installed from the validated SHA"
    assert "pip install" in script
    assert script.count("github.com") == 1, "the tool is installed from one fixed host only"
    for drifting in ("@main", "@master", "@latest", "@HEAD", "@v1", "refs/heads/"):
        assert drifting not in script, f"a branch/tag/latest reference ({drifting}) must never be accepted"
    verify = _step(document, job_name, "contract-verify")
    assert "python -m upstream_sync contract verify" in verify["run"]
    assert "uses" not in verify


def test_u07_the_step_pipeline_is_the_documented_order() -> None:
    document = _load(WATCH)
    assert set(document["jobs"]) == {"dry-run", "apply"}
    for job_name in ("dry-run", "apply"):
        ids = [step.get("id") for step in _steps(document, job_name)]
        assert ids == EXPECTED_STEP_ORDER, f"{job_name}: {ids}"
        for step in _steps(document, job_name):
            if step.get("run"):
                assert step.get("shell") == "bash", f"{job_name}:{step.get('id')} must pin its shell"

    def without_token(step: dict[str, Any]) -> dict[str, Any]:
        copy = json.loads(json.dumps(step))
        env = copy.get("env") or {}
        env.pop("UPSTREAM_SYNC_STATE_TOKEN", None)
        if env:
            copy["env"] = env
        else:
            copy.pop("env", None)
        return copy

    # The apply job is the dry-run job plus the state token and `issues: write`; the
    # two must not drift apart.
    dry = [without_token(step) for step in _steps(document, "dry-run")]
    apply_ = [without_token(step) for step in _steps(document, "apply")]
    assert dry == apply_


@pytest.mark.parametrize("job_name", ["dry-run", "apply"])
def test_u07_scan_step_uses_the_real_flags_and_the_validated_mode(job_name: str) -> None:
    document = _load(WATCH)
    scan = _step(document, job_name, "scan")
    env = scan.get("env") or {}
    assert env.get("MODE") == "${{ inputs.mode }}"
    assert env.get("CONFIG_PATH") == "${{ inputs.config_path }}"
    script = scan["run"]
    assert "${{" not in script
    assert 'case "$MODE" in' in script and "dry-run|apply)" in script
    assert '"--$MODE"' in script
    assert "python -m upstream_sync scan" in script
    assert '--config "$CONFIG_PATH"' in script
    assert "--json" in script
    # The exit code is captured for the summary step instead of being swallowed.
    assert "upstream-sync-exit-code" in script
    assert 'echo "$code"' in script
    # ... and the step itself succeeds so the summary always runs.
    assert re.search(r"^\s*exit 0\s*$", script, re.MULTILINE)


@pytest.mark.parametrize("job_name", ["dry-run", "apply"])
def test_u07_summary_propagates_the_exit_code(job_name: str) -> None:
    document = _load(WATCH)
    steps = _steps(document, job_name)
    summary = _step(document, job_name, "summary")
    assert steps[-1].get("id") == "summary", "the summary must be the last step"
    assert summary.get("if") == "always()", "the summary must also run when an earlier step failed"
    env = summary.get("env") or {}
    assert env.get("VERBOSE") == "${{ inputs.verbose }}"
    assert env.get("MODE") == "${{ inputs.mode }}"
    script = summary["run"]
    assert "${{" not in script
    assert "upstream-sync-exit-code" in script
    assert re.search(r'^\s*exit "\$code"\s*$', script, re.MULTILINE), "the job result is the tool's exit code"
    for name in ("upstreams", "streams", "planned", "created", "adopted", "skipped", "blocked", "refused"):
        assert f'"{name}"' in script, f"the summary must print the {name} count"
    for meaning in (
        "ok",
        "usage or configuration problem",
        "contract violation",
        "network problem",
        "authentication or authorization problem",
        "state conflict",
        "policy refusal",
        "unexpected internal error",
    ):
        assert meaning in script, f"exit code {meaning!r} is not explained"
    assert "if verbose_flag:" in script
    assert "json.dumps(report" in script


def test_u07_summary_hides_upstream_names_unless_verbose(tmp_path: Path) -> None:
    """The non-verbose log is public; a private upstream's name must not appear in it."""
    document = _load(WATCH)
    script = _heredoc(_step(document, "apply", "summary")["run"])
    script_path = tmp_path / "summary.py"
    script_path.write_text(script, encoding="utf-8")
    report = {
        "report_version": "1.0.0",
        "command": "scan",
        "ok": True,
        "exit_code": 0,
        "mode": "dry-run",
        "repository": "Shawlaw/UpstreamSync",
        "state_mode": "remote",
        "state_source": "ledger",
        "in_actions": True,
        "upstreams": [
            {
                "id": "private-upstream",
                "repository": "secret-org/private-repo",
                "ref": "refs/heads/main",
                "status": "ok",
                "streams": [],
            }
        ],
        "summary": {
            "upstreams": 1,
            "streams": 1,
            "planned": 2,
            "created": 0,
            "adopted": 0,
            "skipped": 0,
            "blocked": 0,
            "refused": 0,
        },
    }
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    quiet = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "false"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "planned=2" in quiet.stdout
    assert "secret-org/private-repo" not in quiet.stdout
    assert "private-upstream" not in quiet.stdout
    verbose = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "true"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "secret-org/private-repo" in verbose.stdout
    assert "private-upstream" in verbose.stdout
    missing = subprocess.run(
        [sys.executable, str(script_path), str(tmp_path / "absent.json"), "true"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "no JSON scan report" in missing.stdout


@pytest.mark.parametrize("path", [WATCH, SELF_TEST, CALLER_EXAMPLE], ids=lambda path: path.name)
def test_u07_run_blocks_never_interpolate_expressions(path: Path) -> None:
    document = _load(path)
    checked = 0
    for job_name, job in document["jobs"].items():
        for step in job.get("steps") or []:
            script = step.get("run")
            if not script:
                continue
            checked += 1
            assert "${{" not in script, (
                f"{path.name}:{job_name}:{step.get('name')} interpolates an expression into a run: block"
            )
    if path is WATCH:
        # Every step of both scan jobs is a shell step except the two pinned actions.
        expected = 2 * (len(EXPECTED_STEP_ORDER) - len(ACTION_STEP_IDS))
        assert checked == expected


# --------------------------------------------------------------------------
# self-test.yml
# --------------------------------------------------------------------------
def test_u07_self_test_is_manual_only() -> None:
    document = _load(SELF_TEST)
    assert set(document["on"]) == {"workflow_dispatch"}
    assert "cron:" not in SELF_TEST.read_text(encoding="utf-8")


def test_u07_self_test_calls_the_reusable_workflow() -> None:
    document = _load(SELF_TEST)
    jobs = document["jobs"]
    assert list(jobs) == ["self-test"]
    job = jobs["self-test"]
    assert job.get("uses") == CALLER_WORKFLOW_PATH
    assert (WORKFLOW_DIR / "watch.yml").is_file()
    # GitHub forbids runs-on/steps on a reusable-workflow caller job.
    assert "runs-on" not in job and "steps" not in job
    with_ = job.get("with") or {}
    assert with_.get("config_path") == "examples/self-test.toml"
    assert with_.get("mode") == "${{ inputs.mode }}"
    assert with_.get("tool_ref") == "${{ inputs.tool_ref }}"
    assert with_.get("verbose") == "${{ inputs.verbose }}"
    # Local state needs no ledger token, so the self-test passes none.
    assert not (job.get("secrets") or {})
    inputs = document["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"mode", "tool_ref", "verbose"}
    assert inputs["mode"]["type"] == "choice"
    assert inputs["mode"]["default"] == "dry-run"
    assert set(inputs["mode"]["options"]) == {"dry-run", "apply"}
    assert inputs["tool_ref"]["required"] is True
    assert "default" not in inputs["tool_ref"]
    assert inputs["verbose"]["type"] == "boolean"
    assert inputs["verbose"]["default"] is False


def test_u07_the_generic_workflow_lint_allows_a_reusable_workflow_caller(tmp_path: Path) -> None:
    lint = _generic_lint_module()
    caller = _write_workflow(
        tmp_path / "caller.yml",
        {
            "on": "workflow_dispatch",
            "jobs": {"scan": {"uses": CALLER_WORKFLOW_PATH, "permissions": {"contents": "read"}}},
        },
    )
    lint.test_every_job_declares_runner_and_steps(caller)


@pytest.mark.parametrize(
    "extra", [{"runs-on": "ubuntu-latest"}, {"steps": [{"run": "true"}]}], ids=["runs-on", "steps"]
)
def test_u07_the_generic_workflow_lint_rejects_a_caller_job_with_runner_or_steps(
    tmp_path: Path, extra: dict[str, Any]
) -> None:
    """The relaxed lint must still reject a caller job that pretends to be a normal job."""
    lint = _generic_lint_module()
    job = {"uses": CALLER_WORKFLOW_PATH, **extra}
    path = _write_workflow(tmp_path / "bad.yml", {"on": "workflow_dispatch", "jobs": {"scan": job}})
    with pytest.raises(AssertionError):
        lint.test_every_job_declares_runner_and_steps(path)


@pytest.mark.parametrize(
    "job", [{"runs-on": "ubuntu-latest"}, {"steps": [{"run": "true"}]}], ids=["no-steps", "no-runs-on"]
)
def test_u07_the_generic_workflow_lint_still_requires_runner_and_steps(
    tmp_path: Path, job: dict[str, Any]
) -> None:
    lint = _generic_lint_module()
    path = _write_workflow(tmp_path / "normal.yml", {"on": "workflow_dispatch", "jobs": {"scan": job}})
    with pytest.raises(AssertionError):
        lint.test_every_job_declares_runner_and_steps(path)


# --------------------------------------------------------------------------
# examples/self-test.toml
# --------------------------------------------------------------------------
def test_u07_self_test_config_is_valid_and_minimal() -> None:
    from upstream_sync.config import load_config

    config = load_config(SELF_TEST_CONFIG)
    assert config.repository == TOOL_REPOSITORY
    assert config.scan_owner == "cloud"
    assert config.execution_owner == "disabled"
    assert config.state_mode == "local"
    assert len(config.upstreams) == 1
    upstream = config.upstreams[0]
    assert upstream.repository == "AlexxIT/go2rtc"
    assert upstream.ref == "default"
    assert upstream.track == ("commits",)
    assert upstream.baseline == "head"
    text = SELF_TEST_CONFIG.read_text(encoding="utf-8")
    assert "security" not in text, "the self-test tracks no advisory stream"


# --------------------------------------------------------------------------
# examples/workflows/scheduler-caller.yml
# --------------------------------------------------------------------------
def test_u07_caller_example_schedule_and_cron() -> None:
    document = _load(CALLER_EXAMPLE)
    triggers = document["on"]
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    entries = triggers["schedule"]
    assert isinstance(entries, list) and len(entries) == 1
    assert entries[0].get("cron") == "17 */6 * * *"


def test_u07_caller_example_pins_a_marked_placeholder() -> None:
    document = _load(CALLER_EXAMPLE)
    jobs = document["jobs"]
    assert len(jobs) == 1
    (job,) = jobs.values()
    uses = job.get("uses") or ""
    prefix = f"{TOOL_REPOSITORY}/.github/workflows/watch.yml@"
    assert uses.startswith(prefix), uses
    reference = uses[len(prefix) :]
    assert FULL_SHA.fullmatch(reference), "the example must show the shape of a full SHA"
    assert reference == "0" * 40, "the example must use an obvious placeholder, never a real SHA"
    line = next(
        line for line in CALLER_EXAMPLE.read_text(encoding="utf-8").splitlines() if "watch.yml@" in line
    )
    assert re.search(r"#.*PLACEHOLDER", line, re.IGNORECASE), line
    text = CALLER_EXAMPLE.read_text(encoding="utf-8")
    assert "full 40-character commit SHA" in text
    with_ = job.get("with") or {}
    assert isinstance(with_.get("tool_ref"), str)
    assert with_["tool_ref"] == "0" * 40
    assert with_.get("config_path") == "upstream-sync.toml"
    assert with_.get("mode") in {"dry-run", "apply"}
    assert with_.get("verbose") is False
    # The ledger token is documented but not enabled: the example defaults to a
    # caller that must opt in.
    assert "state_token" in text


def test_u07_caller_example_documents_forks_deactivation_and_catch_up() -> None:
    lowered = CALLER_EXAMPLE.read_text(encoding="utf-8").lower()
    assert "fork" in lowered
    assert re.search(r"60[ -]day", lowered)
    assert "inactiv" in lowered
    assert "catch" in lowered
    assert "cursor" in lowered
    assert "default branch" in lowered
    assert "enable" in lowered


# --------------------------------------------------------------------------
# docs/workflow.md
# --------------------------------------------------------------------------
def test_u07_workflow_docs_cover_the_operating_rules() -> None:
    text = DOCS.read_text(encoding="utf-8")
    lowered = text.lower()
    for needle in (
        "config_path",
        "tool_ref",
        "python_version",
        "verbose",
        "state_token",
        "upstream_sync_state_token",
        "fine-grained",
        "contents: read",
        "issues: write",
        "upstream-state",
        "state_mode",
        "dry-run",
        "17 */6 * * *",
        "fork",
        "60-day",
        "catch-up",
        "rebaseline-required",
        "next_action",
        "--baseline",
        "--pin-head",
        "isolated target repository",
    ):
        assert needle.lower() in lowered, f"docs/workflow.md does not mention {needle!r}"
    for code in ("0", "2", "3", "4", "5", "6", "7", "8"):
        assert f"| {code} |" in text, f"docs/workflow.md has no exit-code row for {code}"


# --------------------------------------------------------------------------
# secret hygiene
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", [WATCH, SELF_TEST, CALLER_EXAMPLE], ids=lambda path: path.name)
def test_u07_secrets_are_never_echoed(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    lowered = text.lower()
    for pattern in ("printenv", "set -x", "set -ex", "::add-mask::", "env |"):
        assert pattern not in lowered, f"{path.name} contains {pattern!r}"
    for line in text.splitlines():
        if "UPSTREAM_SYNC_STATE_TOKEN" in line:
            assert "echo" not in line.lower(), f"{path.name}: the state token must never be printed"
    # The CLI must never be switched into a debug/verbose environment mode by the workflow.
    assert "UPSTREAM_SYNC_VERBOSE" not in text
    assert "UPSTREAM_SYNC_DEBUG" not in text

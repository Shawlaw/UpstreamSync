"""Contract checks for the U07 GitHub Actions artifacts.

The reusable workflow, the sandbox self-test, the documented caller example and the
sandbox configuration are security surface, not prose: a future edit could unpin an
action, grant an over-broad permission, drop the fail-closed state-token preflight,
accept a branch as ``tool_ref`` or stop handing the job token to the CLI without any
*other* test noticing.  Every rule the brief states for those files is an executable
check here.

Two kinds of check:

* structural — the YAML is parsed and the shapes are pinned (triggers, inputs,
  permissions, pins, env placement, step order, docs);
* behavioural — the real ``run:`` scripts are extracted and **executed** under a
  POSIX ``bash`` with stubbed inputs, because a substring grep cannot tell a working
  fail-closed preflight from an inverted one.  Tests that need ``bash`` skip with an
  explicit reason when no POSIX shell is available; GitHub's ubuntu and windows
  runners and the developer machine this was written on all have one.

Mutation evidence (each change was applied to the artifacts by hand, the named test
failed, then the file was restored byte-for-byte; the transcript is in the commit
message).  The twelve semantic inversions a pure-grep suite let through:

* inverted preflight (proceed when the token is present, fail when it is not):
  ``test_u07_state_token_preflight_executes``
* inverted ``tool_ref`` check (branch accepted, SHA rejected):
  ``test_u07_tool_ref_validation_executes``
* scan step swallowing the tool's exit code:
  ``test_u07_scan_wrapper_records_the_tool_exit_code``
* summary turning exit code 6 into 0:
  ``test_u07_summary_executes_the_recorded_exit_code``
* scan step re-exporting the state token via ``$GITHUB_ENV``/``printf``:
  ``test_u07_scan_wrapper_never_leaks_the_state_token``
* fail-closed branch made unreachable (``&& false``):
  ``test_u07_state_token_preflight_executes``
* ``dry-run`` mapped to ``--apply``:
  ``test_u07_scan_wrapper_maps_mode_to_the_cli_flag``
* install step overriding ``TOOL_REF=main`` (env or literal):
  ``test_u07_install_step_takes_its_ref_from_the_validated_input`` and
  ``test_u07_install_step_uses_the_validated_tool_ref_only``
* state token written into the stderr file the next lines print:
  ``test_u07_scan_wrapper_never_leaks_the_state_token``
* scan step marked ``if: always()`` so it runs after a failed preflight:
  ``test_u07_only_the_summary_step_is_unconditional``
* workflow-level ``env`` carrying a secret:
  ``test_u07_state_token_reaches_only_the_ledger_steps`` and
  ``test_u07_job_token_reaches_only_the_scan_steps``
* unknown ``state_mode`` treated as ``local``:
  ``test_u07_state_token_preflight_executes`` (the ``weird``/``missing`` rows)

The repair-round lows are mutation-proven the same way:

* ``GITHUB_TOKEN`` removed from the scan steps:
  ``test_u07_job_token_reaches_only_the_scan_steps`` and
  ``test_u07_scan_step_hands_the_job_token_to_the_cli``
* ``needs:`` dropped from the scan jobs:
  ``test_u07_the_job_graph_fails_closed_before_any_scan``
* input validation accepting an unknown ``mode``:
  ``test_u07_input_validation_job_executes``
* line-based ``tool_ref`` check (multi-line value accepted):
  ``test_u07_tool_ref_validation_executes``
* whitespace-only token passing the preflight:
  ``test_u07_state_token_preflight_executes``
* validate step teeing the configuration into the log:
  ``test_u07_validate_step_keeps_the_configuration_out_of_the_log``

The confirmation-round lows are mutation-proven the same way:

* summary printing zero counts for a CLI error envelope instead of the reason:
  ``test_u07_summary_reports_the_cli_error_envelope``
* the behavioural job-token test injecting the token itself rather than reading the
  step's declaration (so removing ``GITHUB_TOKEN`` failed only the structural test):
  ``test_u07_scan_step_hands_the_job_token_to_the_cli``
* a caller snippet in the docs using the environment-variable name as the secret:
  ``test_u07_workflow_docs_cover_the_operating_rules``
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from functools import lru_cache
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
VALID_TOOL_REF = "c3e645bcd0589a78684b1a1aa4e961ec21408b50"

#: The pins the repository already uses in ``ci.yml`` (``AGENTS.md`` / ``docs/security.md``).
PINNED_CHECKOUT = "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683"
PINNED_SETUP_PYTHON = "actions/setup-python@42375524e23c412d93fb67b49958b491fce71c38"
PIN_VERSION_COMMENTS = {PINNED_CHECKOUT: "# v4.2.2", PINNED_SETUP_PYTHON: "# v5.4.0"}

TOOL_REPOSITORY = "Shawlaw/UpstreamSync"
TOOL_GIT_URL = f"git+https://github.com/{TOOL_REPOSITORY}@"
#: Concurrency groups. The reusable workflow owns a distinct, hard-baked name; every
#: caller serialises itself with its own. Sharing a name makes GitHub cancel the run as
#: a top-level/called-workflow concurrency deadlock before any job record exists.
WATCH_CONCURRENCY_GROUP = "upstream-sync-watch-${{ github.repository }}"
CALLER_CONCURRENCY_GROUP = "upstream-sync-${{ github.repository }}"
SAMPLE_REPOSITORY = "octo-org/octo-repo"
EXPECTED_CONCURRENCY = {
    WATCH: WATCH_CONCURRENCY_GROUP,
    SELF_TEST: CALLER_CONCURRENCY_GROUP,
    CALLER_EXAMPLE: CALLER_CONCURRENCY_GROUP,
}
CALLER_WORKFLOW_PATH = "./.github/workflows/watch.yml"

#: The jobs the workflow must have, and the steps each must run in order.
VALIDATION_JOB = "validate-inputs"
SCAN_JOBS = ("dry-run", "apply")
EXPECTED_JOB_ORDER = [VALIDATION_JOB, *SCAN_JOBS]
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
UNAVAILABLE_IN_JOB_IF = ("secrets", "env", "matrix", "steps", "strategy", "job", "runner")

#: Permissions a scan workflow must never request (``docs/security.md``).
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

#: Token-shaped values are never real; they only prove the value never escapes.
DUMMY_JOB_TOKEN = "dummy-job-token-never-real"
DUMMY_STATE_TOKEN = "dummy-state-token-never-real"


# --------------------------------------------------------------------------
# parsed-document helpers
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
# execution helpers: run the real step scripts under a POSIX bash
# --------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _bash() -> str:
    """The POSIX bash to execute step scripts with, or ``""`` when there is none.

    ``shutil.which("bash")`` alone is not enough on Windows: ``C:\\Windows\\System32\\
    bash.exe`` is the WSL launcher, not a POSIX shell, so candidates are probed.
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
    return ""  # pragma: no cover - exercised only on shell-less machines


def _require_bash() -> str:
    bash = _bash()
    if not bash:  # pragma: no cover - only on a machine without POSIX bash
        pytest.skip(
            "no POSIX bash on this machine; GitHub's ubuntu/windows runners and the "
            "developer worktree have one, so the executed checks run in CI"
        )
    return bash


def _bash_env(tmp_path: Path, *, stub_bin: Path | None = None, **extra: str) -> dict[str, str]:
    """A runner-like environment: no inherited tokens, ``RUNNER_TEMP`` set."""
    env = dict(os.environ)
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "UPSTREAM_SYNC_STATE_TOKEN",
        "GITHUB_ENV",
        "GITHUB_PATH",
        "GITHUB_ACTIONS",
        "UPSTREAM_SYNC_VERBOSE",
        "UPSTREAM_SYNC_DEBUG",
    ):
        env.pop(name, None)
    entries = [str(stub_bin)] if stub_bin is not None else []
    entries.append(str(Path(sys.executable).parent))
    entries.append(env.get("PATH", ""))
    env["PATH"] = os.pathsep.join(entry for entry in entries if entry)
    env["RUNNER_TEMP"] = tmp_path.as_posix()
    env.update(extra)
    return env


def _bash_run(
    script: str, env: dict[str, str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_require_bash(), "-c", script],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def _stub_python(tmp_path: Path, *, body: str | None = None) -> tuple[Path, Path]:
    """Create a ``python`` on PATH that records its argv and prints what it is told.

    Returns ``(bin_dir, argv_file)``.  The stub is a POSIX script with a shebang, which
    Git Bash executes like ``python`` because it sits first on ``PATH``.
    """
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    argv_file = tmp_path / "argv.txt"
    script = bin_dir / "python"
    default_body = (
        'printf \'%s\\n\' "$@" >> "$U07_ARGV_FILE"\n'
        "printf '%s' \"${U07_STUB_STDOUT:-}\"\n"
        "printf '%s' \"${U07_STUB_STDERR:-}\" >&2\n"
        'exit "${U07_STUB_EXIT:-0}"\n'
    )
    script.write_text(
        "#!/usr/bin/env bash\n" + (default_body if body is None else body),
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)
    return bin_dir, argv_file


def _run_step(
    job_name: str,
    step_id: str,
    tmp_path: Path,
    *,
    stub: tuple[Path, Path] | None = None,
    **env: str,
) -> subprocess.CompletedProcess[str]:
    document = _load(WATCH)
    script = _step(document, job_name, step_id)["run"]
    env_extra = dict(env)
    stub_bin = None
    if stub is not None:
        stub_bin, argv_file = stub
        env_extra.setdefault("U07_ARGV_FILE", argv_file.as_posix())
    return _bash_run(script, _bash_env(tmp_path, stub_bin=stub_bin, **env_extra))


def _write_config_summary(tmp_path: Path, summary: dict[str, Any] | None) -> Path:
    path = tmp_path / "upstream-sync-config.json"
    if summary is not None:
        path.write_text(json.dumps(summary), encoding="utf-8")
    return path


def _exit_code_file(tmp_path: Path) -> str:
    path = tmp_path / "upstream-sync-exit-code"
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


# --------------------------------------------------------------------------
# watch.yml: triggers, inputs, job graph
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
    # validation job (and the scan job) must treat anything else as a failure.
    assert dispatch["mode"]["type"] == "choice"
    assert set(dispatch["mode"]["options"]) == {"dry-run", "apply"}
    assert call["mode"]["type"] == "string"
    assert call["tool_ref"]["type"] == "string"
    assert call["verbose"]["type"] == "boolean" and dispatch["verbose"]["type"] == "boolean"
    assert dispatch["config_path"]["type"] == "string"
    assert dispatch["python_version"]["type"] == "string"
    token = document["on"]["workflow_call"]["secrets"]["state_token"]
    assert token.get("required") is False
    assert isinstance(token.get("description"), str) and "fine-grained" in token["description"]


def test_u07_the_job_graph_fails_closed_before_any_scan() -> None:
    document = _load(WATCH)
    jobs = document["jobs"]
    assert list(jobs) == EXPECTED_JOB_ORDER
    # The validation job always runs (no `if:`), so an unknown mode cannot skip it.
    assert "if" not in jobs[VALIDATION_JOB]
    assert [step.get("id") for step in _steps(document, VALIDATION_JOB)] == ["validate-inputs"]
    for job_name in SCAN_JOBS:
        assert jobs[job_name].get("needs") == VALIDATION_JOB, (
            f"{job_name} must depend on {VALIDATION_JOB}: a failed input check must fail the "
            "run instead of skipping both scan jobs"
        )
    assert jobs["dry-run"].get("if") == "inputs.mode == 'dry-run'"
    assert jobs["apply"].get("if") == "inputs.mode == 'apply'"


def test_u07_the_step_pipeline_is_the_documented_order() -> None:
    document = _load(WATCH)
    for job_name in SCAN_JOBS:
        ids = [step.get("id") for step in _steps(document, job_name)]
        assert ids == EXPECTED_STEP_ORDER, f"{job_name}: {ids}"
        for step in _steps(document, job_name):
            if step.get("run"):
                assert step.get("shell") == "bash", f"{job_name}:{step.get('id')} must pin its shell"

    def without_tokens(step: dict[str, Any]) -> dict[str, Any]:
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
    dry = [without_tokens(step) for step in _steps(document, "dry-run")]
    apply_ = [without_tokens(step) for step in _steps(document, "apply")]
    assert dry == apply_


def test_u07_only_the_summary_step_is_unconditional() -> None:
    document = _load(WATCH)
    # `if: always()` anywhere else (e.g. on the scan or the preflight) would run a
    # step after its own guard failed.
    for job_name in SCAN_JOBS:
        for step in _steps(document, job_name):
            condition = str(step.get("if") or "")
            expected = "always()" if step.get("id") == "summary" else ""
            assert condition == expected, f"{job_name}:{step.get('id')} has if={condition!r}"
    for job_name in SCAN_JOBS:
        for context in UNAVAILABLE_IN_JOB_IF:
            assert not re.search(rf"\b{context}\b", str(document["jobs"][job_name].get("if") or ""))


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
    assert "upload-artifact" not in lowered
    assert "download-artifact" not in lowered
    assert "actions/cache" not in lowered
    assert "secrets: inherit" not in text


def test_u07_permissions_are_explicit_and_minimal() -> None:
    document = _load(WATCH)
    assert _normalised_permissions(document.get("permissions"), "watch.yml") == {"contents": "read"}
    jobs = document["jobs"]
    assert _normalised_permissions(jobs[VALIDATION_JOB].get("permissions"), "watch.yml:validate") == {}
    dry = _normalised_permissions(jobs["dry-run"].get("permissions"), "watch.yml:dry-run")
    apply_ = _normalised_permissions(jobs["apply"].get("permissions"), "watch.yml:apply")
    assert dry == {"contents": "read"}
    assert apply_ == {"contents": "read", "issues": "write"}
    assert "issues" not in dry, "the dry-run job must not be able to write issues"
    text = WATCH.read_text(encoding="utf-8")
    assert "write-all" not in text and "read-all" not in text
    for scope in FORBIDDEN_PERMISSIONS:
        assert scope not in dry and scope not in apply_, f"watch.yml requests {scope}"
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
    assert concurrency.get("group") == EXPECTED_CONCURRENCY[path]
    assert concurrency.get("cancel-in-progress") is False


def _concurrency_group(path: Path) -> str:
    concurrency = _load(path).get("concurrency")
    assert isinstance(concurrency, dict), f"{path.name} declares no concurrency"
    group = concurrency.get("group")
    assert isinstance(group, str) and group, f"{path.name} has no concurrency group"
    return group


def _render_group(group: str) -> str:
    """Render a group for a sample repository; no expression may remain."""
    rendered = group.replace("${{ github.repository }}", SAMPLE_REPOSITORY)
    assert "${{" not in rendered, f"unexpected expression in the concurrency group: {group!r}"
    return rendered


def test_u07_the_called_workflow_never_shares_a_concurrency_group_with_a_caller() -> None:
    """A caller and the reusable workflow it calls must declare different groups.

    GitHub cancels a run that holds a group at workflow level and then calls a reusable
    workflow declaring the same group ("Canceling since a deadlock was detected ... between
    a top level workflow and a called workflow"), before any job record is created.  The
    existing check only proved a group exists; this one proves the names cannot collide.
    """
    watch_group = _concurrency_group(WATCH)
    watch_rendered = _render_group(watch_group)
    assert watch_rendered == f"upstream-sync-watch-{SAMPLE_REPOSITORY}"
    assert "github.workflow" not in watch_group, (
        "inside a called workflow ${{ github.workflow }} is the CALLER's name, which would "
        "recreate the collision"
    )
    callers = {SELF_TEST: "self-test.yml", CALLER_EXAMPLE: "scheduler-caller.yml"}
    for path, label in callers.items():
        caller_group = _concurrency_group(path)
        assert "github.workflow" not in caller_group, label
        assert "watch" not in caller_group, (
            f"{label} reuses a name from the called workflow's namespace ({caller_group!r})"
        )
        caller_rendered = _render_group(caller_group)
        assert caller_rendered == f"upstream-sync-{SAMPLE_REPOSITORY}"
        assert caller_rendered != watch_rendered, (
            f"{label} declares the called workflow's concurrency group {watch_rendered!r}; "
            "GitHub cancels that run as a top-level/called-workflow deadlock before any job exists"
        )
    # ... and every declaration keeps the queue-don't-cancel behaviour.
    for path in (WATCH, SELF_TEST, CALLER_EXAMPLE):
        concurrency = _load(path).get("concurrency")
        assert isinstance(concurrency, dict)
        assert concurrency.get("cancel-in-progress") is False, path.name


@pytest.mark.parametrize("path", [SELF_TEST, CALLER_EXAMPLE], ids=lambda path: path.name)
def test_u07_callers_document_why_their_group_differs(path: Path) -> None:
    lowered = path.read_text(encoding="utf-8").lower()
    assert "upstream-sync-watch-" in lowered, f"{path.name} does not name the reserved group"
    assert "deadlock" in lowered, f"{path.name} does not explain the cancellation"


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
        # Every step of both scan jobs plus the single input-validation step.
        expected = 2 * (len(EXPECTED_STEP_ORDER) - len(ACTION_STEP_IDS)) + 1
        assert checked == expected


# --------------------------------------------------------------------------
# watch.yml: the two token boundaries (structural)
# --------------------------------------------------------------------------
def test_u07_job_token_reaches_only_the_scan_steps() -> None:
    document = _load(WATCH)
    carriers: list[tuple[str, str]] = []
    assert "secrets.GITHUB_TOKEN" not in json.dumps(document.get("env") or {}), (
        "a workflow-level env would hand the job token to actions/checkout, setup-python and pip"
    )
    for job_name, job in document["jobs"].items():
        assert "secrets.GITHUB_TOKEN" not in json.dumps(job.get("env") or {}), job_name
        for step in job.get("steps") or []:
            blob = json.dumps(step)
            if "secrets.GITHUB_TOKEN" not in blob:
                continue
            assert "uses" not in step, "the job token must not be handed to an action explicitly"
            assert blob.count("secrets.GITHUB_TOKEN") == 1
            env = step.get("env") or {}
            assert env.get("GITHUB_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"
            assert "secrets.GITHUB_TOKEN" not in (step.get("run") or "")
            carriers.append((job_name, str(step.get("id"))))
    assert carriers == [("dry-run", "scan"), ("apply", "scan")], carriers
    # The pinned actions keep their own implicit token use; nothing else does.
    for job_name in SCAN_JOBS:
        for step in _steps(document, job_name):
            assert "GITHUB_TOKEN" not in (step.get("with") or {}), f"{job_name}:{step.get('id')}"


def test_u07_state_token_reaches_only_the_ledger_steps() -> None:
    document = _load(WATCH)
    assert "secrets.state_token" not in json.dumps(document.get("env") or {}), (
        "a workflow-level env would hand the ledger token to every step"
    )
    carriers: list[tuple[str, str]] = []
    for job_name, job in document["jobs"].items():
        assert "secrets.state_token" not in json.dumps(job.get("env") or {}), job_name
        for step in job.get("steps") or []:
            blob = json.dumps(step)
            if "secrets.state_token" not in blob:
                continue
            assert "uses" not in step, "the state token must never reach an action"
            assert blob.count("secrets.state_token") == 1, "the secret is referenced more than once"
            env = step.get("env") or {}
            assert env.get("UPSTREAM_SYNC_STATE_TOKEN") == "${{ secrets.state_token }}"
            assert "secrets.state_token" not in (step.get("run") or "")
            carriers.append((job_name, str(step.get("id"))))
    assert carriers == [("apply", "state-token-preflight"), ("apply", "scan")], carriers
    assert "UPSTREAM_SYNC_STATE_TOKEN" not in (_step(document, "dry-run", "scan").get("env") or {})
    assert "secrets: inherit" not in WATCH.read_text(encoding="utf-8")


def test_u07_install_step_takes_its_ref_from_the_validated_input() -> None:
    document = _load(WATCH)
    for job_name in SCAN_JOBS:
        install = _step(document, job_name, "install")
        assert (install.get("env") or {}).get("TOOL_REF") == "${{ inputs.tool_ref }}", (
            f"{job_name}: the install step must take tool_ref from the validated input"
        )
        script = install["run"]
        assert "${{" not in script
        assert f"{TOOL_GIT_URL}${{TOOL_REF}}" in script
        assert "pip install" in script
        assert script.count("github.com") == 1, "the tool is installed from one fixed host only"
        for drifting in ("@main", "@master", "@latest", "@HEAD", "@v1", "refs/heads/"):
            assert drifting not in script, f"a branch/tag/latest reference ({drifting}) must never appear"
        # ... and the run line carries no literal commit SHA either.
        assert not re.search(r"@[0-9a-f]{40}\b", script), "the ref must come from TOOL_REF, not a literal"


def test_u07_validate_step_keeps_the_configuration_out_of_the_log() -> None:
    document = _load(WATCH)
    for job_name in SCAN_JOBS:
        validate = _step(document, job_name, "validate-config")
        script = validate["run"]
        assert "${{" not in script
        assert 'config_file="$RUNNER_TEMP/upstream-sync-config.json"' in script, (
            "the validated configuration must be written to a file and never echoed"
        )
        assert '> "$config_file"' in script
        assert "| tee" not in script
        assert "cat " not in script, "the configuration is never printed by this step"
        assert "configuration validated" in script
        # The preflight reads exactly that file.
        preflight = _step(document, job_name, "state-token-preflight")["run"]
        assert "upstream-sync-config.json" in preflight


# --------------------------------------------------------------------------
# watch.yml: executed behaviour
# --------------------------------------------------------------------------
TOOL_REF_CASES = [
    (VALID_TOOL_REF, 0),
    ("a" * 40, 0),
    ("main", 1),
    ("master", 1),
    ("latest", 1),
    ("v1.2.3", 1),
    ("a" * 39, 1),
    ("a" * 41, 1),
    ("A" * 40, 1),
    (" " + "a" * 40, 1),
    ("a" * 40 + " ", 1),
    (f"{VALID_TOOL_REF}\nmain", 1),
    (f"main\n{VALID_TOOL_REF}", 1),
    ("--branch main", 1),
    ("", 1),
]


@pytest.mark.parametrize(("tool_ref", "expected"), TOOL_REF_CASES, ids=lambda case: repr(case)[:42])
def test_u07_tool_ref_validation_executes(tool_ref: str, expected: int, tmp_path: Path) -> None:
    """The real step script, not its text: a branch name must fail the step."""
    result = _run_step("dry-run", "tool-ref", tmp_path, TOOL_REF=tool_ref)
    assert result.returncode == expected, result.stdout + result.stderr
    if expected:
        assert "::error::" in result.stdout


def test_u07_input_validation_job_executes(tmp_path: Path) -> None:
    """An unknown mode must fail the gating job instead of skipping both scans."""
    for mode in ("dry-run", "apply"):
        result = _run_step(VALIDATION_JOB, "validate-inputs", tmp_path, MODE=mode, TOOL_REF=VALID_TOOL_REF)
        assert result.returncode == 0, (mode, result.stdout + result.stderr)
    for mode in ("Apply", "dryrun", "APPLY", "dry-run ", " apply", "", "none", "apply\n", "dry-run\napply"):
        result = _run_step(VALIDATION_JOB, "validate-inputs", tmp_path, MODE=mode, TOOL_REF=VALID_TOOL_REF)
        assert result.returncode == 2, (mode, result.stdout + result.stderr)
        assert "::error::" in result.stdout
    # A malformed tool_ref is refused even when the mode is valid.
    result = _run_step(VALIDATION_JOB, "validate-inputs", tmp_path, MODE="dry-run", TOOL_REF="main")
    assert result.returncode == 1
    assert "::error::" in result.stdout
    # The mode is checked first, so a bad mode wins over a bad tool_ref.
    result = _run_step(VALIDATION_JOB, "validate-inputs", tmp_path, MODE="nope", TOOL_REF="main")
    assert result.returncode == 2


PREFLIGHT_CASES = [
    # (job, mode, state_mode, token, expected exit)
    ("dry-run", "dry-run", "local", None, 0),
    ("dry-run", "dry-run", "remote", None, 0),
    ("apply", "dry-run", "remote", None, 0),
    ("dry-run", "apply", "local", None, 0),
    ("apply", "apply", "local", None, 0),
    ("apply", "apply", "remote", None, 1),
    ("apply", "apply", "remote", DUMMY_STATE_TOKEN, 0),
    ("apply", "apply", "remote", "   ", 1),
    ("apply", "apply", "remote", "\t \n ", 1),
    ("apply", "apply", "remote", f" {DUMMY_STATE_TOKEN} ", 0),
    ("apply", "apply", "weird", None, 2),
    ("apply", "apply", "weird", DUMMY_STATE_TOKEN, 2),
    ("dry-run", "apply", "weird", None, 2),
    ("apply", "Apply", "remote", DUMMY_STATE_TOKEN, 2),
    ("apply", "apply", "missing", None, 2),
]


@pytest.mark.parametrize(
    ("job_name", "mode", "state_mode", "token", "expected"),
    PREFLIGHT_CASES,
    ids=lambda case: repr(case)[:48],
)
def test_u07_state_token_preflight_executes(
    job_name: str,
    mode: str,
    state_mode: str | None,
    token: str | None,
    expected: int,
    tmp_path: Path,
) -> None:
    """The fail-closed table: only apply + remote + a blank token is refused."""
    summary: dict[str, Any] | None
    if state_mode == "missing":
        summary = {"repository": "Owner/Target"}
    elif state_mode is None:
        summary = None
    else:
        summary = {"state_mode": state_mode}
    if summary is not None:
        _write_config_summary(tmp_path, summary)
    env: dict[str, str] = {"MODE": mode}
    if token is not None:
        env["UPSTREAM_SYNC_STATE_TOKEN"] = token
    result = _run_step(job_name, "state-token-preflight", tmp_path, **env)
    if state_mode is None and mode != "dry-run":
        # No validated configuration at all: the step must fail closed, whatever the code.
        assert result.returncode != 0, result.stdout + result.stderr
        return
    assert result.returncode == expected, result.stdout + result.stderr
    if expected == 1:
        message = (result.stdout + result.stderr).lower()
        for instruction in ("state_token", "fine-grained", "contents: read and write", "auto apply"):
            assert instruction in message, instruction
    if token and token.strip():
        assert token.strip() not in (result.stdout + result.stderr)


def test_u07_preflight_never_exports_or_prints_the_token(tmp_path: Path) -> None:
    _write_config_summary(tmp_path, {"state_mode": "remote"})
    github_env = tmp_path / "github-env"
    result = _run_step(
        "apply",
        "state-token-preflight",
        tmp_path,
        MODE="apply",
        UPSTREAM_SYNC_STATE_TOKEN=DUMMY_STATE_TOKEN,
        GITHUB_ENV=github_env.as_posix(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert DUMMY_STATE_TOKEN not in (result.stdout + result.stderr)
    assert not github_env.is_file() or DUMMY_STATE_TOKEN not in github_env.read_text(encoding="utf-8")
    assert "never printed" in result.stdout


@pytest.mark.parametrize("tool_exit", [0, 3, 6])
def test_u07_scan_wrapper_records_the_tool_exit_code(tool_exit: int, tmp_path: Path) -> None:
    stub = _stub_python(tmp_path)
    bin_dir, _argv = stub
    del bin_dir
    result = _run_step(
        "dry-run",
        "scan",
        tmp_path,
        stub=stub,
        MODE="dry-run",
        CONFIG_PATH="examples/self-test.toml",
        U07_STUB_EXIT=str(tool_exit),
        U07_STUB_STDOUT='{"command": "scan", "summary": {}}',
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _exit_code_file(tmp_path) == str(tool_exit), result.stdout + result.stderr


def test_u07_scan_wrapper_maps_mode_to_the_cli_flag(tmp_path: Path) -> None:
    for job_name, mode, flag in (
        ("dry-run", "dry-run", "--dry-run"),
        ("apply", "apply", "--apply"),
    ):
        case_dir = tmp_path / job_name
        case_dir.mkdir()
        stub = _stub_python(case_dir)
        _bin_dir, argv_file = stub
        result = _run_step(job_name, "scan", case_dir, stub=stub, MODE=mode, CONFIG_PATH="upstream-sync.toml")
        assert result.returncode == 0, result.stdout + result.stderr
        argv = argv_file.read_text(encoding="utf-8").split()
        assert argv == [
            "-m",
            "upstream_sync",
            "scan",
            "--config",
            "upstream-sync.toml",
            flag,
            "--json",
        ], argv


def test_u07_scan_wrapper_rejects_an_unknown_mode(tmp_path: Path) -> None:
    stub = _stub_python(tmp_path)
    _bin_dir, argv_file = stub
    result = _run_step(
        "apply", "scan", tmp_path, stub=stub, MODE="--apply; rm -rf /", CONFIG_PATH="upstream-sync.toml"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _exit_code_file(tmp_path) == "2"
    assert "::error::" in result.stdout
    assert not argv_file.is_file(), "the CLI must not run at all for an unknown mode"


def test_u07_scan_wrapper_never_leaks_the_state_token(tmp_path: Path) -> None:
    stub = _stub_python(tmp_path)
    github_env = tmp_path / "github-env"
    result = _run_step(
        "apply",
        "scan",
        tmp_path,
        stub=stub,
        MODE="apply",
        CONFIG_PATH="upstream-sync.toml",
        GITHUB_TOKEN=DUMMY_JOB_TOKEN,
        UPSTREAM_SYNC_STATE_TOKEN=DUMMY_STATE_TOKEN,
        GITHUB_ENV=github_env.as_posix(),
        U07_STUB_STDOUT='{"command": "scan", "summary": {}}',
        U07_STUB_STDERR="scan diagnostics",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert DUMMY_STATE_TOKEN not in combined
    assert DUMMY_STATE_TOKEN not in (tmp_path / "upstream-sync-report.json").read_text(encoding="utf-8")
    assert DUMMY_STATE_TOKEN not in (tmp_path / "upstream-sync-scan.stderr").read_text(encoding="utf-8")
    assert not github_env.is_file() or DUMMY_STATE_TOKEN not in github_env.read_text(encoding="utf-8")


@pytest.mark.parametrize("job_name", SCAN_JOBS)
def test_u07_scan_step_hands_the_job_token_to_the_cli(job_name: str, tmp_path: Path) -> None:
    """F1: without GITHUB_TOKEN the CLI is anonymous; the step must hand it over.

    The token is taken from the *extracted step's own* ``env:`` block, exactly as a runner
    would expand it: the test forwards ``DUMMY_JOB_TOKEN`` only when the step declares
    ``GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}``.  Deleting that declaration therefore
    fails here as well, not just in the structural check.  The stub models the CLI's token
    resolution: exit 5 (auth) when GITHUB_TOKEN is absent, 0 when it is set, and the
    recorded exit code proves what the step exported.
    """
    declared = _step(_load(WATCH), job_name, "scan").get("env") or {}
    assert declared.get("GITHUB_TOKEN") == "${{ secrets.GITHUB_TOKEN }}", (
        f"{job_name}: the scan step no longer declares the job token"
    )
    body = (
        'printf \'%s\\n\' "$@" >> "$U07_ARGV_FILE"\nif [ -z "${GITHUB_TOKEN:-}" ]; then exit 5; fi\nexit 0\n'
    )
    for token, expected in ((None, 5), (DUMMY_JOB_TOKEN, 0)):
        nested = tmp_path / f"{job_name}-{'with' if token else 'without'}"
        nested.mkdir()
        stub = _stub_python(nested, body=body)
        env: dict[str, str] = {"MODE": "dry-run", "CONFIG_PATH": "upstream-sync.toml"}
        if token is not None:
            env["GITHUB_TOKEN"] = token
        result = _run_step(job_name, "scan", nested, stub=stub, **env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _exit_code_file(nested) == str(expected), (job_name, token, result.stdout + result.stderr)


def test_u07_install_step_uses_the_validated_tool_ref_only(tmp_path: Path) -> None:
    stub = _stub_python(tmp_path)
    _bin_dir, argv_file = stub
    result = _run_step("dry-run", "install", tmp_path, stub=stub, TOOL_REF=VALID_TOOL_REF)
    assert result.returncode == 0, result.stdout + result.stderr
    argv = argv_file.read_text(encoding="utf-8").split()
    assert argv == [
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        f"{TOOL_GIT_URL}{VALID_TOOL_REF}",
    ], argv


def test_u07_validate_step_executes_without_echoing_the_configuration(tmp_path: Path) -> None:
    """The validated summary names upstreams; it must go to a file, never to stdout."""
    summary = {
        "ok": True,
        "command": "validate",
        "repository": "Shawlaw/UpstreamSync",
        "state_mode": "local",
        "upstreams": [{"id": "secret-upstream", "repository": "secret-org/private-repo"}],
    }
    stub = _stub_python(tmp_path)
    result = _run_step(
        "dry-run",
        "validate-config",
        tmp_path,
        stub=stub,
        CONFIG_PATH="examples/self-test.toml",
        U07_STUB_STDOUT=json.dumps(summary),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "secret-org/private-repo" not in result.stdout
    assert "secret-upstream" not in result.stdout
    assert "secret-org/private-repo" in _write_config_summary_path(tmp_path).read_text(encoding="utf-8")
    assert "configuration validated" in result.stdout

    failing = tmp_path / "failing"
    failing.mkdir()
    stub_failure = _stub_python(failing)
    result = _run_step(
        "dry-run",
        "validate-config",
        failing,
        stub=stub_failure,
        CONFIG_PATH="broken.toml",
        U07_STUB_EXIT="2",
        U07_STUB_STDERR="upstream-sync: config: state_mode: must be one of local, remote",
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "secret-org/private-repo" not in result.stdout
    assert "state_mode" in result.stderr


def _write_config_summary_path(tmp_path: Path) -> Path:
    return tmp_path / "upstream-sync-config.json"


# --------------------------------------------------------------------------
# watch.yml: the summary heredoc (executed)
# --------------------------------------------------------------------------
def _summary_script() -> str:
    document = _load(WATCH)
    return _heredoc(_step(document, "apply", "summary")["run"])


def test_u07_summary_hides_upstream_names_unless_verbose(tmp_path: Path) -> None:
    """The non-verbose log is public; a private upstream's name must not appear in it."""
    script_path = tmp_path / "summary.py"
    script_path.write_text(_summary_script(), encoding="utf-8")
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
        encoding="utf-8",
    )
    assert "planned=2" in quiet.stdout
    assert "secret-org/private-repo" not in quiet.stdout
    assert "private-upstream" not in quiet.stdout
    verbose = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "true"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert "secret-org/private-repo" in verbose.stdout
    assert "private-upstream" in verbose.stdout
    missing = subprocess.run(
        [sys.executable, str(script_path), str(tmp_path / "absent.json"), "true"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert "no JSON scan report" in missing.stdout


@pytest.mark.parametrize("recorded", [0, 1, 2, 3, 4, 5, 6, 7, 8, 127])
def test_u07_summary_executes_the_recorded_exit_code(recorded: int, tmp_path: Path) -> None:
    """The job result is the tool's code: no mapping, no swallowed 6."""
    (tmp_path / "upstream-sync-exit-code").write_text(f"{recorded}\n", encoding="utf-8")
    (tmp_path / "upstream-sync-report.json").write_text(
        json.dumps(
            {
                "command": "scan",
                "exit_code": recorded,
                "mode": "apply",
                "repository": "Shawlaw/UpstreamSync",
                "state_mode": "remote",
                "state_source": "ledger",
                "summary": {
                    "upstreams": 1,
                    "streams": 1,
                    "planned": 1,
                    "created": 1,
                    "adopted": 0,
                    "skipped": 0,
                    "blocked": 1,
                    "refused": 0,
                },
                "upstreams": [],
            }
        ),
        encoding="utf-8",
    )
    result = _run_step("apply", "summary", tmp_path, MODE="apply", VERBOSE="false")
    assert result.returncode == recorded, result.stdout + result.stderr
    assert f"scan exit code: {recorded}" in result.stdout


def test_u07_summary_fails_closed_when_no_code_was_recorded(tmp_path: Path) -> None:
    result = _run_step("dry-run", "summary", tmp_path, MODE="dry-run", VERBOSE="false")
    assert result.returncode == 8, result.stdout + result.stderr
    assert "::warning::" in result.stdout


def test_u07_summary_reports_the_cli_error_envelope(tmp_path: Path) -> None:
    """The CLI writes its error object to stdout under --json, so it lands in the report.

    Without this branch the log would print zero counts and `repository: None` while the
    run failed with exit 2 (reproduced on the self-test apply), hiding the reason.
    """
    script_path = tmp_path / "summary.py"
    script_path.write_text(_summary_script(), encoding="utf-8")
    error_envelope = {
        "ok": False,
        "kind": "config",
        "message": "a cloud scanner needs shared remote state",
        "detail": "scan_owner = 'cloud' requires state_mode = 'remote'; upstream private-org/private-repo",
        "exit_code": "2",
    }
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(error_envelope), encoding="utf-8")

    quiet = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "false"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert "scan stopped: config: a cloud scanner needs shared remote state" in quiet.stdout
    assert "private-org/private-repo" not in quiet.stdout, "detail must not be printed quietly"
    assert "detail:" not in quiet.stdout
    assert "summary:" not in quiet.stdout, "an error envelope has no counts"
    assert "repository: None" not in quiet.stdout

    verbose = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "true"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert "scan stopped: config: a cloud scanner needs shared remote state" in verbose.stdout
    assert "detail: " in verbose.stdout
    assert "private-org/private-repo" in verbose.stdout

    # A sparse envelope still produces the one-line form instead of crashing.
    sparse = tmp_path / "sparse.json"
    sparse.write_text(json.dumps({"ok": False}), encoding="utf-8")
    fallback = subprocess.run(
        [sys.executable, str(script_path), str(sparse), "false"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert "scan stopped: error:" in fallback.stdout


def test_u13_summary_prints_the_scan_report_message_without_the_upstream_name(
    tmp_path: Path,
) -> None:
    """A blocked scan report is not a CLI error envelope: its own ``message`` explains it.

    The quiet summary is a public log. The report's ``message`` is built for it (stream names
    and machine reasons only), so the summary must print that sentence while the (possibly
    private) upstream name stays out of the quiet output; ``verbose`` still prints everything.
    """
    from upstream_sync.scan import BlockedTask, ScanReport, StreamResult, UpstreamResult

    private_upstream = "secret-org/private-upstream"
    report = ScanReport(
        apply=True,
        repository="public-org/public-target",
        state_mode="remote",
        state_source="ledger",
        in_actions=True,
        upstreams=(
            UpstreamResult(
                upstream_id="private-upstream",
                repository=private_upstream,
                ref="refs/heads/main",
                ref_kind="branch",
                head_sha="a" * 40,
                status="blocked",
                streams=(
                    StreamResult(
                        stream="security",
                        status="blocked",
                        blocked=(BlockedTask(task_id=None, reason="advisory-api-inaccessible"),),
                        detail=f"{private_upstream} security-advisories returned HTTP 404",
                        next_action="grant the token access to the security-advisories API",
                    ),
                ),
                detail=f"{private_upstream} cannot be scanned",
            ),
        ),
        exit_code=6,
    )
    payload = report.as_dict()
    message = payload["message"]
    assert message == "the scan is BLOCKED: security (advisory-api-inaccessible); read blocked[].next_action"
    assert private_upstream not in message

    script_path = tmp_path / "summary.py"
    script_path.write_text(_summary_script(), encoding="utf-8")
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(payload), encoding="utf-8")

    quiet = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "false"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert message in quiet.stdout
    assert private_upstream not in quiet.stdout
    assert "summary:" not in quiet.stdout, "a blocked report has no successful summary"

    verbose = subprocess.run(
        [sys.executable, str(script_path), str(report_path), "true"],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert message in verbose.stdout
    assert private_upstream in verbose.stdout


# --------------------------------------------------------------------------
# F1: the remote-state dry run needs the job token the scan step now hands over
# --------------------------------------------------------------------------
def test_u07_remote_state_dry_run_uses_the_handed_over_job_token(monkeypatch, tmp_path: Path) -> None:
    """A remote-state dry run stops with exit 5 unless GITHUB_TOKEN is exported."""
    from support.fake_github import FakeGitHub, FakeTransport

    from upstream_sync.config import Config, UpstreamConfig, WatchConfig
    from upstream_sync.errors import AuthError
    from upstream_sync.github import api as github_api
    from upstream_sync.github.api import GitHubClient
    from upstream_sync.scan import run_scan

    fake = FakeGitHub()
    fake.add_repo("Example/Upstream")
    fake.add_repo("Example/Target")
    config = Config(
        schema_version="1.0.0",
        repository="Example/Target",
        scan_owner="cloud",
        execution_owner="disabled",
        priority="P2",
        state_mode="remote",
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id="up",
                repository="Example/Upstream",
                ref="default",
                track=("commits",),
                baseline="head",
            ),
        ),
    )
    # A hosted runner has no authenticated `gh`, so only the environment matters.
    monkeypatch.setattr(github_api, "_gh_cli_token", lambda runner: None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    def client() -> GitHubClient:
        return GitHubClient(None, transport=FakeTransport(fake), sleep=lambda _delay: None, max_attempts=1)

    with pytest.raises(AuthError):
        run_scan(config, apply=False, client=client(), in_actions=True)

    monkeypatch.setenv("GITHUB_TOKEN", DUMMY_JOB_TOKEN)
    report = run_scan(config, apply=False, client=client(), in_actions=True)
    assert report.exit_code != 5, report.as_dict()
    assert report.exit_code == 0, report.as_dict()
    assert report.as_dict()["in_actions"] is True
    state_reads = [
        request for request in fake.requests if request.method == "GET" and "/contents/" in request.path
    ]
    assert state_reads, "the remote ledger read never happened"
    assert any(request.header("Authorization") == f"Bearer {DUMMY_JOB_TOKEN}" for request in state_reads), (
        "the handed-over job token was not used for the ledger read"
    )
    assert DUMMY_JOB_TOKEN not in json.dumps(report.as_dict())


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
    # A fresh caller must start read-only: a first apply on an explicit baseline is
    # refused, so shipping `apply` would make the first scheduled run fail.
    assert with_.get("mode") == "dry-run"
    assert with_.get("verbose") is False
    # The ledger secret is documented under the name the workflow expects.
    assert "state_token: ${{ secrets.state_token }}" in text


def test_u07_caller_example_documents_forks_deactivation_and_catch_up() -> None:
    lowered = CALLER_EXAMPLE.read_text(encoding="utf-8").lower()
    assert "fork" in lowered
    assert re.search(r"60[ -]day", lowered)
    assert "inactiv" in lowered
    assert "catch" in lowered
    assert "cursor" in lowered
    assert "default branch" in lowered
    assert "enable" in lowered
    # The ledger lease is the real guard, not the concurrency group.
    assert "exit 6" in lowered or "exit code 6" in lowered, (
        "the example must say an overlapping scan fails fast with exit 6 (the ledger lease)"
    )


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
        "github_token",
        "validate-inputs",
        "upstream-sync-watch-",
        "deadlock",
        "single-writer lease",
    ):
        assert needle.lower() in lowered, f"docs/workflow.md does not mention {needle!r}"
    for code in ("0", "2", "3", "4", "5", "6", "7", "8"):
        assert f"| {code} |" in text, f"docs/workflow.md has no exit-code row for {code}"
    # One secret name in the snippets (the env var name is a different thing).
    assert "secrets.state_token" in text
    assert "${{ secrets.UPSTREAM_SYNC_STATE_TOKEN }}" not in text, (
        "the caller snippet must map the repository secret to the `state_token` key, like the example"
    )
    # A dry run is read-only, not policy-exempt.
    assert "policy refusal" in lowered and "dry run" in lowered
    assert re.search(r"dry run.{0,400}exit 7|exit 7.{0,400}dry run", lowered, re.DOTALL), (
        "the docs must say a dry run can also be refused by policy (exit 7)"
    )
    # The group rule and the reason it exists, in one place.
    assert "cancel-in-progress: false" in text
    assert re.search(
        r"deadlock.{0,300}before any job record|before any job record.{0,300}deadlock",
        lowered,
        re.DOTALL,
    ), "the docs must say the deadlock cancellation happens before any job record exists"
    assert re.search(r"lease.{0,200}exit (code )?6", lowered, re.DOTALL), (
        "the docs must say the ledger lease fails fast with exit 6 when two scans overlap"
    )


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
    assert "UPSTREAM_SYNC_VERBOSE" not in text
    assert "UPSTREAM_SYNC_DEBUG" not in text

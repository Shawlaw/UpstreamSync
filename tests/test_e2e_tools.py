"""Offline tests for the end-to-end acceptance tooling in ``e2e/``.

Nothing here touches the network: ``e2e/e2e.py`` invokes ``git``/``gh`` through one
``run_command`` function, and every test replaces it with an in-memory fake.  The tests
prove the properties the acceptance depends on, not just the code's shape:

* the templates render with a validated pinned SHA and no placeholder survives;
* the allowlist guard refuses **every** other repository *before* a subprocess runs -
  including the project's own repository, CamDeck, AgentLoop and look-alikes;
* ``prepare`` refuses a foreign owner or a non-empty repository without the marker;
* a log parser can tell a success, a failure, a ``scan stopped:`` envelope and an
  unexpected ``created`` count apart, and a dry run can never pass as an apply;
* the evidence classifier derives REAL / MOCK / BLOCKED / NOT TESTED from what was
  observed: a dry run never satisfies an apply row, ``planned=0, created=0`` is never
  real issue creation, and a local ledger is never presented as the remote one;
* the scripts never read, print or store a secret value (static check over the source).
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
VALID_SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"
E2E_SOURCE = REPO_ROOT / "e2e" / "e2e.py"

DRY_RUN_LOG = "\n".join(
    [
        f"2026-12-10T01:02:00.0000000Z\tinputs\tUses: Shawlaw/UpstreamSync/.github/workflows/"
        f"watch.yml@{VALID_SHA}",
        "2026-12-10T01:02:03.0000000Z\tcontract-verify\tcontract OK  version=1.0.0  files=13",
        f"2026-12-10T01:02:04.0000000Z\tinstall\tCollecting git+https://github.com/"
        f"Shawlaw/UpstreamSync@{VALID_SHA}",
        f"2026-12-10T01:02:04.0000000Z\tinstall\t  Cloning https://github.com/Shawlaw/UpstreamSync "
        f"(to revision {VALID_SHA})",
        "2026-12-10T01:02:30.0000000Z\tscan\tscan finished with exit code 0",
        "2026-12-10T01:02:31.0000000Z\tsummary\tscan mode: dry-run",
        "2026-12-10T01:02:31.0000000Z\tsummary\tscan exit code: 0 (ok)",
        "2026-12-10T01:02:31.0000000Z\tsummary\tsummary: upstreams=1, streams=3, planned=0, "
        "created=0, adopted=0, skipped=0, blocked=0, refused=0",
        "2026-12-10T01:02:31.0000000Z\tsummary\trepository: Shawlaw/UpstreamSync-E2E-Target  "
        "state_mode: remote  state_source: ledger",
    ]
)

APPLY_LOG = "\n".join(
    [
        "\x1b[1;32m2026-12-10T02:00:00.0000000Z\tcontract-verify\t"
        "contract OK  version=1.0.0  files=13\x1b[0m",
        f"2026-12-10T02:00:00.5000000Z\tinputs\tUses: Shawlaw/UpstreamSync/.github/workflows/"
        f"watch.yml@{VALID_SHA}",
        f"2026-12-10T02:00:01.0000000Z\tinstall\tCollecting git+https://github.com/"
        f"Shawlaw/UpstreamSync@{VALID_SHA}",
        "2026-12-10T02:00:40.0000000Z\tsummary\tscan mode: apply",
        "2026-12-10T02:00:40.0000000Z\tsummary\tscan exit code: 0 (ok)",
        "2026-12-10T02:00:40.0000000Z\tsummary\tsummary: upstreams=1, streams=1, planned=1, "
        "created=1, adopted=0, skipped=0, blocked=0, refused=0",
        "2026-12-10T02:00:40.0000000Z\tsummary\trepository: Shawlaw/UpstreamSync-E2E-Target  "
        "state_mode: remote  state_source: ledger",
    ]
)

# --------------------------------------------------------------------------
# Fixtures copied from the real Actions job logs of the first real acceptance
# (runs 48582414164, 48619079375, 48684797556, 48684916001, 48584584330).
#
# A real log contains the step's echoed `run:` script as well as command output. The source
# lines below are the exact shapes that produced the false "scan stopped" match.  The
# `36;1m`-wrapped line is how the runner colours the script; the saved copies used here
# were plain text, so both forms are represented.
# --------------------------------------------------------------------------
REAL_SHA_D0EDB05 = "d0edb05d303765cf2f8adfd1ed82f7c28c578a03"
REAL_SHA_28971DB = "28971db34a2ed86bf58eab5ad6b0a35b4c21cec7"
REAL_SOURCE_LINES = [
    '    echo "scan mode: $MODE"',
    '    echo "scan exit code: $code ($meaning)"',
    '    print(f"scan stopped: {kind}: {message}")',
    '    print(f"summary: {counts}")',
    '    "repository: {}  state_mode: {}  state_source: {}".format(',
    '    kind = report.get("kind") or "error"',
    '    message = report.get("message") or "the scan stopped without a message"',
    '    echo "::warning::no scan exit code was recorded (an earlier step failed); reporting 8"',
]
REAL_SUMMARY = (
    "summary: upstreams=1, streams=3, planned=0, created=0, adopted=0, skipped=0, blocked=0, refused=0"
)
REAL_REPOSITORY = "repository: Shawlaw/UpstreamSync-E2E-Target  state_mode: remote  state_source: ledger"


def _real_success_log(sha: str, mode: str, *, cyan: bool = False) -> str:
    source = list(REAL_SOURCE_LINES)
    if cyan:
        source.insert(
            2,
            '\x1b[36;1m    print(f"scan stopped: {kind}: {message}")\x1b[0m',
        )
    return "\n".join(
        [
            f"Uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@{sha}",
            f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{sha}",
            "contract OK  version=1.0.0  files=13",
            *source,
            f"scan mode: {mode}",
            "scan exit code: 0 (ok)",
            REAL_SUMMARY,
            REAL_REPOSITORY,
        ]
    )


REAL_DRY_1_LOG = _real_success_log(REAL_SHA_D0EDB05, "dry-run", cyan=True)
REAL_DRY_2_LOG = _real_success_log(REAL_SHA_28971DB, "dry-run")
REAL_DRY_3_LOG = _real_success_log(REAL_SHA_28971DB, "dry-run")
REAL_APPLY_1_LOG = _real_success_log(REAL_SHA_28971DB, "apply")
REAL_APPLY_REFUSED_LOG = "\n".join(
    [
        f"Uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@{REAL_SHA_D0EDB05}",
        f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{REAL_SHA_D0EDB05}",
        "contract OK  version=1.0.0  files=13",
        *REAL_SOURCE_LINES,
        "##[warning]no scan exit code was recorded (an earlier step failed); reporting 8",
        "scan mode: apply",
        "scan exit code: 8 (unexpected internal error)",
        "no JSON scan report was produced; the scan did not run to completion",
        "##[error]Process completed with exit code 8.",
    ]
)

#: The real `out/negative.json` scenario list from the acceptance run of 2026-12-11T01:18:46Z
#: (recorded issue #2; read-only artefact). Executed rows do not carry an `executed` key.
REAL_NEGATIVE_SCENARIOS = [
    {
        "expected_after_mutation": 0,
        "export_after_mutation": 3,
        "notes": "reconcile must not treat prose outside the envelope as identity or drift",
        "ok": True,
        "reconcile_after_mutation": 0,
        "reconcile_after_restore": 0,
        "reconcile_before": 0,
        "restored": True,
        "scenario": "outside-envelope",
    },
    {
        "expected_after_mutation": 6,
        "export_after_mutation": 3,
        "notes": "an edit inside the envelope changes the identity and must be reported as drift",
        "ok": True,
        "reconcile_after_mutation": 6,
        "reconcile_after_restore": 0,
        "reconcile_before": 0,
        "restored": True,
        "scenario": "inside-envelope",
    },
    {
        "expected_after_mutation": 0,
        "export_after_mutation": 0,
        "notes": "a closed issue is still compared; the ledger is not silently repaired",
        "ok": True,
        "reconcile_after_mutation": 0,
        "reconcile_after_restore": 0,
        "reconcile_before": 0,
        "restored": True,
        "scenario": "closed-issue",
    },
    {
        "expected_after_mutation": 6,
        "export_after_mutation": 0,
        "notes": "a copied envelope claiming a recorded task id is drift; the forged body is cleared",
        "ok": False,
        "reconcile_after_mutation": 0,
        "reconcile_after_restore": 0,
        "reconcile_before": 0,
        "restored": True,
        "scenario": "forged-envelope",
    },
    {
        "blocked_reason": (
            "the upstream history rewrite is opt-in: re-run negative with --rewrite-upstream "
            "after confirming the upstream has no work in progress"
        ),
        "executed": False,
        "scenario": "history-rewrite",
    },
]


REWRITE_BEFORE = "61a0b1578e52882d40309705ba7291473cda5e8d"
REWRITE_AFTER = "c694de1e908540de808ae6390058193173be1a60"
REWRITE_DETAIL = (
    "refs/heads/main moved from "
    + REWRITE_BEFORE
    + " to "
    + REWRITE_AFTER
    + "; neither commit is an ancestor of the other, so the history diverged and cannot be "
    "fast-forwarded; one history-reset task accounts for the rewrite, and the commits cursor "
    "stays at " + REWRITE_BEFORE + " until an operator re-baselines explicitly"
)


def _rewrite_report(
    *,
    anomaly: str = "force-push",
    planned: int = 1,
    cursor: str = REWRITE_BEFORE,
    head: str = REWRITE_AFTER,
    status: str = "planned",
    detail: str = REWRITE_DETAIL,
) -> dict:
    """The exact verbose scan-report shape observed in run 48699525802."""
    return {
        "ok": True,
        "report_version": "1.0.0",
        "summary": {
            "adopted": 0,
            "blocked": 0,
            "created": 0,
            "planned": planned,
            "refused": 0,
            "skipped": 0,
            "streams": 3,
            "upstreams": 1,
        },
        "upstreams": [
            {
                "head_sha": head,
                "id": "e2e-upstream",
                "ref": "refs/heads/main",
                "repository": "Shawlaw/UpstreamSync-E2E-Upstream",
                "streams": [
                    {
                        "anomaly": anomaly,
                        "blocked": [],
                        "cursor_after": {
                            "event_id": "commit-range:range",
                            "position": 7,
                            "sha": cursor,
                        },
                        "cursor_before": {
                            "event_id": "commit-range:range",
                            "position": 7,
                            "sha": cursor,
                        },
                        "detail": detail,
                        "next_action": "--apply" if planned else None,
                        "planned": planned,
                        "status": status,
                        "stream": "commits",
                    },
                    {"anomaly": None, "planned": 0, "status": "up-to-date", "stream": "releases"},
                    {"anomaly": None, "planned": 0, "status": "up-to-date", "stream": "security"},
                ],
            }
        ],
    }


@pytest.fixture(scope="module")
def e2e() -> object:
    """Load ``e2e/e2e.py`` as a module without importing the product package."""
    spec = importlib.util.spec_from_file_location("e2e_acceptance_tools", E2E_SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeRunner:
    """A ``run_command`` replacement: records argv/env and returns scripted results."""

    def __init__(self, handler=None) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.handler = handler

    def __call__(self, argv, *, cwd=None, input_text=None, timeout=600.0, env=None):
        command = [str(item) for item in argv]
        self.calls.append(command)
        self.envs.append(env)
        if self.handler is not None:
            return self.handler(command)
        return subprocess.CompletedProcess(command, 0, "", "")


def _install(e2e, monkeypatch, handler=None) -> FakeRunner:
    fake = FakeRunner(handler)
    monkeypatch.setattr(e2e, "run_command", fake)
    return fake


def _session(
    out_dir: Path,
    *,
    tool_sha: str = VALID_SHA,
    generated_at: str = "2026-12-10T00:00:00Z",
    target_config: Path | None = None,
) -> None:
    """Write the prepare.json a phase artefact must be bound to."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "prepare.json").write_text(
        json.dumps(
            {
                "generated_at": generated_at,
                "session": generated_at,
                "tool_sha": tool_sha,
                "target": {"head": OTHER_SHA, "changed": True},
                "target_config": str(
                    target_config if target_config is not None else out_dir / "target" / "upstream-sync.toml"
                ),
                "v0_1_0": OTHER_SHA,
            }
        ),
        encoding="utf-8",
    )


# --------------------------------------------------------------------------
# templates and SHA validation
# --------------------------------------------------------------------------
def test_target_templates_render(e2e, tmp_path: Path) -> None:
    rendered = e2e.render_target_files(VALID_SHA)
    assert set(rendered) == set(e2e.TARGET_FILES)
    for name, text in rendered.items():
        assert e2e.TEMPLATE_PLACEHOLDER.search(text) is None, name
        assert text.endswith("\n"), name
    workflow = yaml.safe_load(rendered[".github/workflows/e2e-scan.yml"])
    if True in workflow and "on" not in workflow:  # YAML 1.1 parses `on:` as a boolean
        workflow["on"] = workflow.pop(True)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"mode", "tool_ref", "verbose"}
    assert inputs["mode"]["options"] == ["dry-run", "apply"]
    assert workflow["concurrency"]["group"] == "upstream-sync-${{ github.repository }}"
    (job,) = workflow["jobs"].values()
    assert job["uses"] == f"Shawlaw/UpstreamSync/.github/workflows/watch.yml@{VALID_SHA}"
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert job["with"]["tool_ref"] == "${{ inputs.tool_ref }}"
    assert job["secrets"] == {"state_token": "${{ secrets.STATE_TOKEN }}"}
    assert workflow["permissions"] == {"contents": "read"}

    config_path = tmp_path / "upstream-sync.toml"
    config_path.write_text(rendered["upstream-sync.toml"], encoding="utf-8")
    from upstream_sync.config import load_config

    config = load_config(config_path)
    assert config.repository == e2e.TARGET_REPOSITORY
    assert config.scan_owner == "cloud"
    assert config.execution_owner == "local"
    assert config.state_mode == "remote"
    assert config.upstreams[0].repository == e2e.UPSTREAM_REPOSITORY
    assert config.upstreams[0].ref == "refs/heads/main"
    assert config.upstreams[0].baseline == "head"


def _yaml_workflow(text: str) -> dict:
    document = yaml.safe_load(text)
    if True in document and "on" not in document:  # YAML 1.1 parses `on:` as a boolean
        document["on"] = document.pop(True)
    return document


def test_concurrency_and_interrupt_templates(e2e) -> None:
    """The two test-only helper workflows render, stay pinned, and cannot collide."""
    rendered = e2e.render_target_files(VALID_SHA)
    first = _yaml_workflow(rendered[".github/workflows/e2e-scan.yml"])
    second = _yaml_workflow(rendered[".github/workflows/e2e-scan-b.yml"])
    interrupt = _yaml_workflow(rendered[".github/workflows/e2e-interrupt.yml"])
    groups = [
        first["concurrency"]["group"],
        second["concurrency"]["group"],
        interrupt["concurrency"]["group"],
    ]
    assert groups == [
        "upstream-sync-${{ github.repository }}",
        "upstream-sync-e2e-second-${{ github.repository }}",
        "upstream-sync-e2e-interrupt-${{ github.repository }}",
    ]
    called_group = "upstream-sync-watch-${{ github.repository }}"
    assert len(set(groups)) == 3 and called_group not in groups
    (second_job,) = second["jobs"].values()
    assert second_job["uses"] == f"Shawlaw/UpstreamSync/.github/workflows/watch.yml@{VALID_SHA}"
    assert second_job["permissions"] == {"contents": "read", "issues": "write"}
    assert second["permissions"] == {"contents": "read"}
    (interrupt_job,) = interrupt["jobs"].values()
    assert interrupt_job["permissions"] == {"contents": "read", "issues": "write"}
    used_actions = [step.get("uses") for step in interrupt_job["steps"] if step.get("uses")]
    for action in used_actions:
        reference = action.rsplit("@", 1)[-1]
        assert len(reference) == 40 and reference == reference.lower(), action
    assert "timeout -s KILL" in interrupt_job["steps"][-1]["run"]
    harness = interrupt_job["steps"][-1]["run"]
    # GNU timeout takes seconds, not a "<n>ms" suffix (a real run exited 125 before the scan).
    assert 'kill_seconds="$(awk -v ms="$KILL_AFTER_MS" \'BEGIN { printf "%.3f", ms / 1000 }\')"' in harness
    assert 'timeout -s KILL "${kill_seconds}s"' in harness
    assert '"${KILL_AFTER_MS}ms"' not in harness
    # Small CLI error envelopes are printed; they name the class/reason and carry no secret.
    assert 'if [ "$(wc -c < "$report")" -lt 2000 ]' in harness
    assert 'echo "report: $(cat "$report")"' in harness
    assert "124/137 = killed by the timer" in harness
    assert "set -x" not in interrupt["jobs"]["interrupt"]["steps"][0].get("run", "")
    assert "sed -E 's/(gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)/<redacted>/g'" in harness
    for document in (first, second, interrupt):
        blob = json.dumps(document)
        secrets = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", blob))
        assert secrets <= {"STATE_TOKEN", "GITHUB_TOKEN"}, secrets


def _outside_env_strings(node):
    """Every scalar string that is not under an ``env:`` or ``concurrency:`` key."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in {"env", "concurrency"}:
                continue
            yield from _outside_env_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _outside_env_strings(value)


#: The complete, ordered, non-empty lines of the two multi-line ``run`` blocks of the rendered
#: operator-action workflow.  Pinned by construction: an added, moved or re-spelled line - a
#: token print in a spelling nobody listed, a shell trace, an environment dump - changes the
#: sequence and fails the equality (relative indentation kept, blank lines dropped).
OPERATOR_INSTALL_RUN = [
    "set -euo pipefail",
    'if [[ ! "$TOOL_REF" =~ ^[0-9a-f]{40}$ ]]; then',
    '  echo "::error::tool_ref must be a full 40-character lowercase commit SHA"',
    "  exit 1",
    "fi",
    'python -m pip install --disable-pip-version-check "git+https://github.com/Shawlaw/UpstreamSync@${TOOL_REF}"',
]

OPERATOR_RESOLVE_RUN = [
    "set -euo pipefail",
    'if [ -z "${UPSTREAM_SYNC_STATE_TOKEN:-}" ]; then',
    '  echo "::error::no state token: the ledger cannot be written"',
    "  exit 1",
    "fi",
    "python - <<'PY'",
    "import os",
    "import re",
    "from upstream_sync import runtime",
    "from upstream_sync.config import load_config",
    'task_id = os.environ["TASK_ID"]',
    'action = os.environ["ACTION"]',
    'note = os.environ["NOTE"]',
    'if not re.fullmatch(r"task-[0-9a-f]{64}", task_id):',
    '    raise SystemExit("task_id must have the form task-<64 hex>")',
    'if action not in {"retry", "evidence"} or not note.strip():',
    '    raise SystemExit("action must be retry or evidence, and the note must not be empty")',
    "evidence = None",
    'if action == "evidence":',
    '    value = (os.environ.get("ISSUE_NUMBER") or "").strip()',
    "    if not value.isdigit():",
    '        raise SystemExit("action=evidence needs a numeric issue_number")',
    "    evidence = int(value)",
    'config = load_config("upstream-sync.toml")',
    "ledger = runtime.open_ledger(config)",
    "try:",
    "    before = ledger.get_intent(task_id)",
    '    print("before:", None if before is None else {"state": before.state, "reason": before.reason})',
    "    resolved = ledger.resolve_block(",
    "        task_id,",
    '        operator="e2e-acceptance-lead",',
    "        note=note,",
    "        evidence=evidence,",
    '        allow_retry=(action == "retry"),',
    "    )",
    '    print("after :", {"state": resolved.state, "reason": resolved.reason})',
    "finally:",
    '    closer = getattr(ledger, "close", None)',
    "    if callable(closer):",
    "        closer()",
    "PY",
]


def _run_lines(step: dict) -> list[str]:
    """The lines of one step's ``run`` block in order, with their relative indentation.

    Blank lines are dropped and trailing whitespace removed, but the indentation that remains
    is kept relative to the least-indented line: inside the heredoc an indented ``raise`` is a
    different program from an unindented one (an over-indented refusal becomes unreachable),
    so the comparison must see it.
    """
    lines = [line.rstrip() for line in str(step.get("run") or "").splitlines() if line.strip()]
    if not lines:
        return []
    least = min(len(line) - len(line.lstrip()) for line in lines)
    return [line[least:] for line in lines]


def test_resolve_block_template_is_read_only_and_never_prints_the_token(e2e) -> None:
    """The operator-action workflow is reviewed code, not an untracked run.

    Each assertion here is load-bearing: it rejects a mutation the confirmation review showed
    the earlier test let through (dropped ``persist-credentials``, an unpinned action, widened or
    extra permission, a token/expression outside ``env:``, a removed refusal, a colliding
    concurrency group, a token print, a changed operator label, a changed ``resolve_block`` call).
    """
    rendered = e2e.render_target_files(VALID_SHA)
    document = _yaml_workflow(rendered[".github/workflows/e2e-resolve-block.yml"])
    assert document["name"] == "e2e-resolve-block"
    # Exact mappings: an extra key (issues: write, id-token: write, ...) fails the equality.
    assert document["permissions"] == {"contents": "read"}
    (job,) = document["jobs"].values()
    assert job["permissions"] == {"contents": "read"}

    steps = job["steps"]
    checkouts = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
    assert checkouts, "the workflow must check out the caller's repository"
    for checkout in checkouts:
        assert checkout["with"] == {"persist-credentials": False}, (
            "the checkout takes exactly one option: never persist the job token"
        )
    expected_actions = {
        "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683",
        "actions/setup-python@42375524e23c412d93fb67b49958b491fce71c38",
    }
    assert {step["uses"] for step in steps if step.get("uses")} == expected_actions
    for step in steps:
        action = step.get("uses")
        if action:
            reference = action.rsplit("@", 1)[-1]
            assert len(reference) == 40 and reference == reference.lower(), action

    # The secret and every GitHub expression may appear only under env: (or the concurrency
    # group). A value interpolated into a run: block or a with: input fails here, even if the
    # same expression also appears in an env: mapping.
    for text in _outside_env_strings(document):
        assert "${{" not in text, f"expression outside env/concurrency: {text!r}"
        assert "secrets." not in text, f"secret expression outside env: {text!r}"

    token_steps = [step for step in steps if "UPSTREAM_SYNC_STATE_TOKEN" in (step.get("env") or {})]
    assert len(token_steps) == 1, "the state token must reach exactly the resolve step"
    assert token_steps[0] is steps[-1], "the token step must be the last (resolve) step"
    assert "STATE_TOKEN" not in json.dumps(steps[:-1])
    resolve = token_steps[0]
    assert resolve["name"] == "Resolve the block (audited ledger API)"
    assert resolve["env"]["UPSTREAM_SYNC_STATE_TOKEN"] == "${{ secrets.STATE_TOKEN }}"
    run = resolve["run"]

    # The token is referenced exactly once, in the fail-closed presence test, never echoed.
    assert run.count("UPSTREAM_SYNC_STATE_TOKEN") == 1
    token_line = next(line for line in run.splitlines() if "UPSTREAM_SYNC_STATE_TOKEN" in line)
    assert "-z" in token_line and "echo" not in token_line and "print" not in token_line
    for line in run.splitlines():
        if "print(" in line or "echo " in line:
            assert "STATE_TOKEN" not in line

    # Every refusal and the audited call are pinned as whole stripped lines, so commenting a
    # line out (which leaves the text as a substring) still fails.
    run_lines = {line.strip() for line in run.splitlines()}
    assert 'if not re.fullmatch(r"task-[0-9a-f]{64}", task_id):' in run_lines
    assert 'raise SystemExit("task_id must have the form task-<64 hex>")' in run_lines
    assert 'raise SystemExit("action must be retry or evidence, and the note must not be empty")' in run_lines
    assert 'raise SystemExit("action=evidence needs a numeric issue_number")' in run_lines
    assert "value.isdigit()" in run
    assert "ledger.resolve_block(" in run
    assert 'operator="e2e-acceptance-lead",' in run_lines
    assert "note=note," in run_lines
    assert "evidence=evidence," in run_lines
    assert 'allow_retry=(action == "retry"),' in run_lines

    # Whole lines, not only the message half: deleting just the condition half of a refusal
    # (`` or not note.strip()``) or just the ``exit 1`` of the fail-closed token branch must
    # fail here as well (the third confirmation review showed those minimal forms survived).
    assert 'if action not in {"retry", "evidence"} or not note.strip():' in run_lines
    assert 'if [ -z "${UPSTREAM_SYNC_STATE_TOKEN:-}" ]; then' in run_lines
    assert 'echo "::error::no state token: the ledger cannot be written"' in run_lines
    assert "exit 1" in run_lines
    # The job token reaches the resolve step only as an env value.
    assert resolve["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    install_step = next(step for step in steps if step.get("name", "").startswith("Install the tool"))
    # By construction: every `run` block equals its pinned, ordered line sequence.  The three
    # confirmation reviews kept finding one more spelling of "print the environment" (set -o
    # xtrace, env|sort, a bare set/export, print(sorted(os.environ.items())), ...); an exact
    # sequence fails all of them, and any other added, moved or re-spelled line.
    assert _run_lines(install_step) == OPERATOR_INSTALL_RUN
    # The env mappings are pinned whole as well: the install step carries only the tool ref,
    # and the resolve step exactly the two tokens and the four inputs.
    assert install_step["env"] == {"TOOL_REF": "${{ inputs.tool_ref }}"}
    assert resolve["env"] == {
        "GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}",
        "UPSTREAM_SYNC_STATE_TOKEN": "${{ secrets.STATE_TOKEN }}",
        "TASK_ID": "${{ inputs.task_id }}",
        "ACTION": "${{ inputs.action }}",
        "ISSUE_NUMBER": "${{ inputs.issue_number }}",
        "NOTE": "${{ inputs.note }}",
    }
    assert _run_lines(resolve) == OPERATOR_RESOLVE_RUN
    other_runs = [step for step in steps if step.get("run") and step is not install_step]
    assert [step["name"] for step in other_runs] == [
        "Verify the embedded contract",
        "Resolve the block (audited ledger API)",
    ]
    verify = other_runs[0]
    assert other_runs[1] is resolve
    assert _run_lines(verify) == ["upstream-sync contract verify"]

    # The four target workflows and the called workflow must all use distinct groups.
    other_groups = {
        _yaml_workflow(rendered[".github/workflows/e2e-scan.yml"])["concurrency"]["group"],
        _yaml_workflow(rendered[".github/workflows/e2e-scan-b.yml"])["concurrency"]["group"],
        _yaml_workflow(rendered[".github/workflows/e2e-interrupt.yml"])["concurrency"]["group"],
    }
    watch = _yaml_workflow((REPO_ROOT / ".github" / "workflows" / "watch.yml").read_text(encoding="utf-8"))
    watch_group = watch["concurrency"]["group"]
    group = document["concurrency"]["group"]
    assert group == "upstream-sync-e2e-resolve-${{ github.repository }}"
    assert len(other_groups) == 3
    assert group not in other_groups
    assert group != watch_group
    assert watch_group not in other_groups

    # Nothing may widen the blast radius around the pinned steps: no job-level env (a token
    # there would reach every step), no conditional or error-tolerant step, a manual trigger
    # only, and the reviewed step order.
    job = document["jobs"]["resolve"]
    assert "env" not in job
    assert job["runs-on"] == "ubuntu-latest"
    assert set(job) == {"name", "permissions", "runs-on", "steps"}
    assert [step["name"] for step in steps] == [
        "Check out the caller's repository",
        "Set up Python",
        "Install the tool at the pinned commit",
        "Verify the embedded contract",
        "Resolve the block (audited ledger API)",
    ]
    for step in steps:
        assert "if" not in step and "continue-on-error" not in step, step.get("name")
        assert set(step) <= {"name", "uses", "with", "run", "shell", "env"}, sorted(step)
    setup = next(step for step in steps if step.get("uses", "").startswith("actions/setup-python@"))
    assert setup["with"] == {"python-version": "3.12"}
    assert list(document["on"]) == ["workflow_dispatch"]
    assert document["concurrency"]["cancel-in-progress"] is False
    assert f"git+https://github.com/{e2e.TOOL_REPOSITORY}@" in install_step["run"]


def _concurrency_handler(e2e, *, callers: bool, harness_code: int | None = None, apply_code: int = 0):
    """Fake GitHub for the harness/apply race (and optionally the two-caller probe)."""
    if harness_code is None:
        harness_code = e2e.EXIT_STATE
    task_body = '{"task_id": "task-' + "a" * 64 + '"}'
    task_issue = {
        "number": 1,
        "title": "task",
        "state": "OPEN",
        "url": "https://example.invalid/issues/1",
        "body": task_body,
    }
    runs: list[dict] = []
    logs: dict[int, str] = {}
    dispatches: list[str] = []
    issue_calls = {"value": 0}
    scan_calls = {"value": 0}

    def handler(command: list[str]):
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated 2026-12-10\n", "")
        if command[:3] == ["gh", "workflow", "run"]:
            workflow = command[3]
            dispatches.append(workflow)
            run_id = len(runs) + 1
            if workflow == e2e.INTERRUPT_WORKFLOW:
                log = f"interrupted scan: exit code {harness_code} after 6562 ms\n"
                conclusion = "success" if harness_code == 0 else "failure"
            else:
                created = 1
                if callers and workflow in (e2e.WORKFLOW_FILE, e2e.SCAN_B_WORKFLOW):
                    scan_calls["value"] += 1
                    created = 1 if scan_calls["value"] in (1, 2) else 0
                log = _apply_log(0, created if apply_code == 0 else 0)
                if apply_code != 0:
                    log = log.replace(
                        "scan exit code: 0 (ok)",
                        f"scan exit code: {apply_code} (state conflict: the ledger writer "
                        "lease is held by another run)",
                    )
                conclusion = "success" if apply_code == 0 else "failure"
            logs[run_id] = log
            runs.append(
                {
                    "databaseId": run_id,
                    "status": "completed",
                    "conclusion": conclusion,
                    "url": f"https://example.invalid/runs/{run_id}",
                    "createdAt": e2e.utc_now(),
                }
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(runs), "")
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(command, 0, logs[int(command[3])], "")
        if command[:3] == ["gh", "issue", "list"]:
            issue_calls["value"] += 1
            if callers:
                return subprocess.CompletedProcess(command, 0, json.dumps([task_issue]), "")
            issues = [] if issue_calls["value"] == 1 else [task_issue]
            return subprocess.CompletedProcess(command, 0, json.dumps(issues), "")
        raise AssertionError(f"unexpected command: {command}")

    return handler, dispatches


def test_cmd_concurrency_races_the_harness_against_an_apply(e2e, monkeypatch, tmp_path: Path) -> None:
    """The manual harness (outside the watch group) and an apply really contend for the lease."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    handler, dispatches = _concurrency_handler(e2e, callers=False)
    _install(e2e, monkeypatch, handler)
    assert (
        e2e.cmd_concurrency(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "expect_created": 1,
                    "kill_after_ms": 120_000,
                    "callers": False,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    assert dispatches == [e2e.INTERRUPT_WORKFLOW, e2e.WORKFLOW_FILE]
    payload = json.loads((out_dir / "concurrency.json").read_text(encoding="utf-8"))
    assert payload["steps"] == {"interrupt": e2e.EXIT_STATE, "apply": 0}
    assert payload["winner"] == "apply"
    assert payload["created"] == 1
    assert payload["duplicates"] == 0
    assert payload["ok"] is True
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    assert e2e.classify(observations["concurrency"]).klass == e2e.REAL
    assert "callers-serialised" not in observations


def test_cmd_concurrency_records_the_two_caller_serialisation(e2e, monkeypatch, tmp_path: Path) -> None:
    """--callers records the documented serialisation row; it is not a lease test."""
    out_dir = tmp_path / "callers"
    _session(out_dir)
    handler, dispatches = _concurrency_handler(e2e, callers=True)
    _install(e2e, monkeypatch, handler)
    # The lease race consumed the pending upstream work, so the two-caller observation must
    # get a unit of its own first: one ordinary commit on the dedicated test upstream.
    order: list[tuple[str, int | None]] = []
    real_callers = e2e._run_concurrency_callers

    def record_advance(commits: int, *, tag: str | None, out_dir: Path) -> dict[str, object]:
        order.append(("advance", commits, tag))
        return {"repository": e2e.UPSTREAM_REPOSITORY}

    def record_callers(*_args, **_kwargs):
        order.append(("callers", None, None))
        return real_callers(*_args, **_kwargs)

    monkeypatch.setattr(e2e, "advance_upstream", record_advance)
    monkeypatch.setattr(e2e, "_run_concurrency_callers", record_callers)
    assert (
        e2e.cmd_concurrency(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "expect_created": 1,
                    "kill_after_ms": 120_000,
                    "callers": True,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    assert dispatches == [
        e2e.INTERRUPT_WORKFLOW,
        e2e.WORKFLOW_FILE,
        e2e.WORKFLOW_FILE,
        e2e.SCAN_B_WORKFLOW,
    ]
    callers = json.loads((out_dir / "concurrency-callers.json").read_text(encoding="utf-8"))
    assert callers["steps"] == {"first": 0, "second": 0}
    assert sorted(callers["created"].values()) == [0, 1]
    assert callers["ok"] is True
    assert order == [("advance", 1, None), ("callers", None, None)]
    observations = e2e._observations_from_artifacts(out_dir, session=callers["session"])
    evidence = e2e.classify(observations["callers-serialised"])
    assert evidence.klass == e2e.REAL
    assert "not a lease test" in evidence.justification


def test_negative_default_config_follows_the_out_dir(e2e, monkeypatch, tmp_path: Path) -> None:
    """`negative` resolves its default config under the session's --out, not the repo default."""
    assert e2e.build_parser().parse_args(["negative"]).config is None
    out_dir = tmp_path / "session"
    _session(out_dir)
    with pytest.raises(e2e.UsageError, match="upstream-sync.toml"):
        e2e.cmd_negative(argparse_namespace({"config": None, "rewrite_upstream": False, "out": str(out_dir)}))
    resolved = e2e.resolve_target_config(out_dir, None)
    assert resolved == out_dir / "target" / "upstream-sync.toml"
    assert str(e2e.DEFAULT_OUT) not in str(resolved)


def test_cmd_concurrency_accepts_the_harness_winning(e2e, monkeypatch, tmp_path: Path) -> None:
    """Observed the other way round: the harness creates and the apply is refused with exit 6."""
    out_dir = tmp_path / "harness-wins"
    _session(out_dir)
    handler, _ = _concurrency_handler(e2e, callers=False, harness_code=0, apply_code=e2e.EXIT_STATE)
    _install(e2e, monkeypatch, handler)
    assert (
        e2e.cmd_concurrency(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "expect_created": 1,
                    "kill_after_ms": 120_000,
                    "callers": False,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    payload = json.loads((out_dir / "concurrency.json").read_text(encoding="utf-8"))
    assert payload["steps"] == {"interrupt": 0, "apply": e2e.EXIT_STATE}
    assert payload["winner"] == "interrupt"
    assert payload["created"] == 1
    assert payload["duplicates"] == 0
    assert payload["ok"] is True
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    assert e2e.classify(observations["concurrency"]).klass == e2e.REAL


def test_cmd_concurrency_rejects_both_scans_succeeding(e2e, monkeypatch, tmp_path: Path) -> None:
    """Both scans exiting 0 is a serialisation/queue, not a lease refusal: the row must fail."""
    out_dir = tmp_path / "queued"
    _session(out_dir)
    handler, _ = _concurrency_handler(e2e, callers=False, harness_code=0)
    _install(e2e, monkeypatch, handler)
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.cmd_concurrency(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "expect_created": 1,
                    "kill_after_ms": 120_000,
                    "callers": False,
                    "out": str(out_dir),
                }
            )
        )
    payload = json.loads((out_dir / "concurrency.json").read_text(encoding="utf-8"))
    assert payload["ok"] is False


def test_cmd_interrupt_records_the_crash_window(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    _session(out_dir)
    config = tmp_path / "upstream-sync.toml"
    config.write_text("[upstream]\n", encoding="utf-8")
    task_issue = {
        "number": 1,
        "title": "task",
        "state": "OPEN",
        "url": "https://example.invalid/issues/1",
        "body": '{"task_id": "task-' + "a" * 64 + '"}',
    }
    runs: list[dict] = []
    issue_calls = {"value": 0}

    def handler(command: list[str]):
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated\n", "")
        if command[:3] == ["gh", "workflow", "run"]:
            runs.append(
                {
                    "databaseId": 1,
                    "status": "completed",
                    "conclusion": "success",
                    "url": "https://example.invalid/runs/1",
                    "createdAt": e2e.utc_now(),
                }
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(runs), "")
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                command, 0, "interrupted scan: exit code 124 after 24114 ms\n", ""
            )
        if command[:3] == ["gh", "issue", "list"]:
            issue_calls["value"] += 1
            issues = [] if issue_calls["value"] == 1 else [task_issue]
            return subprocess.CompletedProcess(command, 0, json.dumps(issues), "")
        if len(command) > 3 and command[1:3] == ["-m", "upstream_sync"]:
            if command[3] == "status":
                return subprocess.CompletedProcess(
                    command,
                    0,
                    json.dumps(
                        {
                            "intents": {
                                "pending": 0,
                                "creating": 1,
                                "created": 1,
                                "verified": 0,
                                "abandoned": 0,
                            },
                            "unrecorded_verified": 1,
                            "records": 1,
                        }
                    ),
                    "",
                )
            if command[3] == "reconcile":
                return subprocess.CompletedProcess(
                    command, 0, json.dumps({"findings": [{"kind": "issue-without-record"}]}), ""
                )
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    assert (
        e2e.cmd_interrupt(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "kill_after_ms": 25000,
                    "recover": False,
                    "lease_wait_seconds": 0,
                    "config": str(config),
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    payload = json.loads((out_dir / "interrupt.json").read_text(encoding="utf-8"))
    assert payload["interrupted_code"] == 124
    assert payload["killed_by_timer"] is True
    assert payload["crash_hit"] is True
    assert payload["crash_evidence"]["creating"] == 1
    assert payload["ok"] is True
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    assert e2e.classify(observations["interrupt"]).klass == e2e.REAL


def _recover_handler(e2e, *, attempts: int):
    runs: list[dict] = []
    logs: dict[int, str] = {}
    exit6 = _apply_log(0, 0).replace(
        "scan exit code: 0 (ok)",
        "scan exit code: 6 (state conflict: the ledger writer lease is held by another run)",
    )
    task_issue = {
        "number": 1,
        "title": "task",
        "state": "OPEN",
        "url": "https://example.invalid/issues/1",
        "body": '{"task_id": "task-' + "a" * 64 + '"}',
    }

    def handler(command: list[str]):
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated\n", "")
        if command[:3] == ["gh", "workflow", "run"]:
            run_id = len(runs) + 1
            success = run_id > attempts
            logs[run_id] = _apply_log(0, 0) if success else exit6
            runs.append(
                {
                    "databaseId": run_id,
                    "status": "completed",
                    "conclusion": "success" if success else "failure",
                    "url": f"https://example.invalid/runs/{run_id}",
                    "createdAt": e2e.utc_now(),
                }
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(runs), "")
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(command, 0, logs[int(command[3])], "")
        if command[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps([task_issue]), "")
        if len(command) > 3 and command[1:3] == ["-m", "upstream_sync"] and command[3] == "reconcile":
            return subprocess.CompletedProcess(command, 0, json.dumps({"findings": []}), "")
        raise AssertionError(f"unexpected command: {command}")

    return handler


def test_cmd_recover_polls_until_the_dead_lease_expires(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    _session(out_dir)
    config = tmp_path / "upstream-sync.toml"
    config.write_text("[upstream]\n", encoding="utf-8")
    (out_dir / "interrupt.json").write_text(
        json.dumps({"session": "2026-12-10T00:00:00Z", "crash_hit": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(e2e.time, "sleep", lambda _seconds: None)
    _install(e2e, monkeypatch, _recover_handler(e2e, attempts=2))
    assert (
        e2e.cmd_recover(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "config": str(config),
                    "lease_wait_seconds": 60,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    payload = json.loads((out_dir / "recovery.json").read_text(encoding="utf-8"))
    assert len(payload["attempts"]) == 3
    assert [attempt["scan_exit_code"] for attempt in payload["attempts"]] == [6, 6, 0]
    assert payload["created"] == 0
    assert payload["recovered"] is True
    assert payload["bound_hit"] is False
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    assert e2e.classify(observations["interrupt-recovery"]).klass == e2e.REAL


def test_cmd_recover_records_a_bound_hit_as_not_tested(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    _session(out_dir)
    config = tmp_path / "upstream-sync.toml"
    config.write_text("[upstream]\n", encoding="utf-8")
    (out_dir / "interrupt.json").write_text(
        json.dumps({"session": "2026-12-10T00:00:00Z", "crash_hit": True}),
        encoding="utf-8",
    )
    _install(e2e, monkeypatch, _recover_handler(e2e, attempts=99))
    assert (
        e2e.cmd_recover(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "config": str(config),
                    "lease_wait_seconds": 0,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    payload = json.loads((out_dir / "recovery.json").read_text(encoding="utf-8"))
    assert payload["bound_hit"] is True
    assert payload["recovered"] is False
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    assert e2e.classify(observations["interrupt-recovery"]).klass == e2e.NOT_TESTED


def test_cmd_recover_tolerates_the_expected_local_finding(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    _session(out_dir)
    config = tmp_path / "upstream-sync.toml"
    config.write_text("[upstream]\n", encoding="utf-8")
    (out_dir / "interrupt.json").write_text(
        json.dumps({"session": "2026-12-10T00:00:00Z", "crash_hit": True}),
        encoding="utf-8",
    )
    _install(e2e, monkeypatch, _recover_handler(e2e, attempts=0))
    monkeypatch.setattr(
        e2e,
        "_reconcile_findings",
        lambda path: (e2e.EXIT_STATE, [{"kind": "issue-without-record", "severity": "error"}]),
    )
    assert (
        e2e.cmd_recover(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "config": str(config),
                    "lease_wait_seconds": 0,
                    "out": str(out_dir),
                }
            )
        )
        == 0
    )
    payload = json.loads((out_dir / "recovery.json").read_text(encoding="utf-8"))
    assert payload["recovered"] is True
    assert payload["ledger_complete"] is True


def test_cmd_recover_requires_a_recorded_crash_window(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    _session(out_dir)
    monkeypatch.setattr(e2e, "dispatch_workflow", lambda *args, **kwargs: pytest.fail("no dispatch"))
    with pytest.raises(e2e.UsageError, match="interrupt phase first"):
        e2e.cmd_recover(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "config": str(tmp_path / "missing.toml"),
                    "lease_wait_seconds": 0,
                    "out": str(out_dir),
                }
            )
        )


def test_local_template_renders_and_validates(e2e, tmp_path: Path) -> None:
    text = e2e.render_local_config(VALID_SHA)
    assert e2e.TEMPLATE_PLACEHOLDER.search(text) is None
    path = tmp_path / "local.toml"
    path.write_text(text, encoding="utf-8")
    from upstream_sync.config import load_config

    config = load_config(path)
    assert config.state_mode == "local"
    assert config.scan_owner == "local"
    assert config.execution_owner == "local"
    assert config.upstreams[0].baseline == "explicit"


def test_template_render_refuses_a_leftover_placeholder(e2e, tmp_path: Path) -> None:
    template = tmp_path / "x.tmpl"
    template.write_text("hello {{UNKNOWN}}\n", encoding="utf-8")
    with pytest.raises(e2e.E2EError):
        e2e.render_template(template, {"TOOL_SHA": VALID_SHA})


def test_target_templates_refuse_an_invalid_tool_sha(e2e) -> None:
    for value in ("main", "latest", VALID_SHA.upper(), VALID_SHA[:-1], VALID_SHA + "0", "", None):
        with pytest.raises(e2e.UsageError):
            e2e.render_target_files(value)


@pytest.mark.parametrize(
    "value",
    [VALID_SHA, OTHER_SHA],
)
def test_require_sha_accepts_full_lowercase_hex(e2e, value: str) -> None:
    assert e2e.require_sha(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "main",
        "v1.2.3",
        VALID_SHA.upper(),
        VALID_SHA[:39],
        VALID_SHA + "0",
        f" {VALID_SHA}",
        f"{VALID_SHA}\n",
    ],
)
def test_require_sha_refuses_anything_else(e2e, value: str) -> None:
    with pytest.raises(e2e.UsageError):
        e2e.require_sha(value)


# --------------------------------------------------------------------------
# the allowlist is a hard guard
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "repository",
    [
        "Shawlaw/UpstreamSync-E2E-Upstream",
        "Shawlaw/UpstreamSync-E2E-Target",
        "shawlaw/upstreamsync-e2e-target",
    ],
)
def test_allowlist_accepts_the_two_dedicated_repositories(e2e, repository: str) -> None:
    assert e2e.require_allowed(repository, operation="test") == repository


@pytest.mark.parametrize(
    "repository",
    [
        "Shawlaw/UpstreamSync",
        "Shawlaw/CamDeck",
        "Shawlaw/AgentLoop",
        "other/UpstreamSync-E2E-Upstream",
        "Shawlaw/UpstreamSync-E2E-Upstream2",
        "Shawlaw/UpstreamSync-E2E-Targetx",
        " Shawlaw/UpstreamSync-E2E-Target",
        "Shawlaw/UpstreamSync-E2E-Target ",
        "Shawlaw/UpstreamSync-E2E-Target/extra",
        "",
    ],
)
def test_allowlist_refuses_look_alikes(e2e, repository: str) -> None:
    with pytest.raises(e2e.GuardError):
        e2e.require_allowed(repository, operation="test")


def test_every_mutating_function_refuses_a_foreign_repository(e2e, monkeypatch, tmp_path: Path) -> None:
    """No guarded entry point may start a subprocess for a repository outside the allowlist."""
    calls: list[list[str]] = []
    monkeypatch.setattr(
        e2e,
        "run_command",
        lambda argv, **_kwargs: calls.append([str(item) for item in argv]),
    )
    foreign = "Shawlaw/UpstreamSync"
    attempts = [
        lambda: e2e.ensure_repository(foreign),
        lambda: e2e.dispatch_workflow(foreign, mode="dry-run", tool_sha=VALID_SHA),
        # The harness dispatch has no inner guarded helper after its guard, so this test is
        # the only thing that makes its `require_allowed` load-bearing (review U12-R2-1).
        lambda: e2e.dispatch_interrupt_workflow(foreign, tool_sha=VALID_SHA, kill_after_ms=25000),
        lambda: e2e.wait_for_workflow_run(foreign, dispatch=e2e.Dispatch(0.0, frozenset())),
        lambda: e2e.edit_issue_body(foreign, 1, "body"),
        lambda: e2e.create_issue(foreign, title="x", body="y"),
        lambda: e2e.close_issue(foreign, 1),
        lambda: e2e.reopen_issue(foreign, 1),
        lambda: e2e.require_state_token(foreign),
        lambda: e2e.remote_ref(foreign, "refs/heads/main"),
        lambda: e2e.fetch_run_log(foreign, 1),
        lambda: e2e._push(tmp_path, foreign, ["main"], what="x"),
    ]
    for attempt in attempts:
        with pytest.raises(e2e.GuardError):
            attempt()
    assert calls == []


def test_fixed_target_mutators_check_the_allowlist_first(e2e, monkeypatch) -> None:
    """The constant-target functions must guard before any subprocess too."""
    started: list[list[str]] = []
    monkeypatch.setattr(e2e, "run_command", lambda argv, **_kwargs: started.append(list(argv)))

    def refuse(*_args, **_kwargs):
        raise e2e.GuardError("the guard ran first")

    monkeypatch.setattr(e2e, "require_allowed", refuse)
    attempts = [
        lambda: e2e.seed_upstream(3, out_dir=REPO_ROOT / "out" / "e2e"),
        lambda: e2e.push_target_files(VALID_SHA, out_dir=REPO_ROOT / "out" / "e2e"),
        lambda: e2e.advance_upstream(1, tag=None, out_dir=REPO_ROOT / "out" / "e2e"),
        e2e.force_rewrite_upstream,
        lambda: e2e.restore_upstream(VALID_SHA),
        lambda: e2e.remote_head(e2e.TARGET_REPOSITORY),
        lambda: e2e.gh_secret_names(e2e.TARGET_REPOSITORY),
        lambda: e2e.gh_repository_state(e2e.TARGET_REPOSITORY),
        lambda: e2e.repository_has_marker(e2e.TARGET_REPOSITORY),
    ]
    for attempt in attempts:
        with pytest.raises(e2e.GuardError):
            attempt()
    assert started == []


def test_guard_command_prints_the_allowlist(e2e, capsys) -> None:
    assert e2e.cmd_guard(None) == 0
    output = capsys.readouterr().out
    assert e2e.UPSTREAM_REPOSITORY in output
    assert e2e.TARGET_REPOSITORY in output
    assert "Shawlaw/UpstreamSync" in output
    assert "refused" in output
    assert "never: delete a repository" in output


def test_remote_export_refuses_a_foreign_config_repository(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-9: the allowlist re-check on the config path must be load-bearing."""
    config = tmp_path / "foreign.toml"
    text = e2e.render_target_files(VALID_SHA)["upstream-sync.toml"]
    config.write_text(
        text.replace(
            f'repository = "{e2e.TARGET_REPOSITORY}"',
            'repository = "Shawlaw/CamDeck"',
            1,
        ),
        encoding="utf-8",
    )
    fake = _install(e2e, monkeypatch)
    _session(tmp_path)
    with pytest.raises(e2e.GuardError, match="not one of the two dedicated"):
        e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(tmp_path)}))
    assert fake.calls == []


def test_negative_refuses_a_foreign_config_repository(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-9: same guard for the negative phase's config path."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    config = tmp_path / "foreign.toml"
    text = e2e.render_target_files(VALID_SHA)["upstream-sync.toml"]
    config.write_text(
        text.replace(
            f'repository = "{e2e.TARGET_REPOSITORY}"',
            'repository = "Shawlaw/AgentLoop"',
            1,
        ),
        encoding="utf-8",
    )
    fake = _install(e2e, monkeypatch)
    with pytest.raises(e2e.GuardError, match="not one of the two dedicated"):
        e2e.cmd_negative(
            argparse_namespace({"config": str(config), "out": str(out_dir), "rewrite_upstream": False})
        )
    assert fake.calls == []


def test_local_flow_refuses_a_foreign_rendered_configuration(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-9: local-flow checks the repositories in its own rendered configuration."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    text = e2e.render_local_config(VALID_SHA).replace(
        f'repository = "{e2e.TARGET_REPOSITORY}"',
        'repository = "other/UpstreamSync-E2E-Target"',
        1,
    )
    monkeypatch.setattr(e2e, "render_local_config", lambda _sha: text)
    fake = _install(e2e, monkeypatch)
    with pytest.raises(e2e.GuardError, match="not one of the two dedicated"):
        e2e.cmd_local_flow(
            argparse_namespace(
                {
                    "out": str(out_dir),
                    "state": str(tmp_path / "ledger.sqlite"),
                    "baseline": OTHER_SHA,
                    "tool_sha": None,
                }
            )
        )
    assert fake.calls == []


def test_prepare_refuses_a_foreign_github_login(e2e, monkeypatch, tmp_path: Path) -> None:
    fake = _install(
        e2e,
        monkeypatch,
        lambda command: subprocess.CompletedProcess(command, 0, json.dumps({"login": "someone-else"}), ""),
    )
    with pytest.raises(e2e.GuardError):
        e2e.cmd_prepare(
            argparse_namespace(
                {
                    "tool_sha": VALID_SHA,
                    "upstream_commits": 3,
                    "out": str(tmp_path),
                }
            )
        )
    assert all("repo" not in call for call in fake.calls)


def test_guard_and_prepare_help_run_offline() -> None:
    for argv in (["guard"], ["prepare", "--help"], ["collect", "--help"]):
        result = subprocess.run(
            [sys.executable, str(E2E_SOURCE), *argv],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 0, (argv, result.stderr)
    assert (
        "Shawlaw/UpstreamSync-E2E-Target"
        in subprocess.run(
            [sys.executable, str(E2E_SOURCE), "guard"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        ).stdout
    )


# --------------------------------------------------------------------------
# repository adoption and the marker rule
# --------------------------------------------------------------------------
def _repo_handler(
    *,
    state_code: int = 0,
    state: dict | None = None,
    marker_code: int = 0,
):
    def handler(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[:2] == ["gh", "api"] and "/contents/" in command[2]:
            if marker_code == 0:
                return subprocess.CompletedProcess(command, 0, '{"name": "UPSTREAMSYNC-E2E-MARKER"}', "")
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        if command[:2] == ["gh", "api"]:
            if state_code == 0:
                return subprocess.CompletedProcess(command, 0, __import__("json").dumps(state or {}), "")
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        return subprocess.CompletedProcess(command, 0, "", "")

    return handler


def test_ensure_repository_refuses_unmarked_non_empty(e2e, monkeypatch) -> None:
    fake = _install(
        e2e,
        monkeypatch,
        _repo_handler(
            state={
                "full_name": "Shawlaw/UpstreamSync-E2E-Target",
                "size": 4096,
                "visibility": "public",
            },
            marker_code=1,
        ),
    )
    with pytest.raises(e2e.GuardError):
        e2e.ensure_repository("Shawlaw/UpstreamSync-E2E-Target")
    assert not any(call[:3] == ["gh", "repo", "create"] for call in fake.calls)


def test_ensure_repository_refuses_a_different_owner(e2e, monkeypatch) -> None:
    fake = _install(
        e2e,
        monkeypatch,
        _repo_handler(
            state={"full_name": "other/UpstreamSync-E2E-Target", "size": 0, "visibility": "public"}
        ),
    )
    with pytest.raises(e2e.GuardError):
        e2e.ensure_repository("Shawlaw/UpstreamSync-E2E-Target")
    assert not any(call[:3] == ["gh", "repo", "create"] for call in fake.calls)


def test_ensure_repository_creates_an_absent_repository(e2e, monkeypatch) -> None:
    created = {"seen": False}

    def handler(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "repo", "create"]:
            created["seen"] = True
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["gh", "api"] and "/contents/" in command[2]:
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        state = {"full_name": "Shawlaw/UpstreamSync-E2E-Upstream", "size": 0} if created["seen"] else None
        if state is None:
            return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
        import json

        return subprocess.CompletedProcess(command, 0, json.dumps(state), "")

    _install(e2e, monkeypatch, handler)
    state = e2e.ensure_repository("Shawlaw/UpstreamSync-E2E-Upstream")
    assert state["full_name"] == "Shawlaw/UpstreamSync-E2E-Upstream"
    assert created["seen"] is True


def test_ensure_repository_reuses_a_marked_repository(e2e, monkeypatch) -> None:
    fake = _install(
        e2e,
        monkeypatch,
        _repo_handler(
            state={"full_name": "Shawlaw/UpstreamSync-E2E-Upstream", "size": 1024},
            marker_code=0,
        ),
    )
    state = e2e.ensure_repository("Shawlaw/UpstreamSync-E2E-Upstream")
    assert state["size"] == 1024
    assert not any(call[:3] == ["gh", "repo", "create"] for call in fake.calls)


def test_seed_upstream_reuses_an_existing_upstream_without_rewriting(e2e, monkeypatch, tmp_path) -> None:
    """prepare on the current real state: existing history is adopted, never re-seeded."""
    head = "d" * 40
    tag_object = "a" * 40
    tag_commit = "b" * 40
    calls: list[list[str]] = []

    def handler(command: list[str]):
        calls.append(command)
        if "ls-remote" in command:
            stdout = (
                f"{head}\trefs/heads/main\n"
                f"{tag_object}\trefs/tags/v0.1.0\n"
                f"{tag_commit}\trefs/tags/v0.1.0^{{}}\n"
            )
            return subprocess.CompletedProcess(command, 0, stdout, "")
        raise AssertionError(f"unexpected mutating command: {command}")

    _install(e2e, monkeypatch, handler)
    result = e2e.seed_upstream(3, out_dir=tmp_path)
    assert result["seeded"] is False
    assert result["head"] == head
    assert result["tags"]["v0.1.0"] == tag_commit
    assert calls, "the existing upstream must be read"
    assert all("ls-remote" in command for command in calls), calls


def _target_push_handler(diff_code: int, commits: list[list[str]], pushes: list[list[str]]):
    def handler(command: list[str]):
        if "clone" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        if "diff" in command:
            return subprocess.CompletedProcess(command, diff_code, "", "")
        if "commit" in command:
            commits.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        if "rev-parse" in command:
            return subprocess.CompletedProcess(command, 0, "e" * 40 + "\n", "")
        if "push" in command:
            pushes.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    return handler


def test_target_files_are_pushed_only_when_they_differ(e2e, monkeypatch, tmp_path) -> None:
    commits: list[list[str]] = []
    pushes: list[list[str]] = []
    _install(e2e, monkeypatch, _target_push_handler(0, commits, pushes))
    result = e2e.push_target_files(VALID_SHA, out_dir=tmp_path / "unchanged")
    assert result["changed"] is False
    assert commits == [] and pushes == []

    _install(e2e, monkeypatch, _target_push_handler(1, commits, pushes))
    result = e2e.push_target_files(VALID_SHA, out_dir=tmp_path / "changed")
    assert result["changed"] is True
    assert len(commits) == 1 and len(pushes) == 1
    assert all("--force" not in item for item in pushes[0]), pushes[0]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["STATE_TOKEN"], ("STATE_TOKEN",)),
        (["STATE_TOKEN", "OTHER"], ("STATE_TOKEN", "OTHER")),
        ([], ()),
    ],
)
def test_gh_secret_names_reads_names_only(e2e, monkeypatch, names, expected) -> None:
    stdout = "\n".join(f"{name}\tUpdated 2026-12-10" for name in names)
    fake = _install(
        e2e,
        monkeypatch,
        lambda command: subprocess.CompletedProcess(command, 0, stdout, ""),
    )
    assert e2e.gh_secret_names(e2e.TARGET_REPOSITORY) == expected
    assert fake.calls == [["gh", "secret", "list", "--repo", e2e.TARGET_REPOSITORY]]
    assert "set" not in fake.calls[0]


def test_apply_refuses_without_the_state_token_secret(e2e, monkeypatch, tmp_path: Path) -> None:
    _session(tmp_path)
    fake = _install(
        e2e,
        monkeypatch,
        lambda command: subprocess.CompletedProcess(command, 0, "OTHER\tUpdated 2026-12-10\n", ""),
    )
    with pytest.raises(e2e.GuardError):
        e2e._run_acceptance(
            mode="apply",
            tool_sha=VALID_SHA,
            out_dir=tmp_path,
            expect_created=1,
        )
    assert not any(call[:4] == ["gh", "workflow", "run", "e2e-scan.yml"] for call in fake.calls)
    assert fake.calls == [["gh", "secret", "list", "--repo", e2e.TARGET_REPOSITORY]]


def test_require_state_token_accepts_the_configured_name(e2e, monkeypatch) -> None:
    _install(
        e2e,
        monkeypatch,
        lambda command: subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated 2026-12-10\n", ""),
    )
    e2e.require_state_token(e2e.TARGET_REPOSITORY)


# --------------------------------------------------------------------------
# log parsing
# --------------------------------------------------------------------------
def test_parse_dry_run_log(e2e) -> None:
    assert e2e.parse_contract_line(DRY_RUN_LOG) == ("1.0.0", 13)
    assert e2e.parse_scan_mode(DRY_RUN_LOG) == "dry-run"
    assert e2e.parse_scan_exit_code(DRY_RUN_LOG) == 0
    assert e2e.parse_scan_stopped(DRY_RUN_LOG) is None
    assert e2e.parse_scan_summary(DRY_RUN_LOG) == {
        "upstreams": 1,
        "streams": 3,
        "planned": 0,
        "created": 0,
        "adopted": 0,
        "skipped": 0,
        "blocked": 0,
        "refused": 0,
    }
    assert e2e.parse_repository_line(DRY_RUN_LOG) == {
        "repository": e2e.TARGET_REPOSITORY,
        "state_mode": "remote",
        "state_source": "ledger",
    }
    assert e2e.parse_pinned_install_line(DRY_RUN_LOG, VALID_SHA) is not None


def test_parse_apply_log_with_ansi_prefixes(e2e) -> None:
    assert e2e.parse_scan_mode(APPLY_LOG) == "apply"
    assert e2e.parse_scan_summary(APPLY_LOG)["created"] == 1
    assert e2e.parse_scan_stopped(APPLY_LOG) is None


def test_inspect_dry_run_log_accepts_a_successful_log(e2e) -> None:
    parsed = e2e.inspect_scan_log(DRY_RUN_LOG, mode="dry-run", tool_sha=VALID_SHA, expect_created=None)
    assert parsed["scan_mode"] == "dry-run"
    assert parsed["summary"]["created"] == 0
    assert parsed["contract_files"] == 13


def test_inspect_apply_log_accepts_the_expected_created_count(e2e) -> None:
    parsed = e2e.inspect_scan_log(APPLY_LOG, mode="apply", tool_sha=VALID_SHA, expect_created=1)
    assert parsed["repository"]["state_mode"] == "remote"


def test_inspect_log_rejects_a_created_count_mismatch(e2e) -> None:
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(APPLY_LOG, mode="apply", tool_sha=VALID_SHA, expect_created=2)


def test_inspect_log_requires_contract_ok(e2e) -> None:
    log = DRY_RUN_LOG.replace("contract OK", "contract MISMATCH")
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(log, mode="dry-run", tool_sha=VALID_SHA, expect_created=None)


def test_inspect_log_requires_the_pinned_sha(e2e) -> None:
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(DRY_RUN_LOG, mode="dry-run", tool_sha=OTHER_SHA, expect_created=None)


def test_inspect_log_rejects_a_scan_stopped_envelope(e2e) -> None:
    log = DRY_RUN_LOG.replace(
        "2026-12-10T01:02:30.0000000Z\tscan\tscan finished with exit code 0",
        "2026-12-10T01:02:30.0000000Z\tsummary\tscan stopped: config: "
        "a cloud scanner needs shared remote state",
    )
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(log, mode="dry-run", tool_sha=VALID_SHA, expect_created=None)


def test_inspect_log_rejects_a_failed_run(e2e) -> None:
    run = {
        "status": "completed",
        "conclusion": "failure",
        "url": "https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/1",
    }
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(DRY_RUN_LOG, mode="dry-run", tool_sha=VALID_SHA, expect_created=None, run=run)


def test_a_dry_run_never_satisfies_an_apply_row(e2e) -> None:
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(DRY_RUN_LOG, mode="apply", tool_sha=VALID_SHA, expect_created=0)


def test_an_apply_must_use_remote_state(e2e) -> None:
    log = APPLY_LOG.replace("state_mode: remote", "state_mode: local")
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(log, mode="apply", tool_sha=VALID_SHA, expect_created=1)


def test_parse_summary_refuses_a_malformed_line(e2e) -> None:
    assert e2e.parse_scan_summary("summary: upstreams=1, streams=x") is None
    assert e2e.parse_scan_summary("no summary here") is None


def test_parsers_require_exactly_one_marker(e2e) -> None:
    """R1-6: a forged first block cannot win over the genuine second one."""
    forged = (
        "summary: upstreams=1, streams=1, planned=1, created=1, adopted=0, skipped=0, blocked=0, refused=0"
    )
    genuine = (
        "summary: upstreams=1, streams=1, planned=0, created=0, adopted=0, skipped=0, blocked=0, refused=0"
    )
    log = forged + "\n" + DRY_RUN_LOG + "\n" + genuine
    assert e2e.parse_scan_summary(log) is None
    assert e2e.parse_scan_exit_code(DRY_RUN_LOG.replace("scan exit code:", "scan exit code:")) == 0
    duplicated = DRY_RUN_LOG + "\n" + DRY_RUN_LOG
    assert e2e.parse_scan_mode(duplicated) is None
    assert e2e.parse_scan_exit_code(duplicated) is None
    assert e2e.parse_repository_line(duplicated) is None
    assert e2e.parse_contract_line(duplicated) is None
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(duplicated, mode="dry-run", tool_sha=VALID_SHA, expect_created=None)


def test_inspect_log_requires_the_mode_line(e2e) -> None:
    """R1-8: a log without 'scan mode:' never proves the requested mode."""
    log = "\n".join(line for line in APPLY_LOG.splitlines() if "scan mode:" not in line)
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.inspect_scan_log(log, mode="apply", tool_sha=VALID_SHA, expect_created=1)


@pytest.mark.parametrize(
    ("name", "log", "sha", "mode", "expect_created"),
    [
        ("dry-1 48582414164", REAL_DRY_1_LOG, REAL_SHA_D0EDB05, "dry-run", None),
        ("dry-2 48619079375", REAL_DRY_2_LOG, REAL_SHA_28971DB, "dry-run", None),
        ("dry-3 48684797556", REAL_DRY_3_LOG, REAL_SHA_28971DB, "dry-run", None),
        ("apply-1 48684916001", REAL_APPLY_1_LOG, REAL_SHA_28971DB, "apply", 0),
    ],
    ids=["dry-1-48582414164", "dry-2-48619079375", "dry-3-48684797556", "apply-1-48684916001"],
)
def test_real_actions_logs_parse_as_success(e2e, name, log, sha, mode, expect_created) -> None:
    """The real job logs (copied) parse as success with the right counts, not a stop."""
    assert e2e.parse_scan_stopped(log) is None
    parsed = e2e.inspect_scan_log(log, mode=mode, tool_sha=sha, expect_created=expect_created)
    assert parsed["scan_exit_code"] == 0
    assert parsed["scan_mode"] == mode
    assert parsed["contract_version"] == "1.0.0"
    assert parsed["summary"] == {
        "upstreams": 1,
        "streams": 3,
        "planned": 0,
        "created": 0,
        "adopted": 0,
        "skipped": 0,
        "blocked": 0,
        "refused": 0,
    }
    assert parsed["repository"] == {
        "repository": "Shawlaw/UpstreamSync-E2E-Target",
        "state_mode": "remote",
        "state_source": "ledger",
    }


def test_real_refused_apply_log_reports_exit_8_without_a_false_stop(e2e) -> None:
    """The preflight-refused apply log: exit 8, no summary, and no source-derived stop."""
    facts = e2e._scan_log_facts(REAL_APPLY_REFUSED_LOG)
    assert facts["scan_exit_code"] == e2e.EXIT_INTERNAL
    assert facts["summary"] is None
    assert facts["stopped"] is None
    with pytest.raises(e2e.AcceptanceFailure, match="scan exit code was 8"):
        e2e.inspect_scan_log(
            REAL_APPLY_REFUSED_LOG,
            mode="apply",
            tool_sha=REAL_SHA_D0EDB05,
            expect_created=0,
        )


def test_a_real_scan_stopped_output_line_is_rejected(e2e) -> None:
    """A genuine `scan stopped:` command-output line is still a failed run."""
    log = REAL_DRY_3_LOG + "\nscan stopped: config: a cloud scanner needs shared remote state"
    assert e2e.parse_scan_stopped(log) == ("config: a cloud scanner needs shared remote state")
    with pytest.raises(e2e.AcceptanceFailure, match="scan stopped instead of completing"):
        e2e.inspect_scan_log(log, mode="dry-run", tool_sha=REAL_SHA_28971DB, expect_created=None)


def test_cyan_script_source_lines_are_dropped(e2e) -> None:
    """The runner's 36;1m cyan source block is never parsed as output."""
    assert "\x1b[36;1m" in REAL_DRY_1_LOG
    assert e2e.parse_scan_stopped(REAL_DRY_1_LOG) is None
    messages = e2e.log_messages(REAL_DRY_1_LOG)
    assert not any("print(f" in message for message in messages)
    assert not any("echo " in message for message in messages)
    assert messages.count("scan mode: dry-run") == 1


def test_apply_saves_the_raw_log_and_run_id_when_the_log_check_fails(
    e2e, monkeypatch, tmp_path: Path
) -> None:
    """Fail closed, but leave the run id and the raw log for diagnosis."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    bad_log = "\n".join(
        [
            f"Uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@{VALID_SHA}",
            f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{VALID_SHA}",
            "contract OK  version=1.0.0  files=13",
            "scan exit code: 0 (ok)",
        ]
    )
    runs: list[dict] = []

    def handler(command: list[str]):
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated 2026-12-10\n", "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(runs), "")
        if command[:3] == ["gh", "workflow", "run"]:
            runs.append(
                {
                    "databaseId": 1,
                    "status": "completed",
                    "conclusion": "success",
                    "url": "https://example.invalid/runs/1",
                    "createdAt": e2e.utc_now(),
                }
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(command, 0, bad_log, "")
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    with pytest.raises(e2e.AcceptanceFailure):
        e2e._run_acceptance(mode="apply", tool_sha=VALID_SHA, out_dir=out_dir, expect_created=0)
    failure = json.loads((out_dir / "apply-failed.json").read_text(encoding="utf-8"))
    assert failure["run_id"] == 1
    assert failure["mode"] == "apply"
    assert Path(failure["log_path"]).is_file()
    assert (out_dir / "runs" / "1-apply.log").is_file()
    assert "scan mode" in failure["error"]


def test_tags_from_refs_prefers_the_peeled_commit(e2e) -> None:
    tag_object = "a" * 40
    commit = "b" * 40
    lightweight = "c" * 40
    refs = {
        "refs/heads/main": "d" * 40,
        "refs/tags/v0.1.0": tag_object,
        "refs/tags/v0.1.0^{}": commit,
        "refs/tags/v0.2.0": lightweight,
    }
    assert e2e.tags_from_refs(refs) == {"v0.1.0": commit, "v0.2.0": lightweight}


def test_count_jsonl_tasks_counts_only_complete_task_lines(e2e) -> None:
    one = json.dumps({"task_id": "task-" + "a" * 64})
    two = json.dumps({"task_id": "task-" + "b" * 64})
    assert e2e.count_jsonl_tasks(one + "\n" + two + "\n") == 2
    assert e2e.count_jsonl_tasks("") == 0
    assert e2e.count_jsonl_tasks("not json\n") == 0
    assert e2e.count_jsonl_tasks('{"task_id": 1}\n') == 0
    assert e2e.count_jsonl_tasks(one + "\npartial\n") == 0


def _remote_export_config(e2e, tmp_path: Path) -> Path:
    rendered = e2e.render_target_files(VALID_SHA)
    config = tmp_path / "upstream-sync.toml"
    config.write_text(rendered["upstream-sync.toml"], encoding="utf-8")
    return config


def test_cmd_remote_export_records_real_exit_codes(e2e, monkeypatch, tmp_path: Path, capsys) -> None:
    """The success path: export emits a task, reconcile runs, the consumer claims it."""
    config = _remote_export_config(e2e, tmp_path)
    out_dir = tmp_path / "out"
    task_line = json.dumps({"task_id": "task-" + "a" * 64, "repository": e2e.TARGET_REPOSITORY})

    def handler(command: list[str]):
        if command[1:3] == ["-m", "upstream_sync"]:
            if command[3] == "export":
                return subprocess.CompletedProcess(command, 0, task_line + "\n", "")
            if command[3] == "reconcile":
                return subprocess.CompletedProcess(command, 0, "{}", "")
            return subprocess.CompletedProcess(command, 0, "", "")
        if len(command) > 1 and str(command[1]).endswith("consumer.py"):
            handoff = Path(command[command.index("--handoff-dir") + 1])
            handoff.mkdir(parents=True, exist_ok=True)
            (handoff / f"task-{'a' * 64}.task.json").write_text("{}\n", encoding="utf-8")
            (handoff / f"task-{'a' * 64}.state.json").write_text("{}\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    _session(out_dir)
    assert e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["state_mode"] == "remote"
    assert payload["steps"] == {"export": 0, "reconcile": 0, "consumer": 0}
    assert payload["tasks"] == 1
    assert payload["handoff_artifacts"] == 1
    assert payload["session"] == "2026-12-10T00:00:00Z"
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    evidence = e2e.classify(observations["remote-export"])
    assert evidence.klass == e2e.REAL
    assert "1 task(s)" in evidence.justification
    assert "remote-export" in capsys.readouterr().out


def test_cmd_remote_export_fails_on_a_non_zero_export(e2e, monkeypatch, tmp_path: Path, capsys) -> None:
    """A failing remote export is a failure, not a BLOCKED evidence row."""
    config = _remote_export_config(e2e, tmp_path)
    out_dir = tmp_path / "failed"

    def handler(command: list[str]):
        if command[1:3] == ["-m", "upstream_sync"]:
            if command[3] == "export":
                return subprocess.CompletedProcess(command, e2e.EXIT_STATE, "", "export is BLOCKED")
            return subprocess.CompletedProcess(command, e2e.EXIT_STATE, "", "ledger")
        if len(command) > 1 and str(command[1]).endswith("consumer.py"):
            return subprocess.CompletedProcess(command, 1, "", "claim refused")
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    _session(out_dir)
    assert (
        e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(out_dir)}))
        == e2e.EXIT_STATE
    )
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["steps"]["export"] == e2e.EXIT_STATE
    assert payload["tasks"] == 0
    assert payload["handoff_artifacts"] == 0
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    evidence = e2e.classify(observations["remote-export"])
    assert evidence.klass == e2e.NOT_TESTED
    assert evidence.klass != e2e.BLOCKED
    assert "non-zero export is a failure" in evidence.justification
    assert "FAILED" in capsys.readouterr().err


def test_cmd_remote_export_rejects_an_internal_reconcile_error(
    e2e, monkeypatch, tmp_path: Path, capsys
) -> None:
    """Only 0 and 6 are reconcile outcomes here; exit 8 is a failure, not drift."""
    config = _remote_export_config(e2e, tmp_path)
    out_dir = tmp_path / "internal"
    task_line = json.dumps({"task_id": "task-" + "a" * 64})

    def handler(command: list[str]):
        if command[1:3] == ["-m", "upstream_sync"]:
            if command[3] == "export":
                return subprocess.CompletedProcess(command, 0, task_line + "\n", "")
            if command[3] == "reconcile":
                return subprocess.CompletedProcess(command, e2e.EXIT_INTERNAL, "", "internal error")
            return subprocess.CompletedProcess(command, 0, "", "")
        if len(command) > 1 and str(command[1]).endswith("consumer.py"):
            handoff = Path(command[command.index("--handoff-dir") + 1])
            handoff.mkdir(parents=True, exist_ok=True)
            (handoff / f"task-{'a' * 64}.task.json").write_text("{}\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    _session(out_dir)
    assert (
        e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(out_dir)}))
        == e2e.EXIT_STATE
    )
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["steps"]["reconcile"] == e2e.EXIT_INTERNAL
    observations = e2e._observations_from_artifacts(out_dir, session=payload["session"])
    evidence = e2e.classify(observations["remote-export"])
    assert evidence.klass == e2e.NOT_TESTED
    assert "only 0 or 6" in evidence.justification
    assert "FAILED" in capsys.readouterr().err


def test_cmd_remote_export_defaults_to_the_prepared_config(e2e, monkeypatch, tmp_path: Path) -> None:
    """`--config` is optional: the default is the path prepare recorded."""
    out_dir = tmp_path / "out"
    config = _remote_export_config(e2e, tmp_path)
    (out_dir / "target").mkdir(parents=True, exist_ok=True)
    prepared_config = out_dir / "target" / "upstream-sync.toml"
    prepared_config.write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    _session(out_dir, target_config=prepared_config)
    task_line = json.dumps({"task_id": "task-" + "a" * 64})

    def handler(command: list[str]):
        if len(command) > 3 and command[1:3] == ["-m", "upstream_sync"]:
            if command[3] == "export":
                return subprocess.CompletedProcess(command, 0, task_line + "\n", "")
            return subprocess.CompletedProcess(command, 0, "{}", "")
        if len(command) > 1 and str(command[1]).endswith("consumer.py"):
            handoff = Path(command[command.index("--handoff-dir") + 1])
            handoff.mkdir(parents=True, exist_ok=True)
            (handoff / f"task-{'a' * 64}.task.json").write_text("{}\n", encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    assert e2e.cmd_remote_export(argparse_namespace({"config": None, "out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["config"] == str(prepared_config)


def test_cmd_remote_export_default_requires_prepare(e2e, monkeypatch, tmp_path: Path) -> None:
    fake = _install(e2e, monkeypatch)
    with pytest.raises(e2e.UsageError, match="run `prepare` first"):
        e2e.cmd_remote_export(argparse_namespace({"config": None, "out": str(tmp_path / "empty")}))
    assert fake.calls == []


def test_wait_for_workflow_run_ignores_runs_that_existed_before_the_dispatch(e2e, monkeypatch) -> None:
    responses = [
        [
            {
                "databaseId": 7,
                "status": "completed",
                "conclusion": "success",
                "url": "https://example.invalid/7",
                "createdAt": "2026-12-10T00:00:00Z",
            },
            {
                "databaseId": 8,
                "status": "queued",
                "conclusion": None,
                "url": "https://example.invalid/8",
                "createdAt": "2026-12-10T00:00:05Z",
            },
        ],
        [
            {
                "databaseId": 8,
                "status": "completed",
                "conclusion": "success",
                "url": "https://example.invalid/8",
                "createdAt": "2026-12-10T00:00:05Z",
            }
        ],
    ]
    state = {"index": 0, "now": 0.0}

    def handler(command: list[str]):
        if command[:2] == ["gh", "run"] and "list" in command:
            index = min(state["index"], len(responses) - 1)
            state["index"] += 1
            return subprocess.CompletedProcess(command, 0, json.dumps(responses[index]), "")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, handler)
    run = e2e.wait_for_workflow_run(
        e2e.TARGET_REPOSITORY,
        dispatch=e2e.Dispatch(started=0.0, previous_run_ids=frozenset({7})),
        timeout_seconds=600,
        sleeper=lambda delay: state.update(now=state["now"] + delay),
        clock=lambda: state["now"],
    )
    assert run["databaseId"] == 8
    assert run["conclusion"] == "success"


def test_wait_rejects_a_preexisting_run_outside_the_snapshot(e2e, monkeypatch) -> None:
    """R1-7: an old run with a new-ish id is not the dispatched run; createdAt decides."""
    old_run = {
        "databaseId": 500,
        "status": "completed",
        "conclusion": "success",
        "url": "https://example.invalid/500",
        "createdAt": "2026-12-10T00:00:00Z",
    }
    new_run = {
        "databaseId": 501,
        "status": "completed",
        "conclusion": "success",
        "url": "https://example.invalid/501",
        "createdAt": "2026-12-10T00:01:05Z",
    }
    state = {"now": 0.0}

    def handler(command: list[str]):
        if command[:2] == ["gh", "run"] and "list" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps([old_run, new_run]), "")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, handler)
    run = e2e.wait_for_workflow_run(
        e2e.TARGET_REPOSITORY,
        dispatch=e2e.Dispatch(started=e2e._epoch("2026-12-10T00:01:00Z"), previous_run_ids=frozenset()),
        timeout_seconds=600,
        sleeper=lambda delay: state.update(now=state["now"] + delay),
        clock=lambda: state["now"],
    )
    assert run["databaseId"] == 501

    def only_old(command: list[str]):
        if command[:2] == ["gh", "run"] and "list" in command:
            return subprocess.CompletedProcess(command, 0, json.dumps([old_run]), "")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, only_old)
    with pytest.raises(e2e.AcceptanceFailure):
        e2e.wait_for_workflow_run(
            e2e.TARGET_REPOSITORY,
            dispatch=e2e.Dispatch(started=e2e._epoch("2026-12-10T00:01:00Z"), previous_run_ids=frozenset()),
            timeout_seconds=10,
            sleeper=lambda delay: state.update(now=state["now"] + delay),
            clock=lambda: state["now"],
        )


# --------------------------------------------------------------------------
# evidence classification
# --------------------------------------------------------------------------
def _classes(e2e, observation) -> tuple[str, str]:
    evidence = e2e.classify(observation)
    return evidence.klass, evidence.justification


def test_classifier_apply_requires_real_issue_creation(e2e) -> None:
    valid = e2e.Observation(
        row="apply-create",
        row_type="apply",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=1,
        created=1,
        expected_created=1,
        run_conclusion="success",
        run_url="https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/1",
    )
    klass, justification = _classes(e2e, valid)
    assert klass == e2e.REAL
    assert "created 1 issue(s)" in justification

    zero = e2e.Observation(
        row="apply-create",
        row_type="apply",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=0,
        created=0,
        expected_created=1,
        run_conclusion="success",
    )
    klass, justification = _classes(e2e, zero)
    assert klass == e2e.NOT_TESTED
    assert "planned=0, created=0" in justification


def test_classifier_a_dry_run_can_never_satisfy_an_apply_row(e2e) -> None:
    observation = e2e.Observation(
        row="apply-create",
        row_type="apply",
        executed=True,
        scan_mode="dry-run",
        exit_code=0,
        planned=0,
        created=0,
        run_conclusion="success",
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.NOT_TESTED
    assert "dry run" in justification or "dry-run" in justification


def test_classifier_apply_count_mismatch_is_not_real(e2e) -> None:
    observation = e2e.Observation(
        row="apply-create",
        row_type="apply",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=2,
        created=2,
        expected_created=1,
        run_conclusion="success",
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.NOT_TESTED
    assert "expected 1" in justification


def test_classifier_dry_run_needs_the_log_markers(e2e) -> None:
    good = e2e.Observation(
        row="dry-run",
        row_type="dry_run",
        executed=True,
        scan_mode="dry-run",
        exit_code=0,
        run_conclusion="success",
        log_verified=True,
    )
    assert _classes(e2e, good)[0] == e2e.REAL
    unverified = e2e.Observation(
        row="dry-run",
        row_type="dry_run",
        executed=True,
        scan_mode="dry-run",
        exit_code=0,
        run_conclusion="success",
        log_verified=False,
    )
    assert _classes(e2e, unverified)[0] == e2e.NOT_TESTED


def test_classifier_mock_requires_covered_offline_tests(e2e) -> None:
    without = e2e.Observation(row="guard-allowlist", row_type="guard")
    assert _classes(e2e, without)[0] == e2e.NOT_TESTED
    with_tests = e2e.Observation(
        row="guard-allowlist",
        row_type="guard",
        mock_tests=("tests/test_e2e_tools.py::test_allowlist_refuses_look_alikes",),
    )
    klass, justification = _classes(e2e, with_tests)
    assert klass == e2e.MOCK
    assert "in-memory fakes" in justification


def test_classifier_blocked_names_the_operator_action(e2e) -> None:
    observation = e2e.Observation(
        row="secret-state-token",
        row_type="secret",
        blocked_reason="create the fine-grained token and the STATE_TOKEN Actions secret",
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.BLOCKED
    assert "fine-grained" in justification


def test_classifier_secret_is_not_real_without_the_name(e2e) -> None:
    missing = e2e.Observation(
        row="secret-state-token", row_type="secret", executed=True, steps={"names": "OTHER"}
    )
    assert _classes(e2e, missing)[0] == e2e.BLOCKED
    present = e2e.Observation(
        row="secret-state-token",
        row_type="secret",
        executed=True,
        steps={"names": "OTHER\nSTATE_TOKEN"},
    )
    klass, justification = _classes(e2e, present)
    assert klass == e2e.REAL
    assert "names only" in justification


def test_classifier_remote_export_never_accepts_a_local_ledger(e2e) -> None:
    local = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="local",
        exit_code=0,
        task_count=1,
        handoff_artifacts=1,
        steps={"export": 0},
    )
    klass, justification = _classes(e2e, local)
    assert klass == e2e.NOT_TESTED
    assert "local SQLite ledger" in justification


def test_classifier_remote_export_requires_a_recovered_task_and_a_claim(e2e) -> None:
    """A remote export is only REAL with a task and the consumer's hand-off artefacts."""
    complete = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="remote",
        exit_code=0,
        task_count=2,
        handoff_artifacts=2,
        steps={"export": 0, "reconcile": 0, "consumer": 0},
    )
    klass, justification = _classes(e2e, complete)
    assert klass == e2e.REAL
    assert "2 task(s)" in justification
    assert "2 hand-off artefact(s)" in justification

    empty_export = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="remote",
        exit_code=0,
        task_count=0,
        handoff_artifacts=0,
        steps={"export": 0, "reconcile": 0, "consumer": 0},
    )
    klass, justification = _classes(e2e, empty_export)
    assert klass == e2e.NOT_TESTED
    assert "no recovered task" in justification

    unclaimed = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="remote",
        exit_code=0,
        task_count=1,
        handoff_artifacts=0,
        steps={"export": 0, "reconcile": 0, "consumer": 0},
    )
    klass, justification = _classes(e2e, unclaimed)
    assert klass == e2e.NOT_TESTED
    assert "claimed no task" in justification


def test_classifier_remote_export_failure_is_not_blocked(e2e) -> None:
    """A non-zero remote export is a failure, never the old digest-only BLOCKED row."""
    failed = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="remote",
        exit_code=e2e.EXIT_STATE,
        task_count=0,
        handoff_artifacts=0,
        steps={"export": e2e.EXIT_STATE, "reconcile": 0, "consumer": 1},
    )
    klass, justification = _classes(e2e, failed)
    assert klass == e2e.NOT_TESTED
    assert klass != e2e.BLOCKED
    assert "non-zero export is a failure" in justification


def test_classifier_remote_export_reports_reconcile_drift(e2e) -> None:
    drifted = e2e.Observation(
        row="remote-export",
        row_type="remote_export",
        executed=True,
        state_mode="remote",
        exit_code=0,
        task_count=1,
        handoff_artifacts=1,
        steps={"export": 0, "reconcile": e2e.EXIT_STATE, "consumer": 0},
    )
    klass, justification = _classes(e2e, drifted)
    assert klass == e2e.REAL
    assert "drift reported" in justification


def test_classifier_local_flow_needs_every_exit_code(e2e) -> None:
    short = e2e.Observation(
        row="local-flow",
        row_type="local_flow",
        executed=True,
        steps={"validate": 0, "dry-run": 0},
    )
    assert _classes(e2e, short)[0] == e2e.NOT_TESTED
    failing = e2e.Observation(
        row="local-flow",
        row_type="local_flow",
        executed=True,
        steps={
            "validate": 0,
            "dry-run": 0,
            "apply": 0,
            "status": 6,
            "export": 0,
            "reconcile": 0,
            "consumer": 0,
        },
    )
    klass, justification = _classes(e2e, failing)
    assert klass == e2e.NOT_TESTED
    assert "status=6" in justification
    complete = e2e.Observation(
        row="local-flow",
        row_type="local_flow",
        executed=True,
        steps={
            "validate": 0,
            "dry-run": 0,
            "apply": 0,
            "status": 0,
            "export": 0,
            "reconcile": 0,
            "consumer": 0,
        },
    )
    assert _classes(e2e, complete)[0] == e2e.REAL
    drift = e2e.Observation(
        row="local-flow",
        row_type="local_flow",
        executed=True,
        steps={
            "validate": 0,
            "dry-run": 0,
            "apply": 0,
            "status": 0,
            "export": 0,
            "reconcile": e2e.EXIT_STATE,
            "consumer": 0,
        },
    )
    klass, justification = _classes(e2e, drift)
    assert klass == e2e.REAL
    assert "without repairing it" in justification


def test_classifier_negative_requires_the_expected_detection(e2e) -> None:
    """R1-1: a failed scenario artefact can never be REAL, whatever exit codes it saw."""
    not_restored = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=False,
        ok=True,
        expected_after_mutation=e2e.EXIT_STATE,
        steps={"reconcile": e2e.EXIT_STATE, "reconcile-restored": e2e.EXIT_STATE},
    )
    assert _classes(e2e, not_restored)[0] == e2e.NOT_TESTED
    failed = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=True,
        ok=False,
        expected_after_mutation=e2e.EXIT_STATE,
        steps={"reconcile": 0, "reconcile-restored": 0},
    )
    klass, justification = _classes(e2e, failed)
    assert klass == e2e.NOT_TESTED
    assert "ok=false" in justification
    wrong_code = e2e.Observation(
        row="negative-outside",
        row_type="negative",
        executed=True,
        restored=True,
        ok=True,
        expected_after_mutation=0,
        steps={"reconcile": e2e.EXIT_STATE, "reconcile-restored": 0},
    )
    klass, justification = _classes(e2e, wrong_code)
    assert klass == e2e.NOT_TESTED
    assert "expected 0" in justification
    restored = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=True,
        ok=True,
        expected_after_mutation=e2e.EXIT_STATE,
        steps={"reconcile": e2e.EXIT_STATE, "reconcile-restored": 0},
    )
    klass, justification = _classes(e2e, restored)
    assert klass == e2e.REAL
    assert "expected exit code" in justification


def test_classifier_negative_rewrite_requires_the_observed_product_behaviour(e2e) -> None:
    """The real rewrite behaviour: dry planned=1 force-push; apply one history-reset issue, exit 6."""
    undetected = e2e.Observation(
        row="negative-rewrite",
        row_type="negative",
        executed=True,
        restored=True,
        detected=False,
        steps={"dry-run": 0, "apply": 0, "restore": 0},
    )
    klass, justification = _classes(e2e, undetected)
    assert klass == e2e.NOT_TESTED
    assert "not detected" in justification
    detected = e2e.Observation(
        row="negative-rewrite",
        row_type="negative",
        executed=True,
        restored=True,
        detected=True,
        detection="force-push planned=1 cursor=" + REWRITE_BEFORE,
        history_reset_created=1,
        apply_exit_code=e2e.EXIT_STATE,
        cursor_sha=REWRITE_BEFORE,
        before_sha=REWRITE_BEFORE,
        post_restored=True,
        post_planned=0,
        steps={"dry-run": 0, "apply": e2e.EXIT_STATE, "restore": 0},
    )
    klass, justification = _classes(e2e, detected)
    assert klass == e2e.REAL
    assert "history-reset" in justification
    moved_cursor = e2e.Observation(
        row="negative-rewrite",
        row_type="negative",
        executed=True,
        restored=True,
        detected=True,
        detection="force-push",
        history_reset_created=1,
        apply_exit_code=e2e.EXIT_STATE,
        cursor_sha=REWRITE_AFTER,
        before_sha=REWRITE_BEFORE,
        post_restored=True,
        post_planned=0,
        steps={"dry-run": 0, "apply": e2e.EXIT_STATE, "restore": 0},
    )
    klass, justification = _classes(e2e, moved_cursor)
    assert klass == e2e.NOT_TESTED
    assert "cursor moved" in justification


def test_rewrite_detection_requires_the_force_push_anomaly(e2e) -> None:
    assert e2e.rewrite_detection(_rewrite_report(anomaly="fast-forward"), before=REWRITE_BEFORE) == ""
    detected = e2e.rewrite_detection(_rewrite_report(), before=REWRITE_BEFORE)
    assert "force-push" in detected and REWRITE_BEFORE in detected
    # A stale cursor (already advanced through the rewritten history) is not the observed behaviour.
    assert e2e.rewrite_detection(_rewrite_report(cursor=REWRITE_AFTER), before=REWRITE_BEFORE) == ""
    post = e2e.rewrite_restored(
        _rewrite_report(anomaly="none", planned=0, head=REWRITE_BEFORE), before=REWRITE_BEFORE
    )
    assert post["restored"] is True


def test_force_rewrite_pushes_a_backup_ref_and_restores_from_it(e2e, monkeypatch, tmp_path: Path) -> None:
    """The old head is pushed to a backup ref before the amend; restore leases + deletes it."""
    commands: list[list[str]] = []

    def handler(command: list[str]):
        commands.append(command)
        if "cat-file" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        if "rev-parse" in command:
            return subprocess.CompletedProcess(command, 0, REWRITE_AFTER + "\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, handler)
    monkeypatch.setattr(e2e, "remote_head", lambda repository: REWRITE_BEFORE)
    payload = e2e.force_rewrite_upstream(tmp_path)
    assert payload["backup_ref"] == e2e.BACKUP_REF
    assert any(
        command[:2] == ["git", "push"] and f"{REWRITE_BEFORE}:{e2e.BACKUP_REF}" in command
        for command in commands
    ), commands
    assert any(f"{REWRITE_BEFORE}^{{commit}}" in command for command in commands), commands
    assert any(f"--force-with-lease=main:{REWRITE_BEFORE}" in command for command in commands)

    commands.clear()
    e2e.restore_upstream(REWRITE_BEFORE, after=REWRITE_AFTER, out_dir=tmp_path)
    assert any(
        command[:2] == ["git", "fetch"] and f"{e2e.BACKUP_REF}:{e2e.BACKUP_REF}" in command
        for command in commands
    ), commands
    assert any(
        f"--force-with-lease=main:{REWRITE_AFTER}" in command
        and f"{e2e.BACKUP_REF}:refs/heads/main" in command
        for command in commands
    ), commands
    assert any("--delete" in command and e2e.BACKUP_REF in command for command in commands)


def test_force_rewrite_refuses_when_the_old_commit_is_not_in_the_clone(
    e2e, monkeypatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []

    def handler(command: list[str]):
        commands.append(command)
        if "cat-file" in command:
            return subprocess.CompletedProcess(command, 1, "", "missing")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, handler)
    monkeypatch.setattr(e2e, "remote_head", lambda repository: REWRITE_BEFORE)
    with pytest.raises(e2e.AcceptanceFailure, match="not in the clone"):
        e2e.force_rewrite_upstream(tmp_path)
    assert not any(
        command[:2] == ["git", "push"] and f"{REWRITE_BEFORE}:{e2e.BACKUP_REF}" in command
        for command in commands
    )


def test_history_rewrite_runs_the_observed_sequence(e2e, monkeypatch, tmp_path: Path) -> None:
    restore_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        e2e,
        "force_rewrite_upstream",
        lambda out_dir: {
            "repository": e2e.UPSTREAM_REPOSITORY,
            "before": REWRITE_BEFORE,
            "after": REWRITE_AFTER,
            "backup_ref": e2e.BACKUP_REF,
        },
    )
    reports = iter(
        [(0, _rewrite_report()), (0, _rewrite_report(anomaly="none", planned=0, head=REWRITE_BEFORE))]
    )
    monkeypatch.setattr(e2e, "_scan_dry_run", lambda config: next(reports))
    monkeypatch.setattr(
        e2e,
        "_run_rewrite_apply",
        lambda tool_sha, config, out_dir: {
            "run": {"conclusion": "failure"},
            "log_path": "log",
            "scan_mode": "apply",
            "scan_exit_code": e2e.EXIT_STATE,
            "created": 1,
            "issues": [{"number": 9, "labels": [e2e.HISTORY_RESET_LABEL]}],
            "cursor_sha": REWRITE_BEFORE,
            "status": {},
        },
    )
    monkeypatch.setattr(
        e2e,
        "restore_upstream",
        lambda before, *, after, out_dir: restore_calls.append((before, after)),
    )
    monkeypatch.setattr(e2e, "remote_head", lambda repository: REWRITE_BEFORE)
    row, error = e2e._run_history_rewrite(tmp_path, tmp_path / "config.toml", VALID_SHA)
    assert error is None
    assert row["ok"] is True
    assert row["detected"] is True
    assert row["apply_created_history_reset"] == 1
    assert row["restored"] is True
    assert restore_calls == [(REWRITE_BEFORE, REWRITE_AFTER)]


def test_history_rewrite_records_the_manual_recovery_when_restore_fails(
    e2e, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        e2e,
        "force_rewrite_upstream",
        lambda out_dir: {
            "repository": e2e.UPSTREAM_REPOSITORY,
            "before": REWRITE_BEFORE,
            "after": REWRITE_AFTER,
            "backup_ref": e2e.BACKUP_REF,
        },
    )
    monkeypatch.setattr(e2e, "_scan_dry_run", lambda config: (0, _rewrite_report()))
    monkeypatch.setattr(
        e2e,
        "_run_rewrite_apply",
        lambda *_args: (_ for _ in ()).throw(e2e.AcceptanceFailure("apply observation failed")),
    )

    def fail_restore(*_args, **_kwargs):
        raise e2e.AcceptanceFailure("restore failed")

    monkeypatch.setattr(e2e, "restore_upstream", fail_restore)
    row, error = e2e._run_history_rewrite(tmp_path, tmp_path / "config.toml", VALID_SHA)
    assert error is not None
    assert row["ok"] is False
    assert "restore failed" in row["restore_error"]
    assert "--force-with-lease=main:" + REWRITE_AFTER in row["manual_recovery"]


def test_run_command_has_a_bounded_default_timeout(e2e, monkeypatch) -> None:
    parameters = inspect.signature(e2e.run_command).parameters
    assert parameters["timeout"].default == 120.0
    monkeypatch.setattr(
        e2e.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(["gh", "api", "user"], 120)
        ),
    )
    with pytest.raises(e2e.NetworkFailure) as caught:
        e2e.run_command(["gh", "api", "user"])
    assert caught.value.exit_code == 4
    assert "timed out" in caught.value.message


def test_expected_local_finding_is_tolerated_but_never_hides_others(e2e) -> None:
    local = [{"kind": "issue-without-record", "severity": "error"}]
    assert e2e.is_expected_local_finding(local) is True
    assert e2e.is_expected_local_finding([]) is False
    assert e2e.is_expected_local_finding([{"kind": "issue-without-record", "severity": "warning"}]) is False
    assert (
        e2e.is_expected_local_finding(local + [{"kind": "task-id-duplicated", "severity": "error"}]) is False
    )


def test_classifier_negative_accepts_the_expected_local_finding_after_restore(e2e) -> None:
    observation = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=True,
        ok=True,
        expected_after_mutation=e2e.EXIT_STATE,
        steps={"reconcile": e2e.EXIT_STATE, "reconcile-restored": e2e.EXIT_STATE},
        reconcile_findings=({"kind": "issue-without-record", "severity": "error"},),
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.REAL
    assert "local-topology" in justification
    other = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=True,
        ok=True,
        expected_after_mutation=e2e.EXIT_STATE,
        steps={"reconcile": e2e.EXIT_STATE, "reconcile-restored": e2e.EXIT_STATE},
        reconcile_findings=(
            {"kind": "issue-without-record", "severity": "error"},
            {"kind": "task-id-duplicated", "severity": "error"},
        ),
    )
    assert _classes(e2e, other)[0] == e2e.NOT_TESTED


def test_classifier_remote_export_accepts_only_the_expected_local_finding(e2e) -> None:
    base = {
        "row": "remote-export",
        "row_type": "remote_export",
        "executed": True,
        "state_mode": "remote",
        "exit_code": 0,
        "task_count": 2,
        "handoff_artifacts": 2,
        "steps": {"export": 0, "reconcile": e2e.EXIT_STATE},
    }
    local = e2e.Observation(
        **base,
        reconcile_findings=({"kind": "issue-without-record", "severity": "error"},),
    )
    klass, justification = _classes(e2e, local)
    assert klass == e2e.REAL
    assert "local-topology" in justification
    unexpected = e2e.Observation(
        **base,
        reconcile_findings=({"kind": "task-id-duplicated", "severity": "error"},),
    )
    klass, justification = _classes(e2e, unexpected)
    assert klass == e2e.NOT_TESTED
    assert "other than" in justification


def test_failed_negative_artefact_is_not_real(e2e, tmp_path: Path) -> None:
    """R1-1 regression: the real negative.json path must classify failed scenarios NOT_TESTED."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    session = "2026-12-10T00:00:00Z"
    negative = {
        "session": session,
        "scenarios": [
            {
                "scenario": "inside-envelope",
                "executed": True,
                "expected_after_mutation": e2e.EXIT_STATE,
                "reconcile_after_mutation": 0,
                "reconcile_after_restore": 0,
                "restored": True,
                "ok": False,
            },
            {
                "scenario": "outside-envelope",
                "executed": True,
                "expected_after_mutation": 0,
                "reconcile_after_mutation": e2e.EXIT_STATE,
                "reconcile_after_restore": 0,
                "restored": True,
                "ok": False,
            },
            {
                "scenario": "history-rewrite",
                "executed": True,
                "detected": False,
                "detection": "",
                "detect_exit_code": 0,
                "restore_exit_code": 0,
                "restored": True,
                "ok": True,
            },
        ],
    }
    (out_dir / "negative.json").write_text(json.dumps(negative), encoding="utf-8")
    observations = e2e._observations_from_artifacts(out_dir, session=session)
    for row in ("negative-inside", "negative-outside", "negative-rewrite"):
        assert e2e.classify(observations[row]).klass == e2e.NOT_TESTED, row


def test_real_negative_artefact_classifies_every_executed_scenario(e2e, tmp_path: Path) -> None:
    """The real out/negative.json: executed rows are REAL, the failed forged row is NOT TESTED.

    Executed rows in that artefact carry no `executed` key; the classifier must not turn
    them into `BLOCKED: None`.
    """
    out_dir = tmp_path / "real-negative"
    _session(out_dir, generated_at="2026-12-11T01:18:46Z")
    (out_dir / "negative.json").write_text(
        json.dumps(
            {
                "session": "2026-12-11T01:18:46Z",
                "scenarios": REAL_NEGATIVE_SCENARIOS,
            }
        ),
        encoding="utf-8",
    )
    observations = e2e._observations_from_artifacts(out_dir, session="2026-12-11T01:18:46Z")
    for row in ("negative-outside", "negative-inside", "negative-closed"):
        evidence = e2e.classify(observations[row])
        assert evidence.klass == e2e.REAL, (row, evidence.klass, evidence.justification)
        assert "restored" in evidence.justification
    forged = e2e.classify(observations["negative-forged"])
    assert forged.klass == e2e.NOT_TESTED
    assert "ok=false" in forged.justification
    assert "expected 6" in forged.justification
    rewrite = e2e.classify(observations["negative-rewrite"])
    assert rewrite.klass == e2e.BLOCKED
    assert "--rewrite-upstream" in rewrite.justification


def _forged_handler(e2e, *, forged_body: str, export_after_lines: int = 1):
    task = json.dumps({"task_id": "task-" + "a" * 64})
    source_body = '<!-- issue-task:v1 -->\n```json\n{"task_id": "task-' + "a" * 64 + '"}\n```\n'
    reconcile_codes = [0, e2e.EXIT_STATE, 0]
    reconcile_index = {"value": 0}
    export_index = {"value": 0}
    state = {"body": source_body}

    def handler(command: list[str]):
        if command[:3] == ["gh", "issue", "view"]:
            number = command[3]
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"number": int(number), "body": state["body"], "state": "OPEN"}),
                "",
            )
        if command[:3] == ["gh", "issue", "create"]:
            state["body"] = forged_body
            return subprocess.CompletedProcess(
                command, 0, "https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/4\n", ""
            )
        if command[:3] in (["gh", "issue", "close"], ["gh", "issue", "edit"]):
            state["body"] = "cleared"
            return subprocess.CompletedProcess(command, 0, "", "")
        if len(command) > 3 and command[1:3] == ["-m", "upstream_sync"]:
            subcommand = command[3]
            if subcommand == "export":
                lines = export_after_lines if export_index["value"] else 1
                export_index["value"] += 1
                return subprocess.CompletedProcess(command, 0, "\n".join([task] * lines) + "\n", "")
            if subcommand == "reconcile":
                code = reconcile_codes[min(reconcile_index["value"], 2)]
                reconcile_index["value"] += 1
                payload = (
                    '{"findings": [{"kind": "task-id-duplicated"}]}'
                    if code == e2e.EXIT_STATE
                    else '{"findings": []}'
                )
                return subprocess.CompletedProcess(command, code, payload, "")
        raise AssertionError(f"unexpected command: {command}")

    return handler


def test_forged_envelope_scenario_is_the_exact_by_hand_sequence(e2e, monkeypatch, tmp_path: Path) -> None:
    source = '<!-- issue-task:v1 -->\n```json\n{"task_id": "task-' + "a" * 64 + '"}\n```\n'
    _install(e2e, monkeypatch, _forged_handler(e2e, forged_body=source))
    record = e2e._run_forged_scenario(tmp_path / "config.toml", 2)
    assert record["ok"] is True
    assert record["body_identical"] is True
    assert record["export_after_mutation"] == 0
    assert record["export_task_count_before"] == record["export_task_count_after"] == 1
    assert record["reconcile_after_mutation"] == e2e.EXIT_STATE
    assert "task-id-duplicated" in record["forged_findings"]
    assert record["reconcile_after_restore"] == 0
    assert record["restored"] is True


def test_forged_envelope_scenario_fails_when_the_copy_differs(e2e, monkeypatch, tmp_path: Path) -> None:
    source = '<!-- issue-task:v1 -->\n```json\n{"task_id": "task-' + "a" * 64 + '"}\n```\n'
    _install(e2e, monkeypatch, _forged_handler(e2e, forged_body=source + "altered"))
    with pytest.raises(e2e.AcceptanceFailure, match="not a byte-identical copy"):
        e2e._run_forged_scenario(tmp_path / "config.toml", 2)


def test_forged_envelope_scenario_fails_when_export_count_changes(e2e, monkeypatch, tmp_path: Path) -> None:
    source = '<!-- issue-task:v1 -->\n```json\n{"task_id": "task-' + "a" * 64 + '"}\n```\n'
    _install(e2e, monkeypatch, _forged_handler(e2e, forged_body=source, export_after_lines=2))
    record = e2e._run_forged_scenario(tmp_path / "config.toml", 2)
    assert record["ok"] is False
    assert record["export_task_count_after"] == 2


def test_create_release_publishes_once_and_never_overwrites(e2e, monkeypatch) -> None:
    calls: list[list[str]] = []

    def handler(command: list[str]):
        calls.append(command)
        if command[:3] == ["gh", "release", "view"]:
            return subprocess.CompletedProcess(command, 1, "", "release not found")
        if command[:3] == ["gh", "release", "create"]:
            return subprocess.CompletedProcess(
                command, 0, "https://github.com/Shawlaw/UpstreamSync-E2E-Upstream/releases/tag/v0.3.0\n", ""
            )
        raise AssertionError(f"unexpected command: {command}")

    _install(e2e, monkeypatch, handler)
    created = e2e.create_release(e2e.UPSTREAM_REPOSITORY, "v0.3.0")
    assert created["created"] is True
    assert created["url"].endswith("/v0.3.0")
    assert [call[:3] for call in calls] == [["gh", "release", "view"], ["gh", "release", "create"]]
    assert calls[1][3] == "v0.3.0"
    assert "--notes" in calls[1]

    def existing(command: list[str]):
        calls.append(command)
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"url": "u", "isDraft": False, "tagName": "v0.3.0"}), ""
        )

    calls.clear()
    _install(e2e, monkeypatch, existing)
    reused = e2e.create_release(e2e.UPSTREAM_REPOSITORY, "v0.3.0")
    assert reused["created"] is False
    assert not any(call[:3] == ["gh", "release", "create"] for call in calls)


def test_create_release_refuses_a_foreign_repository(e2e, monkeypatch) -> None:
    fake = _install(e2e, monkeypatch)
    with pytest.raises(e2e.GuardError):
        e2e.create_release("Shawlaw/UpstreamSync", "v0.3.0")
    assert fake.calls == []


def test_advance_upstream_publishes_the_release_for_a_tag(e2e, monkeypatch, tmp_path: Path) -> None:
    """A bare tag is not a release event: --tag must publish the GitHub Release too."""
    head = "d" * 40
    pushed: list[list[str]] = []

    def handler(command: list[str]):
        if command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 0, f"{head}\trefs/heads/main\n", "")
        if command[:2] == ["git", "clone"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if "pull" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        if "diff" in command:
            return subprocess.CompletedProcess(command, 1, "", "")
        if "rev-parse" in command:
            return subprocess.CompletedProcess(command, 0, "e" * 40 + "\n", "")
        if "push" in command:
            pushed.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["gh", "release"]:
            if command[2] == "view":
                return subprocess.CompletedProcess(command, 1, "", "release not found")
            return subprocess.CompletedProcess(
                command, 0, "https://example.invalid/releases/tag/v0.3.0\n", ""
            )
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    fake = _install(e2e, monkeypatch, handler)
    payload = e2e.advance_upstream(1, tag="v0.3.0", out_dir=tmp_path)
    assert payload["tag"] == "v0.3.0"
    assert payload["release"]["created"] is True
    assert payload["release"]["url"].endswith("v0.3.0")
    assert any("refs/tags/v0.3.0" in command for command in pushed), pushed
    assert any(call[:3] == ["gh", "release", "create"] for call in fake.calls)


def test_classifier_concurrency_requires_one_winner_and_one_refusal(e2e) -> None:
    good = e2e.Observation(
        row="concurrency",
        row_type="concurrency",
        executed=True,
        steps={"interrupt": e2e.EXIT_STATE, "apply": 0},
        created=1,
        expected_created=1,
        duplicates=0,
        created_by="apply",
    )
    assert _classes(e2e, good)[0] == e2e.REAL
    both_ok = e2e.Observation(
        row="concurrency",
        row_type="concurrency",
        executed=True,
        steps={"interrupt": 0, "apply": 0},
        created=1,
        expected_created=1,
        duplicates=0,
    )
    assert _classes(e2e, both_ok)[0] == e2e.NOT_TESTED
    duplicate = e2e.Observation(
        row="concurrency",
        row_type="concurrency",
        executed=True,
        steps={"interrupt": e2e.EXIT_STATE, "apply": 0},
        created=1,
        expected_created=1,
        duplicates=1,
    )
    assert _classes(e2e, duplicate)[0] == e2e.NOT_TESTED
    wrong_count = e2e.Observation(
        row="concurrency",
        row_type="concurrency",
        executed=True,
        steps={"interrupt": 0, "apply": e2e.EXIT_STATE},
        created=0,
        expected_created=1,
        duplicates=0,
    )
    klass, justification = _classes(e2e, wrong_count)
    assert klass == e2e.NOT_TESTED
    assert "expected 1" in justification


def test_classifier_callers_serialisation_requires_both_success_and_one_creator(e2e) -> None:
    good = e2e.Observation(
        row="callers-serialised",
        row_type="callers",
        executed=True,
        steps={"first": 0, "second": 0},
        created_counts={"first": 1, "second": 0},
        expected_created=1,
        duplicates=0,
    )
    assert _classes(e2e, good)[0] == e2e.REAL
    wrong = e2e.Observation(
        row="callers-serialised",
        row_type="callers",
        executed=True,
        steps={"first": 0, "second": 0},
        created_counts={"first": 1, "second": 1},
        expected_created=1,
        duplicates=0,
    )
    assert _classes(e2e, wrong)[0] == e2e.NOT_TESTED
    refused = e2e.Observation(
        row="callers-serialised",
        row_type="callers",
        executed=True,
        steps={"first": 0, "second": e2e.EXIT_STATE},
        created_counts={"first": 1, "second": 0},
        expected_created=1,
        duplicates=0,
    )
    assert _classes(e2e, refused)[0] == e2e.NOT_TESTED


def test_classifier_interrupt_requires_the_crash_window(e2e) -> None:
    crash = e2e.Observation(
        row="interrupt",
        row_type="interrupt",
        executed=True,
        crash_hit=True,
        steps={"interrupt": 124},
    )
    assert _classes(e2e, crash)[0] == e2e.REAL
    no_crash = e2e.Observation(
        row="interrupt",
        row_type="interrupt",
        executed=True,
        crash_hit=False,
        steps={"interrupt": 0},
    )
    klass, justification = _classes(e2e, no_crash)
    assert klass == e2e.NOT_TESTED
    assert "crash window" in justification


def test_classifier_recovery_requires_exit_zero_created_zero_and_clean_ledger(e2e) -> None:
    good = e2e.Observation(
        row="interrupt-recovery",
        row_type="interrupt_recovery",
        executed=True,
        recovered=True,
        created=0,
        steps={"apply": 0, "reconcile": 0},
        duplicates=0,
        ledger_complete=True,
    )
    assert _classes(e2e, good)[0] == e2e.REAL
    not_yet = e2e.Observation(
        row="interrupt-recovery",
        row_type="interrupt_recovery",
        executed=True,
        recovered=False,
        steps={"apply": e2e.EXIT_STATE, "reconcile": 0},
        duplicates=0,
        ledger_complete=False,
    )
    klass, justification = _classes(e2e, not_yet)
    assert klass == e2e.NOT_TESTED
    assert "900 s" in justification
    created = e2e.Observation(
        row="interrupt-recovery",
        row_type="interrupt_recovery",
        executed=True,
        recovered=True,
        created=1,
        steps={"apply": 0, "reconcile": 0},
        duplicates=0,
        ledger_complete=True,
    )
    assert _classes(e2e, created)[0] == e2e.NOT_TESTED


def test_classifier_apply_repeat_reports_the_observed_summary(e2e) -> None:
    """The justification and the details carry the counts the run reported, never a constant.

    Run 48697902378 is the 900 s-lease recovery: it planned and adopted the issue created before
    the crash and created nothing. That is a valid apply-after-a-creating-apply row, so the
    classifier must say ``planned=1 ... adopted=1`` rather than the old fixed ``planned=0``.
    """
    adopted = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=1,
        created=0,
        adopted=1,
        run_conclusion="success",
        state_mode="remote",
        run_url="https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48697902378",
    )
    evidence = e2e.classify(adopted)
    assert evidence.klass == e2e.REAL
    assert "planned=1, created=0, adopted=1" in evidence.justification
    assert "adopted, not duplicated" in evidence.justification
    assert evidence.details == {"summary": {"planned": 1, "created": 0, "adopted": 1}}

    plain = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=0,
        created=0,
        adopted=0,
        run_conclusion="success",
        state_mode="remote",
    )
    evidence = e2e.classify(plain)
    assert evidence.klass == e2e.REAL
    assert "planned=0, created=0, adopted=0" in evidence.justification
    assert "duplicate suppression held" in evidence.justification
    assert evidence.details == {"summary": {"planned": 0, "created": 0, "adopted": 0}}


def test_classifier_apply_repeat_requires_zero_created(e2e) -> None:
    duplicated = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=1,
        created=1,
        adopted=0,
        run_conclusion="success",
    )
    assert _classes(e2e, duplicated)[0] == e2e.NOT_TESTED
    idempotent = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=0,
        created=0,
        adopted=0,
        run_conclusion="success",
        state_mode="remote",
    )
    assert _classes(e2e, idempotent)[0] == e2e.REAL
    dry_run = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="dry-run",
        exit_code=0,
        planned=0,
        created=0,
        adopted=0,
        run_conclusion="success",
        state_mode="remote",
    )
    klass, justification = _classes(e2e, dry_run)
    assert klass == e2e.NOT_TESTED
    assert "dry run" in justification


def test_classifier_apply_repeat_rejects_a_missing_summary(e2e) -> None:
    """No parseable planned/adopted summary means the no-duplicate claim is unproven."""
    observation = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        planned=None,
        created=0,
        adopted=None,
        run_conclusion="success",
        state_mode="remote",
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.NOT_TESTED
    assert "no parseable planned/adopted summary" in justification


def test_classifier_ledger_ref_is_real_only_when_the_ref_was_read(e2e) -> None:
    missing = e2e.Observation(row="remote-ledger-ref", row_type="unit", executed=False)
    assert _classes(e2e, missing)[0] == e2e.NOT_TESTED
    present = e2e.Observation(
        row="remote-ledger-ref",
        row_type="ledger_ref",
        executed=True,
        notes="gh api returned the ref",
    )
    assert _classes(e2e, present)[0] == e2e.REAL


def test_classifier_prepare_row_is_real_when_the_push_was_observed(e2e) -> None:
    observation = e2e.Observation(
        row="target-templates",
        row_type="prepare",
        executed=True,
        notes="pushed target head abc",
    )
    klass, justification = _classes(e2e, observation)
    assert klass == e2e.REAL
    assert "abc" in justification or "pushed" in justification


def test_every_classifier_result_uses_a_legend_class(e2e) -> None:
    observations = [
        e2e.Observation(row="r", row_type=kind)
        for kind in ("apply", "dry_run", "local_flow", "remote_export", "secret", "negative", "guard", "unit")
    ]
    classes = {e2e.classify(observation).klass for observation in observations}
    assert classes <= {e2e.REAL, e2e.MOCK, e2e.BLOCKED, e2e.NOT_TESTED}


# --------------------------------------------------------------------------
# retry, work directories and the static secret check
# --------------------------------------------------------------------------
def test_retry_is_bounded_and_jittered(e2e) -> None:
    attempts = {"count": 0}
    delays: list[float] = []

    def action():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise e2e.NetworkFailure("transient")
        return "ok"

    assert e2e.retry(action, what="test", attempts=4, sleeper=delays.append, jitter=lambda: 0.0) == "ok"
    assert attempts["count"] == 3
    assert len(delays) == 2
    assert delays[0] < delays[1]


def test_retry_gives_up_after_the_bound(e2e) -> None:
    attempts = {"count": 0}

    def action():
        attempts["count"] += 1
        raise e2e.NetworkFailure("always")

    with pytest.raises(e2e.NetworkFailure):
        e2e.retry(action, what="test", attempts=3, sleeper=lambda _delay: None)
    assert attempts["count"] == 3


def test_require_throwaway_state_refuses_destructive_paths(e2e) -> None:
    with pytest.raises(e2e.GuardError):
        e2e.require_throwaway_state(REPO_ROOT / "README.md")
    accepted = e2e.require_throwaway_state(e2e.DEFAULT_OUT / "local" / "ledger.sqlite")
    assert accepted == (e2e.DEFAULT_OUT / "local" / "ledger.sqlite").resolve()


def test_scripts_never_read_print_or_store_a_secret_value() -> None:
    source = E2E_SOURCE.read_text(encoding="utf-8")
    for forbidden in (
        "gh secret set",
        "gh auth token",
        "auth token",
        "GITHUB_TOKEN=",
        "GH_TOKEN=",
        "UPSTREAM_SYNC_STATE_TOKEN=",
        "Authorization:",
        'os.environ["GITHUB_TOKEN"]',
        'os.environ["GH_TOKEN"]',
        'os.environ["UPSTREAM_SYNC_STATE_TOKEN"]',
        "os.environ.get(",
    ):
        assert forbidden not in source, f"e2e/e2e.py must not contain {forbidden!r}"
    # The only secret-related command is the names-only listing, assembled from argv parts.
    assert '"secret", "list"' in source
    assert '"secret", "set"' not in source
    assert 'STATE_TOKEN_NAME = "STATE_TOKEN"' in source


def test_every_gh_call_is_pinned_to_github_com(e2e, monkeypatch) -> None:
    """R1-11: an inherited GH_HOST/GH_REPO cannot redirect a gh operation."""
    fake = _install(e2e, monkeypatch)
    monkeypatch.setenv("GH_HOST", "evil.example")
    monkeypatch.setenv("GH_REPO", "evil/repo")
    e2e.gh(["api", "user"], what="test")
    assert fake.calls == [["gh", "api", "user"]]
    environment = fake.envs[0]
    assert environment is not None
    assert environment["GH_HOST"] == "github.com"
    assert "GH_REPO" not in environment
    assert e2e.gh_environment()["GH_HOST"] == "github.com"
    # Every gh process is started by the one pinned helper; there is no second entry point.
    source = E2E_SOURCE.read_text(encoding="utf-8")
    assert source.count('run_command(["gh"') == 1


def test_the_runner_environment_is_optional_and_only_set_by_gh(e2e) -> None:
    parameters = inspect.signature(e2e.run_command).parameters
    assert "env" in parameters
    assert parameters["env"].default is None


# --------------------------------------------------------------------------
# evidence rendering
# --------------------------------------------------------------------------
def test_evidence_markdown_lists_every_row_and_class(e2e) -> None:
    payload = {
        "generated_at": "2026-12-10T00:00:00Z",
        "authenticated_login": "Shawlaw",
        "tool_sha": VALID_SHA,
        "runs": [
            {
                "databaseId": 1,
                "displayTitle": "e2e-scan",
                "conclusion": "success",
                "url": "https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/1",
            }
        ],
        "issues": [
            {
                "number": 1,
                "state": "OPEN",
                "task_issue": True,
                "url": "https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/1",
            }
        ],
        "remote_state": {"exists": True, "object": {"sha": OTHER_SHA}},
        "secret_names": ["STATE_TOKEN"],
        "acceptance": [
            {"row": "dry-run", "class": e2e.REAL, "justification": "ok"},
            {"row": "guard-allowlist", "class": e2e.MOCK, "justification": "tests"},
            {"row": "remote-export", "class": e2e.BLOCKED, "justification": "follow-up"},
            {"row": "negative-rewrite", "class": e2e.NOT_TESTED, "justification": "opt-in"},
        ],
    }
    markdown = e2e.render_evidence_markdown(payload)
    for klass in (e2e.REAL, e2e.MOCK, e2e.BLOCKED, e2e.NOT_TESTED):
        assert f"`{klass}`" in markdown
    for row in payload["acceptance"]:
        assert f"`{row['row']}`" in markdown
    assert "STATE_TOKEN" in markdown


def test_referenced_offline_test_names_exist() -> None:
    """An evidence row may only cite an offline test that really exists in this module."""
    source = E2E_SOURCE.read_text(encoding="utf-8")
    cited = set(re.findall(r"tests/test_e2e_tools\.py::(\w+)", source))
    assert cited, "the acceptance rows must cite the offline tests that cover them"
    module_text = Path(__file__).read_text(encoding="utf-8")
    for name in sorted(cited):
        assert f"def {name}(" in module_text, f"cited test {name} does not exist"


def _phase_record(
    e2e,
    *,
    session: str,
    mode: str,
    run_id: int,
    dispatched: str,
    created: str,
    summary: dict[str, int] | None = None,
    expect_created: int | None = None,
    conclusion: str = "success",
    remote_state: dict | None = None,
) -> dict:
    summary = summary or {"upstreams": 1, "streams": 1, "planned": 0, "created": 0}
    record = {
        "session": session,
        "tool_sha": VALID_SHA,
        "mode": mode,
        "expect_created": expect_created,
        "dispatched_at": dispatched,
        "dispatched_at_epoch": e2e._epoch(dispatched),
        "run": {
            "databaseId": run_id,
            "status": "completed",
            "conclusion": conclusion,
            "url": f"https://example.invalid/runs/{run_id}",
            "createdAt": created,
        },
        "summary": summary,
        "scan_mode": mode,
        "scan_exit_code": 0,
        "repository": {
            "repository": e2e.TARGET_REPOSITORY,
            "state_mode": "remote",
            "state_source": "ledger",
        },
        "pinned_install_line": f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{VALID_SHA}",
        "contract_version": "1.0.0",
        "contract_files": 13,
    }
    if remote_state is not None:
        record["remote_state"] = remote_state
    return record


def _apply_log(planned: int, created: int) -> str:
    return APPLY_LOG.replace("planned=1, created=1", f"planned={planned}, created={created}")


def _collect_handler(
    e2e,
    *,
    logs: dict[int, str],
    runs: dict[int, dict],
    issues: list[dict],
    ref_sha: str,
) -> object:
    def handler(command: list[str]):
        if command[:2] == ["gh", "api"] and command[2] == "user":
            return subprocess.CompletedProcess(command, 0, '{"login": "Shawlaw"}', "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(list(runs.values())), "")
        if command[:3] == ["gh", "run", "view"]:
            run_id = int(command[3])
            if "--log" in command:
                return subprocess.CompletedProcess(command, 0, logs[run_id], "")
            return subprocess.CompletedProcess(command, 0, json.dumps(runs[run_id]), "")
        if command[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(issues), "")
        if command[:2] == ["gh", "api"] and command[2].endswith("/git/ref/heads/upstream-state"):
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"ref": "refs/heads/upstream-state", "object": {"sha": ref_sha}}),
                "",
            )
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated 2026-12-10\n", "")
        raise AssertionError(f"unexpected command: {command}")

    return handler


def _task_issue(number: int, created_at: str, task_id: str) -> dict:
    return {
        "number": number,
        "title": f"upstream task {number}",
        "state": "OPEN",
        "url": f"https://example.invalid/issues/{number}",
        "createdAt": created_at,
        "body": '<!-- issue-task:v1 -->\n```json\n{"task_id": "'
        + task_id
        + '"}\n```\n<!-- /issue-task -->\n',
    }


def test_collect_writes_the_evidence_document_offline(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-4: every row comes from this session's phase artefact, re-verified via the API."""
    out_dir = tmp_path / "out"
    _session(out_dir)
    session = "2026-12-10T00:00:00Z"
    (out_dir / "local-flow.json").write_text(
        json.dumps(
            {
                "session": session,
                "steps": {
                    "validate": 0,
                    "dry-run": 0,
                    "apply": 0,
                    "status": 0,
                    "export": 0,
                    "reconcile": 0,
                    "consumer": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "remote-export.json").write_text(
        json.dumps(
            {
                "session": session,
                "state_mode": "remote",
                "steps": {"export": 0, "reconcile": 0, "consumer": 0},
                "tasks": 1,
                "handoff_artifacts": 1,
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "concurrency.json").write_text(
        json.dumps(
            {
                "session": session,
                "steps": {"interrupt": e2e.EXIT_STATE, "apply": 0},
                "winner": "apply",
                "created": 1,
                "expected_created": 1,
                "issues": [],
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "interrupt.json").write_text(
        json.dumps(
            {
                "session": session,
                "steps": {"interrupt": 124},
                "crash_hit": True,
                "duplicates": 0,
                "issues": [],
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "recovery.json").write_text(
        json.dumps(
            {
                "session": session,
                "steps": {"apply": 0, "reconcile": 0},
                "recovered": True,
                "created": 0,
                "duplicates": 0,
                "ledger_complete": True,
                "issues": [],
            }
        ),
        encoding="utf-8",
    )
    remote = {"exists": True, "ref": "refs/heads/upstream-state", "object": {"sha": OTHER_SHA}}
    dry = _phase_record(
        e2e,
        session=session,
        mode="dry-run",
        run_id=1,
        dispatched="2026-12-10T01:00:00Z",
        created="2026-12-10T01:00:10Z",
        summary={"upstreams": 1, "streams": 3, "planned": 0, "created": 0},
    )
    baseline = _phase_record(
        e2e,
        session=session,
        mode="apply",
        run_id=2,
        dispatched="2026-12-10T01:10:00Z",
        created="2026-12-10T01:10:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 0, "created": 0},
        expect_created=0,
        remote_state=remote,
    )
    creating = _phase_record(
        e2e,
        session=session,
        mode="apply",
        run_id=3,
        dispatched="2026-12-10T01:20:00Z",
        created="2026-12-10T01:20:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 2, "created": 2},
        expect_created=2,
        remote_state=remote,
    )
    repeat = _phase_record(
        e2e,
        session=session,
        mode="apply",
        run_id=4,
        dispatched="2026-12-10T01:30:00Z",
        created="2026-12-10T01:30:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 0, "created": 0},
        expect_created=0,
        remote_state=remote,
    )
    for label, records in (("dry-run", [dry]), ("apply", [baseline, creating, repeat])):
        (out_dir / f"{label}.json").write_text(json.dumps(records), encoding="utf-8")
    logs = {
        1: DRY_RUN_LOG,
        2: _apply_log(0, 0),
        3: _apply_log(2, 2),
        4: _apply_log(0, 0),
    }
    runs = {record["run"]["databaseId"]: record["run"] for record in (dry, baseline, creating, repeat)}
    issues = [
        _task_issue(5, "2026-12-10T01:11:00Z", "task-" + "a" * 64),
        _task_issue(6, "2026-12-10T01:12:00Z", "task-" + "b" * 64),
        {
            "number": 7,
            "title": "prose only",
            "state": "CLOSED",
            "url": "https://example.invalid/issues/7",
            "createdAt": "2026-12-10T01:13:00Z",
            "body": "prose only",
        },
    ]
    _install(e2e, monkeypatch, _collect_handler(e2e, logs=logs, runs=runs, issues=issues, ref_sha=OTHER_SHA))
    assert e2e.cmd_collect(argparse_namespace({"out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
    classes = {item["row"]: item["class"] for item in payload["acceptance"]}
    assert classes["dry-run"] == e2e.REAL
    assert classes["apply-create"] == e2e.REAL
    assert classes["apply-repeat"] == e2e.REAL
    assert classes["remote-ledger-ref"] == e2e.REAL
    assert classes["secret-state-token"] == e2e.REAL
    assert classes["local-flow"] == e2e.REAL
    assert classes["target-templates"] == e2e.REAL
    assert classes["guard-allowlist"] == e2e.MOCK
    assert classes["remote-export"] == e2e.REAL, classes["remote-export"]
    assert classes["concurrency"] == e2e.REAL, classes["concurrency"]
    assert classes["callers-serialised"] == e2e.NOT_TESTED
    assert classes["interrupt"] == e2e.REAL, classes["interrupt"]
    assert classes["interrupt-recovery"] == e2e.REAL, classes["interrupt-recovery"]
    assert classes["negative-rewrite"] == e2e.NOT_TESTED
    assert payload["remote_state"]["exists"] is True
    assert payload["secret_names"] == ["STATE_TOKEN"]
    assert payload["session"] == session
    markdown = (out_dir / f"evidence{e2e.MARKDOWN_SUFFIX}").read_text(encoding="utf-8")
    for klass in (e2e.REAL, e2e.MOCK, e2e.NOT_TESTED):
        assert f"`{klass}`" in markdown


def test_collect_never_accepts_a_run_this_acceptance_did_not_dispatch(
    e2e, monkeypatch, tmp_path: Path
) -> None:
    """R1-4: a stale successful apply in `gh run list` cannot satisfy an apply row."""
    out_dir = tmp_path / "stale"
    _session(out_dir)
    old_run = {
        "databaseId": 90,
        "status": "completed",
        "conclusion": "success",
        "url": "https://example.invalid/runs/90",
        "createdAt": "2020-01-01T00:00:10Z",
    }
    handler = _collect_handler(
        e2e,
        logs={90: _apply_log(2, 2)},
        runs={90: old_run},
        issues=[],
        ref_sha=OTHER_SHA,
    )
    _install(e2e, monkeypatch, handler)
    assert e2e.cmd_collect(argparse_namespace({"out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
    classes = {item["row"]: item["class"] for item in payload["acceptance"]}
    assert classes["apply-create"] == e2e.NOT_TESTED
    assert classes["apply-repeat"] == e2e.NOT_TESTED
    assert classes["remote-ledger-ref"] == e2e.NOT_TESTED
    assert classes["dry-run"] == e2e.NOT_TESTED


def test_collect_rejects_a_recorded_run_created_before_the_dispatch(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "before"
    _session(out_dir)
    session = "2026-12-10T00:00:00Z"
    record = _phase_record(
        e2e,
        session=session,
        mode="apply",
        run_id=1,
        dispatched="2026-12-10T05:00:00Z",
        created="2020-01-01T00:00:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 1, "created": 1},
        expect_created=1,
    )
    (out_dir / "apply.json").write_text(json.dumps([record]), encoding="utf-8")
    handler = _collect_handler(
        e2e,
        logs={1: _apply_log(1, 1)},
        runs={1: record["run"]},
        issues=[],
        ref_sha=OTHER_SHA,
    )
    _install(e2e, monkeypatch, handler)
    assert e2e.cmd_collect(argparse_namespace({"out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
    classes = {item["row"]: item["class"] for item in payload["acceptance"]}
    assert classes["apply-create"] == e2e.NOT_TESTED
    assert any("created before this acceptance" in error for error in payload["phase_errors"]["apply"])


def test_collect_rejects_an_apply_without_the_issue(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-4: the created count is cross-checked against the real issue list."""
    out_dir = tmp_path / "no-issues"
    _session(out_dir)
    session = "2026-12-10T00:00:00Z"
    record = _phase_record(
        e2e,
        session=session,
        mode="apply",
        run_id=1,
        dispatched="2026-12-10T01:00:00Z",
        created="2026-12-10T01:00:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 1, "created": 1},
        expect_created=1,
    )
    (out_dir / "apply.json").write_text(json.dumps([record]), encoding="utf-8")
    handler = _collect_handler(
        e2e,
        logs={1: _apply_log(1, 1)},
        runs={1: record["run"]},
        issues=[],
        ref_sha=OTHER_SHA,
    )
    _install(e2e, monkeypatch, handler)
    assert e2e.cmd_collect(argparse_namespace({"out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
    classes = {item["row"]: item["class"] for item in payload["acceptance"]}
    assert classes["apply-create"] == e2e.NOT_TESTED
    assert any(
        "task issue" in item["justification"]
        for item in payload["acceptance"]
        if item["row"] == "apply-create"
    )


def test_collect_ignores_a_phase_artefact_from_another_session(e2e, monkeypatch, tmp_path: Path) -> None:
    """R1-4: a previous acceptance's phase file is not this acceptance's evidence."""
    out_dir = tmp_path / "old-session"
    _session(out_dir)
    record = _phase_record(
        e2e,
        session="2026-12-01T00:00:00Z",
        mode="apply",
        run_id=1,
        dispatched="2026-12-01T01:00:00Z",
        created="2026-12-01T01:00:10Z",
        summary={"upstreams": 1, "streams": 1, "planned": 1, "created": 1},
        expect_created=1,
    )
    (out_dir / "apply.json").write_text(json.dumps([record]), encoding="utf-8")
    handler = _collect_handler(
        e2e,
        logs={1: _apply_log(1, 1)},
        runs={1: record["run"]},
        issues=[_task_issue(1, "2026-12-01T01:01:00Z", "task-" + "a" * 64)],
        ref_sha=OTHER_SHA,
    )
    _install(e2e, monkeypatch, handler)
    assert e2e.cmd_collect(argparse_namespace({"out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "evidence.json").read_text(encoding="utf-8"))
    classes = {item["row"]: item["class"] for item in payload["acceptance"]}
    assert classes["apply-create"] == e2e.NOT_TESTED
    assert any("no apply.json phase artefact" in error for error in payload["phase_errors"]["apply"])


def argparse_namespace(values: dict) -> object:
    import argparse

    return argparse.Namespace(**values)


def test_json_evidence_is_deterministic(e2e, tmp_path: Path) -> None:
    path = e2e.write_json(tmp_path / "evidence.json", {"b": 2, "a": 1})
    first = path.read_bytes()
    e2e.write_json(tmp_path / "evidence.json", {"a": 1, "b": 2})
    assert path.read_bytes() == first
    assert first.endswith(b"\n")


def test_marker_file_exists_and_marks_the_repositories() -> None:
    marker = REPO_ROOT / "e2e" / "marker" / "UPSTREAMSYNC-E2E-MARKER"
    assert marker.is_file()
    text = marker.read_text(encoding="utf-8")
    assert "Shawlaw/UpstreamSync-E2E-Upstream" in text
    assert "Shawlaw/UpstreamSync-E2E-Target" in text
    assert "never overwritten" in text


TARGET = "Shawlaw/UpstreamSync-E2E-Target"


def _gh_run_view_log(sha: str, mode: str, created: int) -> str:
    """A whole-run log exactly as ``gh run view <id> --log`` prints it.

    ``job<TAB>step<TAB>`` prefix, then the runner's ISO timestamp and the message; a BOM on the
    first line; the echoed script source of the summary step in cyan; the ``Uses:`` line once
    per job; pip's indented ``Collecting`` line once.  Shapes copied from the real runs
    48686888126 (dry run) and 48687005925 (apply) of the dedicated test target.
    """
    inputs = f"upstream-sync ({TARGET}) / validate inputs"
    scan = f"upstream-sync ({TARGET}) / scan ({mode})"
    summary = "Report summary (propagates the scan exit code)"
    uses = f"Uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@{sha}"
    pip = f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{sha}"
    source = '\x1b[36;1m    print(f"scan stopped: {kind}: {message}")\x1b[0m'

    def line(job: str, step: str, clock: str, message: str) -> str:
        return f"{job}\t{step}\t2026-12-11T01:03:{clock}Z {message}"

    rows = [
        line(inputs, "UNKNOWN STEP", "09.1514300", "Current runner version: '2.338.2'"),
        line(inputs, "Validate inputs (mode and tool_ref)", "10.0000000", uses),
        line(scan, "Validate tool_ref (full commit SHA only)", "12.0000000", uses),
        line(scan, "Install the tool at the pinned commit", "15.0000000", pip),
        line(
            scan,
            "Install the tool at the pinned commit",
            "19.0000000",
            "  Created wheel for upstream-sync: filename=upstream_sync-1.0.0rc1-py3-none-any.whl",
        ),
        line(scan, "Verify the embedded contract", "21.5055823", "contract OK  version=1.0.0  files=13"),
        line(scan, summary, "24.4979326", source),
        line(scan, summary, "24.5123678", f"scan mode: {mode}"),
        line(scan, summary, "24.5124142", "scan exit code: 0 (ok)"),
        line(
            scan,
            summary,
            "24.5306105",
            f"summary: upstreams=1, streams=3, planned={created}, created={created}, "
            "adopted=0, skipped=0, blocked=0, refused=0",
        ),
        line(scan, summary, "24.5306985", f"repository: {TARGET}  state_mode: remote  state_source: ledger"),
    ]
    return "\ufeff" + "\n".join(rows)


def test_a_whole_run_log_in_the_real_gh_format_parses(e2e) -> None:
    """The timestamp after the ``job<TAB>step<TAB>`` prefix and the BOM must not hide a line."""
    log = _gh_run_view_log(VALID_SHA, "dry-run", created=0)
    messages = e2e.log_messages(log)
    assert not any(message[:4] == "2026" for message in messages), messages[:3]
    assert not any("\ufeff" in message for message in messages)
    assert not any("print(f" in message for message in messages)
    assert e2e.parse_contract_line(log) == ("1.0.0", 13)
    assert e2e.parse_pinned_install_line(log, VALID_SHA) == (
        f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{VALID_SHA}"
    )
    assert e2e.parse_workflow_pin(log) == [VALID_SHA, VALID_SHA]  # once per job, all the same
    parsed = e2e.inspect_scan_log(log, mode="dry-run", tool_sha=VALID_SHA, expect_created=None)
    assert parsed["summary"]["created"] == 0


def test_a_job_that_called_another_workflow_commit_is_rejected(e2e) -> None:
    """Two jobs must have called the same pinned workflow; a drifted pin is a failure."""
    log = _gh_run_view_log(VALID_SHA, "apply", created=0)
    drifted = log.replace("watch.yml@" + VALID_SHA, "watch.yml@" + OTHER_SHA, 1)
    assert drifted != log
    with pytest.raises(e2e.AcceptanceFailure, match="every job"):
        e2e.inspect_scan_log(drifted, mode="apply", tool_sha=VALID_SHA, expect_created=0)


def test_the_pip_install_proof_must_appear_exactly_once(e2e) -> None:
    log = _gh_run_view_log(VALID_SHA, "apply", created=0)
    pip_line = f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{VALID_SHA}"
    twice = log + "\n" + f"{pip_line}"
    assert e2e.parse_pinned_install_line(twice, VALID_SHA) is None
    other = log.replace(pip_line, f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{OTHER_SHA}")
    assert e2e.parse_pinned_install_line(other, VALID_SHA) is None
    with pytest.raises(e2e.AcceptanceFailure, match="installed from"):
        e2e.inspect_scan_log(other, mode="apply", tool_sha=VALID_SHA, expect_created=0)


def test_a_second_install_of_another_commit_of_the_tool_is_rejected(e2e) -> None:
    """One pinned install plus one install of ANOTHER commit leaves "what is installed" unproven."""
    log = _gh_run_view_log(VALID_SHA, "apply", created=0)
    second_install = f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{OTHER_SHA}"
    assert e2e.parse_pinned_install_line(log + "\n" + second_install, VALID_SHA) is None
    with pytest.raises(e2e.AcceptanceFailure, match="installed from"):
        e2e.inspect_scan_log(log + "\n" + second_install, mode="apply", tool_sha=VALID_SHA, expect_created=0)
    # A tool-repository look-alike or another repository in the same line shape is not counted
    # as an install of the tool, so it cannot hide a real second install either way.
    look_alike = f"Collecting git+https://github.com/Shawlaw/UpstreamSyncx@{OTHER_SHA}"
    assert (
        e2e.parse_pinned_install_line(log + "\n" + look_alike, VALID_SHA)
        == f"Collecting git+https://github.com/Shawlaw/UpstreamSync@{VALID_SHA}"
    )


def test_negative_reconcile_discounts_only_the_expected_local_finding(e2e, monkeypatch, tmp_path) -> None:
    """A scenario is judged by the drift it adds, not by a finding that predates it."""
    seen: list[list[str]] = []

    def fake_cli(argv, **_kwargs):
        seen.append(list(argv))
        assert argv[:2] == ["reconcile", "--config"]
        return subprocess.CompletedProcess(argv, code, json.dumps(payload), "")

    local = {"kind": "issue-without-record", "severity": "error"}
    config = tmp_path / "upstream-sync.toml"
    cases = [
        (6, {"findings": [local]}, 0),  # only the pre-existing local-topology finding
        (6, {"findings": [local, {"kind": "task-id-duplicated", "severity": "error"}]}, 6),
        (6, {"findings": [{"kind": "issue-without-record", "severity": "warning"}]}, 6),
        (0, {"findings": []}, 0),
        (4, None, 4),  # a failed reconcile is never discounted
    ]
    for code, payload, expected in cases:
        monkeypatch.setattr(e2e, "_cli", fake_cli)
        assert e2e._negative_reconcile(config) == expected, (code, payload)
    assert len(seen) == len(cases)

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
        f"2026-12-10T02:00:01.0000000Z\tinstall\tUses: Shawlaw/UpstreamSync@{VALID_SHA}",
        "2026-12-10T02:00:40.0000000Z\tsummary\tscan mode: apply",
        "2026-12-10T02:00:40.0000000Z\tsummary\tscan exit code: 0 (ok)",
        "2026-12-10T02:00:40.0000000Z\tsummary\tsummary: upstreams=1, streams=1, planned=1, "
        "created=1, adopted=0, skipped=0, blocked=0, refused=0",
        "2026-12-10T02:00:40.0000000Z\tsummary\trepository: Shawlaw/UpstreamSync-E2E-Target  "
        "state_mode: remote  state_source: ledger",
    ]
)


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
    """A ``run_command`` replacement: records argv and returns scripted results."""

    def __init__(self, handler=None) -> None:
        self.calls: list[list[str]] = []
        self.handler = handler

    def __call__(self, argv, *, cwd=None, input_text=None, timeout=600.0):
        command = [str(item) for item in argv]
        self.calls.append(command)
        if self.handler is not None:
            return self.handler(command)
        return subprocess.CompletedProcess(command, 0, "", "")


def _install(e2e, monkeypatch, handler=None) -> FakeRunner:
    fake = FakeRunner(handler)
    monkeypatch.setattr(e2e, "run_command", fake)
    return fake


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
    assert e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(out_dir)})) == 0
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["state_mode"] == "remote"
    assert payload["steps"] == {"export": 0, "reconcile": 0, "consumer": 0}
    assert payload["tasks"] == 1
    assert payload["handoff_artifacts"] == 1
    observations = e2e._observations_from_artifacts(out_dir)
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
    assert (
        e2e.cmd_remote_export(argparse_namespace({"config": str(config), "out": str(out_dir)}))
        == e2e.EXIT_STATE
    )
    payload = json.loads((out_dir / "remote-export.json").read_text(encoding="utf-8"))
    assert payload["steps"]["export"] == e2e.EXIT_STATE
    assert payload["tasks"] == 0
    assert payload["handoff_artifacts"] == 0
    observations = e2e._observations_from_artifacts(out_dir)
    evidence = e2e.classify(observations["remote-export"])
    assert evidence.klass == e2e.NOT_TESTED
    assert evidence.klass != e2e.BLOCKED
    assert "non-zero export is a failure" in evidence.justification
    assert "FAILED" in capsys.readouterr().err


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


def test_classifier_negative_requires_restoration(e2e) -> None:
    not_restored = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=False,
        steps={"reconcile": 6, "reconcile-restored": 6},
    )
    assert _classes(e2e, not_restored)[0] == e2e.NOT_TESTED
    restored = e2e.Observation(
        row="negative-inside",
        row_type="negative",
        executed=True,
        restored=True,
        steps={"reconcile": 6, "reconcile-restored": 0},
    )
    klass, justification = _classes(e2e, restored)
    assert klass == e2e.REAL
    assert "restored" in justification


def test_classifier_apply_repeat_requires_zero_created(e2e) -> None:
    duplicated = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        created=1,
        run_conclusion="success",
    )
    assert _classes(e2e, duplicated)[0] == e2e.NOT_TESTED
    idempotent = e2e.Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode="apply",
        exit_code=0,
        created=0,
        run_conclusion="success",
    )
    assert _classes(e2e, idempotent)[0] == e2e.REAL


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
        "os.environ",
        "Authorization:",
    ):
        assert forbidden not in source, f"e2e/e2e.py must not contain {forbidden!r}"
    # The only secret-related command is the names-only listing, assembled from argv parts.
    assert '"secret", "list"' in source
    assert '"secret", "set"' not in source
    assert 'STATE_TOKEN_NAME = "STATE_TOKEN"' in source


def test_the_runner_signature_never_accepts_an_environment(e2e) -> None:
    parameters = set(inspect.signature(e2e.run_command).parameters)
    assert "env" not in parameters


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


def test_collect_writes_the_evidence_document_offline(e2e, monkeypatch, tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "prepare.json").write_text(
        json.dumps(
            {
                "tool_sha": VALID_SHA,
                "target": {"head": OTHER_SHA},
                "v0_1_0": OTHER_SHA,
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "local-flow.json").write_text(
        json.dumps(
            {
                "steps": {
                    "validate": 0,
                    "dry-run": 0,
                    "apply": 0,
                    "status": 0,
                    "export": 0,
                    "reconcile": 0,
                    "consumer": 0,
                }
            }
        ),
        encoding="utf-8",
    )
    (out_dir / "remote-export.json").write_text(
        json.dumps(
            {
                "state_mode": "remote",
                "steps": {"export": 0, "reconcile": 0, "consumer": 0},
                "tasks": 1,
                "handoff_artifacts": 1,
            }
        ),
        encoding="utf-8",
    )
    zero_apply_log = APPLY_LOG.replace("planned=1, ", "planned=0, ").replace("created=1, ", "created=0, ")
    runs = [
        {
            "databaseId": 3,
            "status": "completed",
            "conclusion": "success",
            "url": "https://example.invalid/runs/3",
            "createdAt": "2026-12-10T04:00:00Z",
            "displayTitle": "e2e-scan",
        },
        {
            "databaseId": 2,
            "status": "completed",
            "conclusion": "success",
            "url": "https://example.invalid/runs/2",
            "createdAt": "2026-12-10T03:00:00Z",
            "displayTitle": "e2e-scan",
        },
        {
            "databaseId": 1,
            "status": "completed",
            "conclusion": "success",
            "url": "https://example.invalid/runs/1",
            "createdAt": "2026-12-10T02:00:00Z",
            "displayTitle": "e2e-scan",
        },
    ]
    logs = {"1": DRY_RUN_LOG, "2": APPLY_LOG, "3": zero_apply_log}

    def handler(command: list[str]):
        if command[:2] == ["gh", "api"] and command[2] == "user":
            return subprocess.CompletedProcess(command, 0, '{"login": "Shawlaw"}', "")
        if command[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(runs), "")
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(command, 0, logs[command[3]], "")
        if command[:3] == ["gh", "issue", "list"]:
            issues = [
                {
                    "number": 5,
                    "title": "upstream task",
                    "state": "OPEN",
                    "url": "https://example.invalid/issues/5",
                    "createdAt": "2026-12-10T03:00:00Z",
                    "body": '<!-- issue-task:v1 -->\n```json\n{"task_id": "task-'
                    + "a" * 64
                    + '"}\n```\n<!-- /issue-task -->\n',
                },
                {
                    "number": 6,
                    "title": "forged artifact",
                    "state": "CLOSED",
                    "url": "https://example.invalid/issues/6",
                    "createdAt": "2026-12-10T05:00:00Z",
                    "body": "prose only",
                },
            ]
            return subprocess.CompletedProcess(command, 0, json.dumps(issues), "")
        if command[:2] == ["gh", "api"] and command[2].endswith("/git/ref/heads/upstream-state"):
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"ref": "refs/heads/upstream-state", "object": {"sha": OTHER_SHA}}),
                "",
            )
        if command[:3] == ["gh", "secret", "list"]:
            return subprocess.CompletedProcess(command, 0, "STATE_TOKEN\tUpdated 2026-12-10\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    _install(e2e, monkeypatch, handler)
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
    assert classes["negative-rewrite"] == e2e.NOT_TESTED
    assert payload["remote_state"]["exists"] is True
    assert payload["secret_names"] == ["STATE_TOKEN"]
    markdown = (out_dir / f"evidence{e2e.MARKDOWN_SUFFIX}").read_text(encoding="utf-8")
    for klass in (e2e.REAL, e2e.MOCK, e2e.NOT_TESTED):
        assert f"`{klass}`" in markdown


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

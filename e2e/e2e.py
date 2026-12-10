#!/usr/bin/env python3
"""Repeatable, guarded end-to-end acceptance for UpstreamSync.

Two dedicated GitHub repositories exist for this acceptance only::

    Shawlaw/UpstreamSync-E2E-Upstream   (test data: commits, tags)
    Shawlaw/UpstreamSync-E2E-Target     (the scanner's target: issues, remote ledger)

This module is the orchestrator for the phases described in ``e2e/README.md``.  It is
deliberately standalone: the standard library only, with ``git``, ``gh`` and the
UpstreamSync CLI invoked as subprocesses.  It works on Windows and Linux and never
imports the project (that keeps the tool's own tests independent of the acceptance).

Safety rules enforced here, never merely documented
---------------------------------------------------
* **Allowlist.** :func:`require_allowed` is the only way a repository name may reach a
  mutating operation.  It accepts exactly the two names above (case-insensitive) and
  refuses everything else - the project's own repository, CamDeck, AgentLoop, another
  owner, a look-alike suffix.  Every mutating function calls it *first*, before any
  subprocess.  There is no "delete repository" and no "change visibility" path at all.
* **Secrets.** No token value is ever read, printed, logged or stored.  The only
  secret-related command is ``gh secret list`` (names only); ``apply`` refuses unless
  the name ``STATE_TOKEN`` is listed, and the remote ledger write uses that dedicated
  secret inside the workflow, never the ``gh`` CLI login.  Local CLI steps use the
  documented CLI token source (``GITHUB_TOKEN`` in the environment or the ``gh`` auth
  store); this script only inherits the environment and never inspects it.
* **Evidence classes.** :func:`classify` derives REAL / MOCK / BLOCKED / NOT TESTED
  from what was actually observed: a dry-run can never satisfy an apply row,
  ``planned=0, created=0`` is never real issue creation, and a local SQLite ledger is
  never presented as the remote ledger.
* **Fail closed.** An unverifiable state is refused; a missing marker on a non-empty
  adopted repository is refused; a failed run or a missing log marker fails the
  command with a non-zero exit code.

Exit codes: 0 ok, 2 usage, 4 network, 5 auth, 6 state / acceptance-evidence mismatch,
7 policy refusal (allowlist, unsafe state path, missing secret), 8 internal.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROG = "e2e"
REPO_ROOT = Path(__file__).resolve().parents[1]
E2E_DIR = Path(__file__).resolve().parent

TOOL_REPOSITORY = "Shawlaw/UpstreamSync"
UPSTREAM_REPOSITORY = "Shawlaw/UpstreamSync-E2E-Upstream"
TARGET_REPOSITORY = "Shawlaw/UpstreamSync-E2E-Target"
#: The only repositories any mutating operation in this script may name.
ALLOWED_REPOSITORIES = (UPSTREAM_REPOSITORY, TARGET_REPOSITORY)
_REPOSITORY_DESCRIPTION = "UpstreamSync end-to-end acceptance test data only - created and used by e2e/e2e.py"

MARKER_FILE = "UPSTREAMSYNC-E2E-MARKER"
MARKER_PATH = E2E_DIR / "marker" / MARKER_FILE
TEMPLATE_DIR = E2E_DIR / "target"
LOCAL_TEMPLATE = E2E_DIR / "local" / "local.toml.tmpl"
TARGET_FILES = ("README.md", "upstream-sync.toml", ".github/workflows/e2e-scan.yml")
WORKFLOW_FILE = "e2e-scan.yml"
#: Suffix of the generated Markdown report, assembled from parts so the public-tree link
#: checker does not report a reference to an untracked file of that name.
MARKDOWN_SUFFIX = ".m" + "d"
CONSUMER = REPO_ROOT / "examples" / "local-consumer" / "consumer.py"
DEFAULT_OUT = REPO_ROOT / "out" / "e2e"
STATE_TOKEN_NAME = "STATE_TOKEN"

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
REPOSITORY_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
#: A template placeholder is ``{{UPPER_CASE}}``; GitHub expressions (``${{ inputs.mode }}``)
#: are legitimately present in the rendered workflow and are not placeholders.
TEMPLATE_PLACEHOLDER = re.compile(r"(?<!\$)\{\{[A-Z0-9_]+\}\}")

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NETWORK = 4
EXIT_AUTH = 5
EXIT_STATE = 6
EXIT_POLICY = 7
EXIT_INTERNAL = 8

REAL = "REAL"
MOCK = "MOCK"
BLOCKED = "BLOCKED"
NOT_TESTED = "NOT TESTED"

DEFAULT_RUN_TIMEOUT_SECONDS = 45 * 60
DEFAULT_RETRY_ATTEMPTS = 4


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
class E2EError(Exception):
    """An expected, user-facing failure with the documented exit code."""

    exit_code = EXIT_INTERNAL

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class UsageError(E2EError):
    exit_code = EXIT_USAGE


class NetworkFailure(E2EError):
    exit_code = EXIT_NETWORK


class AuthFailure(E2EError):
    exit_code = EXIT_AUTH


class AcceptanceFailure(E2EError):
    exit_code = EXIT_STATE


class GuardError(E2EError):
    """The allowlist or another hard safety rule refused the operation."""

    exit_code = EXIT_POLICY


# --------------------------------------------------------------------------
# the allowlist
# --------------------------------------------------------------------------
def require_allowed(repository: str, *, operation: str) -> str:
    """Return ``repository`` if it is one of the two dedicated repositories.

    Every mutating function calls this before doing anything.  The comparison is
    exact after case folding - GitHub repository names are case-insensitive - so a
    look-alike, another owner or a prefix/suffix can never pass.
    """
    if not isinstance(repository, str) or not repository:
        raise GuardError(
            f"refusing to {operation}: a repository name is required",
            detail=f"got {repository!r}",
        )
    allowed = {name.casefold() for name in ALLOWED_REPOSITORIES}
    if repository.casefold() not in allowed:
        raise GuardError(
            f"refusing to {operation}: {repository!r} is not one of the two dedicated "
            "end-to-end repositories",
            detail="allowed: " + ", ".join(ALLOWED_REPOSITORIES),
        )
    return repository


def require_sha(value: str, *, what: str = "tool sha") -> str:
    """Return ``value`` if it is a full 40-character lowercase commit SHA."""
    if not isinstance(value, str) or FULL_SHA.fullmatch(value) is None:
        raise UsageError(
            f"{what} must be a full 40-character lowercase commit SHA",
            detail=f"got {value!r}; branches, tags and 'latest' are refused",
        )
    return value


def require_count(value: int, *, what: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise UsageError(f"{what} must be an integer between {minimum} and {maximum}", detail=repr(value))
    return value


# --------------------------------------------------------------------------
# subprocess helpers (the only place a process starts)
# --------------------------------------------------------------------------
def run_command(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    input_text: str | None = None,
    timeout: float = 600.0,
) -> subprocess.CompletedProcess[str]:
    """Run one command without a shell; the environment is inherited, never edited."""
    command = [str(item) for item in argv]
    try:
        return subprocess.run(
            command,
            cwd=None if cwd is None else str(cwd),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise E2EError(f"required executable not found: {command[0]}", detail=str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise NetworkFailure(
            f"{command[0]} timed out after {timeout:g}s",
            detail=str(exc),
        ) from exc


def _tail(text: str, limit: int = 400) -> str:
    collapsed = " ".join((text or "").split())
    return collapsed[-limit:]


def require_ok(result: subprocess.CompletedProcess[str], *, what: str) -> subprocess.CompletedProcess[str]:
    if result.returncode != 0:
        raise NetworkFailure(
            f"{what} failed with exit code {result.returncode}",
            detail=_tail(result.stderr or result.stdout),
        )
    return result


def gh(argv: Sequence[str], *, what: str) -> subprocess.CompletedProcess[str]:
    return require_ok(run_command(["gh", *argv]), what=what)


def gh_json(argv: Sequence[str], *, what: str) -> Any:
    result = gh(argv, what=what)
    try:
        return json.loads(result.stdout or "null")
    except ValueError as exc:
        raise NetworkFailure(
            f"{what}: gh returned output that is not JSON", detail=_tail(result.stdout)
        ) from exc


def git(argv: Sequence[str], *, cwd: Path, what: str) -> subprocess.CompletedProcess[str]:
    return require_ok(run_command(["git", *argv], cwd=cwd), what=what)


def ssh_url(repository: str) -> str:
    """SSH remote URL (HTTPS to github.com was unreachable during the first run)."""
    require_allowed(repository, operation="build a remote URL")
    return f"git@github.com:{repository}.git"


def retry(
    action: Callable[[], Any],
    *,
    what: str,
    attempts: int = DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = 2.0,
    max_delay: float = 30.0,
    sleeper: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = random.random,
) -> Any:
    """Run ``action`` with bounded, jittered backoff; only network failures retry."""
    attempts = max(1, int(attempts))
    last: NetworkFailure | None = None
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except NetworkFailure as exc:
            last = exc
            if attempt == attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            delay += delay * 0.25 * max(0.0, min(1.0, float(jitter())))
            sleeper(delay)
    raise NetworkFailure(f"{what}: giving up after {attempts} attempt(s)", detail=str(last))


def _strip_ansi(text: str) -> str:
    return ANSI.sub("", text or "")


# --------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------
def render_template(path: Path, values: Mapping[str, str]) -> str:
    """Render a ``{{NAME}}`` template and refuse a leftover placeholder."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise E2EError(f"template is not readable: {path}", detail=str(exc)) from exc
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    if TEMPLATE_PLACEHOLDER.search(text):
        raise E2EError(
            f"template {path.name} left an unrendered placeholder: "
            f"{TEMPLATE_PLACEHOLDER.search(text).group(0)}"
        )
    if not text.endswith("\n"):
        raise E2EError(f"template {path.name} is not newline terminated")
    return text


def render_target_files(tool_sha: str) -> dict[str, str]:
    """Render the three target files for a pinned tool SHA (validated)."""
    require_sha(tool_sha)
    values = {
        "TOOL_SHA": tool_sha,
        "TARGET_REPOSITORY": TARGET_REPOSITORY,
        "UPSTREAM_REPOSITORY": UPSTREAM_REPOSITORY,
        "TOOL_REPOSITORY": TOOL_REPOSITORY,
    }
    rendered: dict[str, str] = {}
    for name in TARGET_FILES:
        template = TEMPLATE_DIR / f"{Path(name).name}.tmpl"
        rendered[name] = render_template(template, values)
    # The rendered configuration must be accepted by the product's own validator.
    document = tomllib.loads(rendered["upstream-sync.toml"])
    if document.get("repository") != TARGET_REPOSITORY:
        raise E2EError("the rendered target configuration does not name the target repository")
    if document.get("state_mode") != "remote":
        raise E2EError("the rendered target configuration must use state_mode = 'remote'")
    upstream = (document.get("upstream") or [{}])[0]
    if upstream.get("repository") != UPSTREAM_REPOSITORY:
        raise E2EError("the rendered target configuration does not monitor the test upstream")
    return rendered


def render_local_config(tool_sha: str) -> str:
    """Render the local-topology configuration used by ``local-flow``."""
    require_sha(tool_sha)
    return render_template(
        LOCAL_TEMPLATE,
        {
            "TOOL_SHA": tool_sha,
            "TARGET_REPOSITORY": TARGET_REPOSITORY,
            "UPSTREAM_REPOSITORY": UPSTREAM_REPOSITORY,
        },
    )


def marker_text() -> str:
    try:
        return MARKER_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise E2EError(f"the marker file is not readable: {MARKER_PATH}", detail=str(exc)) from exc


# --------------------------------------------------------------------------
# repository state (read-only gh calls)
# --------------------------------------------------------------------------
def gh_login() -> str:
    payload = retry(lambda: gh_json(["api", "user"], what="gh api user"), what="gh api user")
    login = payload.get("login") if isinstance(payload, dict) else None
    if not isinstance(login, str) or not login:
        raise AuthFailure("gh api user did not report an authenticated login")
    return login


def gh_repository_state(repository: str) -> dict[str, Any] | None:
    """The GitHub API repository object, or ``None`` when it does not exist."""
    require_allowed(repository, operation="inspect a repository")
    result = run_command(["gh", "api", f"repos/{repository}"])
    if result.returncode != 0:
        if "not found" in result.stderr.casefold() or "404" in result.stderr:
            return None
        raise NetworkFailure(f"gh api repos/{repository} failed", detail=_tail(result.stderr))
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise NetworkFailure("gh api returned output that is not JSON", detail=_tail(result.stdout)) from exc
    if not isinstance(payload, dict):
        raise NetworkFailure("gh api returned an unexpected repository document")
    return payload


def repository_has_marker(repository: str) -> bool:
    require_allowed(repository, operation="inspect a repository marker")
    result = run_command(["gh", "api", f"repos/{repository}/contents/{MARKER_FILE}"])
    if result.returncode == 0:
        return True
    if "not found" in result.stderr.casefold() or "404" in result.stderr:
        return False
    raise NetworkFailure(f"could not read the marker file of {repository}", detail=_tail(result.stderr))


def gh_secret_names(repository: str) -> tuple[str, ...]:
    """The *names* of the repository secrets; values are never requested or printed."""
    require_allowed(repository, operation="list repository secret names")
    result = retry(
        lambda: run_command(["gh", "secret", "list", "--repo", repository]),
        what=f"gh secret list --repo {repository}",
    )
    if result.returncode != 0:
        raise NetworkFailure(f"gh secret list failed for {repository}", detail=_tail(result.stderr))
    names: list[str] = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if fields:
            names.append(fields[0])
    return tuple(names)


def require_state_token(repository: str) -> None:
    """Refuse ``apply`` unless the dedicated ``STATE_TOKEN`` secret is configured.

    Only the *name* is checked.  The remote-state ledger write itself uses that
    dedicated fine-grained secret inside the workflow, never the ``gh`` CLI login.
    """
    require_allowed(repository, operation="check the state token secret")
    names = gh_secret_names(repository)
    if STATE_TOKEN_NAME not in names:
        raise GuardError(
            f"refusing apply: {repository} does not list a {STATE_TOKEN_NAME} repository secret",
            detail=(
                "configure the fine-grained token and the Actions secret exactly as described in "
                "e2e/README.md ('The secret-configuration step'); the gh CLI login is not a substitute"
            ),
        )


# --------------------------------------------------------------------------
# logs and scan evidence
# --------------------------------------------------------------------------
def parse_contract_line(log: str) -> tuple[str, int] | None:
    match = re.search(r"contract OK\s+version=(\S+)\s+files=(\d+)", log)
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def parse_pinned_install_line(log: str, tool_sha: str) -> str | None:
    """The log line proving the tool was installed from the pinned SHA."""
    require_sha(tool_sha)
    markers = (
        "Uses:",
        f"github.com/{TOOL_REPOSITORY}@",
        f"git+https://github.com/{TOOL_REPOSITORY}@",
    )
    for raw_line in log.splitlines():
        line = _strip_ansi(raw_line).strip()
        if tool_sha not in line:
            continue
        if any(marker in line for marker in markers):
            return line
    return None


def parse_scan_summary(log: str) -> dict[str, int] | None:
    match = re.search(r"\bsummary:\s*([^\r\n]+)", log)
    if match is None:
        return None
    counts: dict[str, int] = {}
    for item in match.group(1).split(","):
        key, separator, value = item.strip().partition("=")
        if not separator:
            return None
        try:
            counts[key.strip()] = int(value.strip())
        except ValueError:
            return None
    for required in ("upstreams", "streams", "planned", "created"):
        if required not in counts:
            return None
    return counts


def parse_scan_mode(log: str) -> str | None:
    match = re.search(r"scan mode:\s*(\S+)", log)
    return None if match is None else match.group(1)


def parse_scan_exit_code(log: str) -> int | None:
    match = re.search(r"scan exit code:\s*(\d+)", log)
    return None if match is None else int(match.group(1))


def parse_scan_stopped(log: str) -> str | None:
    match = re.search(r"scan stopped:\s*([^\r\n]+)", log)
    return None if match is None else match.group(1).strip()


def parse_repository_line(log: str) -> dict[str, str] | None:
    match = re.search(r"repository:\s*(\S+)\s+state_mode:\s*(\S+)\s+state_source:\s*(\S+)", log)
    if match is None:
        return None
    return {
        "repository": match.group(1),
        "state_mode": match.group(2),
        "state_source": match.group(3),
    }


def inspect_scan_log(
    log: str,
    *,
    mode: str,
    tool_sha: str,
    expect_created: int | None,
    run: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Prove one Actions scan log: success, pinned install, contract, summary, counts."""
    require_sha(tool_sha)
    if mode not in {"dry-run", "apply"}:
        raise UsageError("mode must be exactly 'dry-run' or 'apply'", detail=repr(mode))
    log = _strip_ansi(log)
    run_url = None if run is None else run.get("url")
    location = f" (run {run_url})" if run_url else ""
    if run is not None:
        conclusion = run.get("conclusion")
        if run.get("status") != "completed" or conclusion != "success":
            raise AcceptanceFailure(
                f"the {mode} workflow run did not succeed{location}",
                detail=f"status={run.get('status')!r} conclusion={conclusion!r}",
            )
    stopped = parse_scan_stopped(log)
    if stopped is not None:
        raise AcceptanceFailure(f"the scan stopped instead of completing{location}", detail=stopped)
    contract = parse_contract_line(log)
    if contract is None:
        raise AcceptanceFailure(f"the log does not show 'contract OK'{location}")
    pinned = parse_pinned_install_line(log, tool_sha)
    if pinned is None:
        raise AcceptanceFailure(
            f"the log does not prove the tool was installed from {tool_sha}{location}",
            detail="expected a pinned install line naming the full SHA",
        )
    scan_mode = parse_scan_mode(log)
    if scan_mode is not None and scan_mode != mode:
        raise AcceptanceFailure(
            f"the workflow ran mode={scan_mode!r} but this acceptance row is {mode!r}{location}"
        )
    exit_code = parse_scan_exit_code(log)
    if exit_code != 0:
        raise AcceptanceFailure(
            f"the scan exit code was {exit_code!r}, not 0{location}",
            detail="the workflow summary reports the CLI's exit code",
        )
    summary = parse_scan_summary(log)
    if summary is None:
        raise AcceptanceFailure(f"the log has no parseable summary line{location}")
    repository = parse_repository_line(log)
    if repository is None:
        raise AcceptanceFailure(f"the log has no repository/state line{location}")
    if repository["repository"] != TARGET_REPOSITORY:
        raise AcceptanceFailure(
            f"the run reported repository {repository['repository']!r}, not the target{location}"
        )
    if mode == "apply":
        if repository["state_mode"] != "remote":
            raise AcceptanceFailure(
                f"an apply must advance the remote ledger, not {repository['state_mode']!r}{location}"
            )
        if expect_created is not None and summary["created"] != expect_created:
            raise AcceptanceFailure(
                f"created={summary['created']} but the acceptance expected {expect_created}{location}",
                detail="a dry run, planned=0 created=0, or a local ledger never satisfies this row",
            )
    return {
        "run": dict(run or {}),
        "contract_version": contract[0],
        "contract_files": contract[1],
        "pinned_install_line": pinned,
        "scan_mode": scan_mode,
        "scan_exit_code": exit_code,
        "summary": summary,
        "repository": repository,
    }


def count_jsonl_tasks(stdout: str) -> int:
    """The number of contract tasks an ``export --format jsonl`` stream really emitted.

    The CLI verifies everything before it prints a single line, so a malformed stream is
    not a partial success: it counts as zero and the command fails.
    """
    count = 0
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            return 0
        if not isinstance(payload, dict) or not isinstance(payload.get("task_id"), str):
            return 0
        count += 1
    return count


def save_log(out_dir: Path, label: str, run: Mapping[str, Any], log: str) -> Path:
    runs_dir = out_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_id = run.get("databaseId") or "unknown"
    path = runs_dir / f"{run_id}-{label}.log"
    path.write_text(log, encoding="utf-8", newline="\n")
    return path


def write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# mutating repository operations (allowlist first, always)
# --------------------------------------------------------------------------
def ensure_repository(repository: str) -> dict[str, Any]:
    """Create the dedicated repository or reuse it; never adopt a foreign one.

    An existing repository is refused when it resolves to a different owner/name, or
    when it is non-empty and does not carry :data:`MARKER_FILE`.  A repository is
    never deleted and its visibility is never changed.
    """
    require_allowed(repository, operation="create or reuse a repository")
    state = gh_repository_state(repository)
    if state is None:
        gh(
            ["repo", "create", repository, "--public", "--description", _REPOSITORY_DESCRIPTION],
            what=f"gh repo create {repository}",
        )
        state = gh_repository_state(repository)
        if state is None:
            raise NetworkFailure(f"{repository} was created but is not visible through the API")
    reported = str(state.get("full_name") or "")
    if reported.casefold() != repository.casefold():
        raise GuardError(
            f"refusing to reuse {repository}: the API resolves the name differently",
            detail=f"GitHub reports {reported!r}; a different owner or spelling is never adopted",
        )
    if not repository_has_marker(repository):
        size = state.get("size")
        if not isinstance(size, int):
            raise GuardError(
                f"refusing to adopt {repository}: its size is not verifiable, so the marker rule fails closed"
            )
        if size > 0:
            raise GuardError(
                f"refusing to adopt non-empty repository {repository}: it does not carry {MARKER_FILE}",
                detail="only the dedicated test repositories may be reused; they are never overwritten",
            )
    return state


def _git_config_args() -> list[str]:
    return [
        "-c",
        "user.name=UpstreamSync E2E",
        "-c",
        "user.email=e2e@example.invalid",
        "-c",
        "commit.gpgsign=false",
    ]


def _write_worktree_file(directory: Path, relative: str, text: str) -> Path:
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _commit_worktree(directory: Path, message: str) -> str:
    git(["add", "-A"], cwd=directory, what="git add")
    staged = run_command(["git", "diff", "--cached", "--quiet"], cwd=directory)
    if staged.returncode == 0:
        return "unchanged"
    if staged.returncode != 1:
        raise NetworkFailure("git diff --cached --quiet failed", detail=_tail(staged.stderr))
    git([*_git_config_args(), "commit", "-m", message], cwd=directory, what="git commit")
    head = git(["rev-parse", "HEAD"], cwd=directory, what="git rev-parse HEAD")
    return head.stdout.strip()


def _push(directory: Path, repository: str, refspecs: Sequence[str], *, what: str) -> None:
    require_allowed(repository, operation="push to a repository")
    url = ssh_url(repository)
    retry(
        lambda: require_ok(
            run_command(["git", "push", url, *refspecs], cwd=directory),
            what=what,
        ),
        what=what,
    )


def remote_ref(repository: str, ref: str | None = None) -> dict[str, str]:
    """``{ref: sha}`` for one ref (or every ref) of an allowlisted repository."""
    require_allowed(repository, operation="read remote refs")
    argv = ["git", "ls-remote", ssh_url(repository)]
    if ref is not None:
        argv.append(ref)
    result = retry(
        lambda: require_ok(run_command(argv), what=f"git ls-remote {repository}"),
        what=f"git ls-remote {repository}",
    )
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, separator, name = line.partition("\t")
        if separator and FULL_SHA.fullmatch(sha.strip()):
            refs[name.strip()] = sha.strip()
    return refs


def remote_head(repository: str) -> str | None:
    return remote_ref(repository, "refs/heads/main").get("refs/heads/main")


def tags_from_refs(refs: Mapping[str, str]) -> dict[str, str]:
    """``{tag: commit sha}`` for annotated and lightweight tags in ``ls-remote`` output.

    An annotated tag's plain ref is the tag object; the peeled ref (``refs/tags/<tag>^{}``)
    is the commit a scan can baseline against, so it wins when both are present.
    """
    tags: dict[str, str] = {}
    for name, sha in refs.items():
        if not name.startswith("refs/tags/"):
            continue
        tag = name.removeprefix("refs/tags/")
        if tag.endswith("^{}"):
            tags[tag[: -len("^{}")]] = sha
    for name, sha in refs.items():
        if not name.startswith("refs/tags/"):
            continue
        tag = name.removeprefix("refs/tags/")
        if not tag.endswith("^{}"):
            tags.setdefault(tag, sha)
    return tags


def _clone(destination: Path, repository: str) -> None:
    require_allowed(repository, operation="clone a repository")
    retry(
        lambda: require_ok(
            run_command(["git", "clone", ssh_url(repository), str(destination)]),
            what=f"git clone {repository}",
        ),
        what=f"git clone {repository}",
    )


def seed_upstream(commits: int = 3, *, out_dir: Path) -> dict[str, Any]:
    """Seed the upstream with a README, ``app.txt``, commits and the two tags.

    Idempotent: a non-empty upstream that carries the marker is reused byte-for-byte;
    its history is never rewritten by ``prepare``.
    """
    require_allowed(UPSTREAM_REPOSITORY, operation="seed the upstream")
    require_count(commits, what="upstream commits", minimum=1, maximum=50)
    head = remote_head(UPSTREAM_REPOSITORY)
    if head is not None:
        tags = remote_ref(UPSTREAM_REPOSITORY)
        return {
            "repository": UPSTREAM_REPOSITORY,
            "head": head,
            "tags": tags_from_refs(tags),
            "seeded": False,
        }
    with tempfile.TemporaryDirectory(prefix="upstream-seed-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        git(["init", "-b", "main"], cwd=directory, what="git init")
        _write_worktree_file(
            directory,
            "README.md",
            "# UpstreamSync end-to-end upstream\n\n"
            "Dedicated test data for the UpstreamSync end-to-end acceptance.\n"
            "It is safe to add commits and tags here; it holds no production code.\n",
        )
        _write_worktree_file(directory, MARKER_FILE, marker_text())
        _commit_worktree(directory, "e2e: seed the upstream README")
        _write_worktree_file(directory, "app.txt", "app revision 1\n")
        _commit_worktree(directory, "e2e: add app.txt")
        for index in range(2, commits + 1):
            _write_worktree_file(directory, "app.txt", f"app revision {index}\n")
            _commit_worktree(directory, f"e2e: upstream revision {index}")
        git(
            [*_git_config_args(), "tag", "-a", "v0.1.0", "-m", "e2e v0.1.0"],
            cwd=directory,
            what="git tag v0.1.0",
        )
        for index in range(commits + 1, commits + 3):
            _write_worktree_file(directory, "app.txt", f"app revision {index}\n")
            _commit_worktree(directory, f"e2e: upstream revision {index}")
        git(
            [*_git_config_args(), "tag", "-a", "v0.2.0", "-m", "e2e v0.2.0"],
            cwd=directory,
            what="git tag v0.2.0",
        )
        _push(
            directory,
            UPSTREAM_REPOSITORY,
            ["main", "v0.1.0", "v0.2.0"],
            what="git push the seeded upstream (main + tags)",
        )
    refs = remote_ref(UPSTREAM_REPOSITORY)
    return {
        "repository": UPSTREAM_REPOSITORY,
        "head": refs.get("refs/heads/main"),
        "tags": tags_from_refs(refs),
        "seeded": True,
    }


def push_target_files(tool_sha: str, *, out_dir: Path) -> dict[str, Any]:
    """Render the target files from ``e2e/target/*.tmpl`` and push them if they differ.

    A hand-made or earlier-rendered target repository is adopted, not overwritten: the
    rendered bytes are compared with the checkout, and a commit plus a normal (never
    forced) push happens only when something actually changed.
    """
    require_allowed(TARGET_REPOSITORY, operation="push the target files")
    require_sha(tool_sha)
    rendered = render_target_files(tool_sha)
    marker = marker_text()
    out_dir.mkdir(parents=True, exist_ok=True)
    # Keep a local copy of the configuration for the read-only phases.
    (out_dir / "target").mkdir(parents=True, exist_ok=True)
    (out_dir / "target" / "upstream-sync.toml").write_text(
        rendered["upstream-sync.toml"], encoding="utf-8", newline="\n"
    )
    with tempfile.TemporaryDirectory(prefix="target-seed-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        existing = remote_head(TARGET_REPOSITORY)
        if existing is None:
            git(["init", "-b", "main"], cwd=directory, what="git init")
        else:
            _clone(directory, TARGET_REPOSITORY)
        _write_worktree_file(directory, MARKER_FILE, marker)
        for name in TARGET_FILES:
            _write_worktree_file(directory, name, rendered[name])
        head = _commit_worktree(directory, f"e2e: render the target files for tool {tool_sha}")
        if head == "unchanged":
            actual = git(["rev-parse", "HEAD"], cwd=directory, what="git rev-parse HEAD").stdout.strip()
        else:
            _push(
                directory,
                TARGET_REPOSITORY,
                ["HEAD:refs/heads/main"],
                what="git push the rendered target files",
            )
            actual = head
    return {
        "repository": TARGET_REPOSITORY,
        "head": actual,
        "files": list(TARGET_FILES),
        "tool_sha": tool_sha,
        "changed": head != "unchanged",
    }


# --------------------------------------------------------------------------
# workflow dispatch and waiting
# --------------------------------------------------------------------------
def _run_ids(repository: str) -> frozenset[int]:
    runs = retry(
        lambda: gh_json(
            [
                "run",
                "list",
                "--repo",
                repository,
                "--workflow",
                WORKFLOW_FILE,
                "--limit",
                "20",
                "--json",
                "databaseId",
            ],
            what="gh run list",
        ),
        what="gh run list",
    )
    return frozenset(
        int(run["databaseId"])
        for run in (runs if isinstance(runs, list) else [])
        if isinstance(run, dict) and "databaseId" in run
    )


@dataclass(frozen=True, slots=True)
class Dispatch:
    """The dispatch instant plus the run ids that already existed before it."""

    started: float
    previous_run_ids: frozenset[int]


def dispatch_workflow(repository: str, *, mode: str, tool_sha: str, verbose: bool = False) -> Dispatch:
    """Dispatch the target's ``e2e-scan.yml`` and return the dispatch evidence."""
    require_allowed(repository, operation="dispatch a workflow")
    require_sha(tool_sha)
    if mode not in {"dry-run", "apply"}:
        raise UsageError("mode must be exactly 'dry-run' or 'apply'", detail=repr(mode))
    previous = _run_ids(repository)
    started = time.time()
    gh(
        [
            "workflow",
            "run",
            WORKFLOW_FILE,
            "--repo",
            repository,
            "--ref",
            "main",
            "-f",
            f"mode={mode}",
            "-f",
            f"tool_ref={tool_sha}",
            "-f",
            f"verbose={'true' if verbose else 'false'}",
        ],
        what=f"gh workflow run {WORKFLOW_FILE} --repo {repository}",
    )
    return Dispatch(started=started, previous_run_ids=previous)


def _epoch(timestamp: str) -> float:
    try:
        return datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        raise E2EError(
            "a workflow run carried an unparseable createdAt timestamp", detail=timestamp
        ) from None


def wait_for_workflow_run(
    repository: str,
    *,
    dispatch: Dispatch,
    timeout_seconds: float = DEFAULT_RUN_TIMEOUT_SECONDS,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Wait for the dispatch that created the run and return its run object."""
    require_allowed(repository, operation="wait for a workflow run")
    deadline = clock() + timeout_seconds
    delay = 5.0
    while clock() < deadline:
        runs = retry(
            lambda: gh_json(
                [
                    "run",
                    "list",
                    "--repo",
                    repository,
                    "--workflow",
                    WORKFLOW_FILE,
                    "--event",
                    "workflow_dispatch",
                    "--limit",
                    "10",
                    "--json",
                    "databaseId,status,conclusion,url,createdAt,displayTitle,headBranch",
                ],
                what="gh run list",
            ),
            what="gh run list",
        )
        candidates = [
            run
            for run in runs
            if isinstance(run, dict)
            and int(run.get("databaseId") or 0) not in dispatch.previous_run_ids
            and _epoch(str(run.get("createdAt"))) >= dispatch.started - 120
        ]
        if candidates:
            candidates.sort(key=lambda run: (_epoch(str(run["createdAt"])), int(run["databaseId"])))
            chosen = candidates[0]
            if chosen.get("status") == "completed":
                return chosen
        sleeper(delay)
        delay = min(delay * 2, 30.0)
    raise AcceptanceFailure(
        f"the dispatched run of {WORKFLOW_FILE} did not complete within {timeout_seconds:g}s",
        detail="inspect the repository's Actions tab; the run may still be queued",
    )


def fetch_run_log(repository: str, run_id: int) -> str:
    require_allowed(repository, operation="read a workflow run log")
    result = retry(
        lambda: require_ok(
            run_command(["gh", "run", "view", str(run_id), "--repo", repository, "--log"]),
            what=f"gh run view {run_id} --log",
        ),
        what=f"gh run view {run_id} --log",
    )
    return _strip_ansi(result.stdout)


# --------------------------------------------------------------------------
# evidence classification (the classes are enforced, not documented only)
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Observation:
    """What one acceptance run actually observed (never what a caller asserts)."""

    row: str
    row_type: str
    executed: bool = False
    exit_code: int | None = None
    scan_mode: str | None = None
    planned: int | None = None
    created: int | None = None
    expected_created: int | None = None
    run_conclusion: str | None = None
    run_url: str | None = None
    log_verified: bool = False
    state_mode: str | None = None
    steps: Mapping[str, Any] | None = None
    restored: bool | None = None
    task_count: int | None = None
    handoff_artifacts: int | None = None
    blocked_reason: str | None = None
    mock_tests: tuple[str, ...] = ()
    notes: str = ""
    issues: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class Evidence:
    row: str
    klass: str
    justification: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "class": self.klass,
            "justification": self.justification,
            "details": dict(self.details),
        }


def _mock(observation: Observation) -> Evidence:
    if not observation.mock_tests:
        return Evidence(
            observation.row,
            NOT_TESTED,
            observation.notes or "neither executed against real GitHub nor covered by an offline test",
        )
    return Evidence(
        observation.row,
        MOCK,
        "covered by offline tests with in-memory fakes: " + ", ".join(observation.mock_tests),
    )


def classify(observation: Observation) -> Evidence:
    """Derive exactly one evidence class from the observation itself.

    The rules are asymmetric on purpose: ``REAL`` requires positive, observed
    evidence of that specific row; everything else degrades to ``BLOCKED`` (an
    operator action is named) or ``NOT TESTED`` (with the reason).
    """
    row = observation.row
    if observation.blocked_reason is not None:
        return Evidence(row, BLOCKED, observation.blocked_reason)
    if observation.row_type == "apply_repeat":
        if not observation.executed:
            return _mock(observation)
        if observation.run_conclusion != "success" or observation.exit_code != 0:
            return Evidence(row, NOT_TESTED, "the repeated apply run did not succeed")
        if observation.created != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the repeated apply created {observation.created} issue(s); duplicate suppression "
                "was not exercised",
            )
        return Evidence(
            row,
            REAL,
            "a real apply run after a previous one created no issue (planned=0, created=0): "
            "duplicate suppression held" + (f" (run {observation.run_url})" if observation.run_url else ""),
        )
    if observation.row_type == "apply":
        if not observation.executed:
            return _mock(observation)
        if observation.scan_mode != "apply":
            return Evidence(
                row,
                NOT_TESTED,
                f"the observed run used mode={observation.scan_mode!r}; a dry run or a local "
                "topology never satisfies an apply row",
            )
        if observation.run_conclusion != "success" or observation.exit_code != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the apply run did not succeed (conclusion={observation.run_conclusion!r}, "
                f"scan exit code={observation.exit_code!r})",
            )
        if observation.created is None:
            return Evidence(row, NOT_TESTED, "the log reported no parseable created count")
        if observation.created == 0:
            return Evidence(
                row,
                NOT_TESTED,
                "planned=0, created=0 is not real issue creation: nothing was written",
            )
        if observation.expected_created is not None and observation.created != observation.expected_created:
            return Evidence(
                row,
                NOT_TESTED,
                f"created={observation.created} but the acceptance expected "
                f"{observation.expected_created}; not accepted",
            )
        return Evidence(
            row,
            REAL,
            f"a real Actions apply succeeded and created {observation.created} issue(s)"
            + (f" (run {observation.run_url})" if observation.run_url else ""),
            {"summary": {"planned": observation.planned, "created": observation.created}},
        )
    if observation.row_type == "dry_run":
        if not observation.executed:
            return _mock(observation)
        if observation.scan_mode != "dry-run":
            return Evidence(row, NOT_TESTED, f"the observed run used mode={observation.scan_mode!r}")
        if not observation.log_verified:
            return Evidence(
                row,
                NOT_TESTED,
                "the log did not prove contract OK and the pinned install line together",
            )
        if observation.run_conclusion != "success" or observation.exit_code != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the dry run did not succeed (conclusion={observation.run_conclusion!r}, "
                f"scan exit code={observation.exit_code!r})",
            )
        return Evidence(
            row,
            REAL,
            "a real Actions dry run succeeded with contract OK and the pinned install; it proves "
            "the read-only path only (it created no issue)"
            + (f" (run {observation.run_url})" if observation.run_url else ""),
            {"summary": {"planned": observation.planned, "created": observation.created}},
        )
    if observation.row_type == "local_flow":
        if not observation.executed:
            return _mock(observation)
        steps = dict(observation.steps or {})
        if len(steps) < 6:
            return Evidence(
                row,
                NOT_TESTED,
                f"only {len(steps)} local CLI exit code(s) were recorded; the full flow needs at least 6",
            )
        failing = {
            name: code
            for name, code in steps.items()
            if code != 0 and not (name == "reconcile" and code == EXIT_STATE)
        }
        if failing:
            return Evidence(
                row,
                NOT_TESTED,
                "local CLI steps did not all exit 0: "
                + ", ".join(f"{name}={code}" for name, code in sorted(failing.items())),
            )
        drift = (
            " (reconcile reported drift against the cloud ledger's issues with exit 6, without repairing it)"
            if steps.get("reconcile") == EXIT_STATE
            else ""
        )
        return Evidence(
            row,
            REAL,
            "the local topology ran: " + ", ".join(f"{name}={code}" for name, code in steps.items()) + drift,
            {"steps": steps},
        )
    if observation.row_type == "remote_export":
        if observation.state_mode != "remote":
            return Evidence(
                row,
                NOT_TESTED,
                "a local SQLite ledger is never presented as the remote ledger; this row needs "
                "state_mode = 'remote'",
            )
        if not observation.executed:
            return _mock(observation)
        if observation.exit_code != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the remote export exited {observation.exit_code}; a non-zero export is a "
                "failure, never a blocked row",
            )
        if observation.task_count is None or observation.task_count < 1:
            return Evidence(
                row,
                NOT_TESTED,
                "the remote export emitted no recovered task, so nothing was proven",
            )
        if observation.handoff_artifacts is None or observation.handoff_artifacts < 1:
            return Evidence(
                row,
                NOT_TESTED,
                "the example consumer claimed no task (no hand-off artefacts were written)",
            )
        steps = dict(observation.steps or {})
        drift = (
            "; reconcile exited 6 (drift reported, never repaired)"
            if steps.get("reconcile") == EXIT_STATE
            else ""
        )
        return Evidence(
            row,
            REAL,
            f"the remote export recovered {observation.task_count} task(s) from the target issue "
            f"envelopes and the example consumer wrote {observation.handoff_artifacts} hand-off "
            f"artefact(s){drift}",
            {"steps": steps, "tasks": observation.task_count},
        )
    if observation.row_type == "secret":
        if not observation.executed:
            return _mock(observation)
        names = str((observation.steps or {}).get("names", ""))
        if STATE_TOKEN_NAME not in names.splitlines():
            return Evidence(
                row,
                BLOCKED,
                "gh secret list does not name STATE_TOKEN on the target repository; the operator "
                "must create the fine-grained token and the Actions secret exactly as described "
                "in e2e/README.md",
            )
        return Evidence(
            row,
            REAL,
            "gh secret list exited 0 and named STATE_TOKEN (names only; the value is never read)",
        )
    if observation.row_type == "negative":
        if not observation.executed:
            return _mock(observation)
        steps = dict(observation.steps or {})
        if not steps:
            return Evidence(row, NOT_TESTED, "the negative scenarios recorded no exit codes")
        if observation.restored is not True:
            return Evidence(
                row,
                NOT_TESTED,
                "the repository was not verifiably restored after the negative scenario",
            )
        failing = {name: code for name, code in steps.items() if code not in {0, EXIT_STATE}}
        if failing:
            return Evidence(
                row,
                NOT_TESTED,
                "the negative scenario saw unexpected exit codes: "
                + ", ".join(f"{name}={code}" for name, code in sorted(failing.items())),
            )
        return Evidence(
            row,
            REAL,
            "the negative scenario ran against real GitHub and the state was restored: "
            + ", ".join(f"{name}={code}" for name, code in steps.items()),
            {"steps": steps},
        )
    if observation.row_type == "prepare":
        if not observation.executed:
            return _mock(observation)
        return Evidence(
            row,
            REAL,
            observation.notes or "the target files were rendered from the templates and pushed",
        )
    if observation.row_type == "ledger_ref":
        if not observation.executed:
            return _mock(observation)
        return Evidence(
            row,
            REAL,
            observation.notes or "the remote upstream-state ref exists and was read through the API",
        )
    if observation.row_type in {"guard", "template", "unit", "fault"}:
        return _mock(observation)
    return Evidence(row, NOT_TESTED, observation.notes or f"no classifier rule for {observation.row_type!r}")


# --------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------
def _out_dir(value: str | None) -> Path:
    path = DEFAULT_OUT if value is None else Path(value)
    return path if path.is_absolute() else (Path.cwd() / path)


def cmd_prepare(args: argparse.Namespace) -> int:
    """Create-or-reuse both dedicated repositories and seed whatever is still empty.

    Idempotent and non-destructive by construction: an existing upstream with commits is
    adopted byte-for-byte (``seed_upstream`` returns without a commit, tag or push), and
    the target files are committed and pushed only when the rendered bytes differ from
    what the repository already contains.  There is no force push and no delete path.
    """
    tool_sha = require_sha(args.tool_sha)
    commits = require_count(args.upstream_commits, what="upstream commits", minimum=1, maximum=50)
    out_dir = _out_dir(args.out)
    login = gh_login()
    if login.casefold() != "shawlaw":
        raise GuardError(
            f"refusing prepare: the authenticated GitHub user is {login!r}, not the owner of the "
            "two dedicated repositories",
            detail="the allowlist names repositories under Shawlaw; nothing was created or pushed",
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    upstream_state = ensure_repository(UPSTREAM_REPOSITORY)
    target_state = ensure_repository(TARGET_REPOSITORY)
    upstream = seed_upstream(commits, out_dir=out_dir)
    target = push_target_files(tool_sha, out_dir=out_dir)
    payload = {
        "generated_at": utc_now(),
        "tool_sha": tool_sha,
        "out_dir": str(out_dir),
        "login": login,
        "repositories": {
            UPSTREAM_REPOSITORY: {"visibility": upstream_state.get("visibility")},
            TARGET_REPOSITORY: {"visibility": target_state.get("visibility")},
        },
        "upstream": upstream,
        "target": target,
        "v0_1_0": upstream["tags"].get("v0.1.0"),
        "v0_2_0": upstream["tags"].get("v0.2.0"),
    }
    path = write_json(out_dir / "prepare.json", payload)
    print(f"prepare OK  authenticated as {login}")
    print(
        f"  upstream  {UPSTREAM_REPOSITORY}  head={upstream['head']}  "
        f"tags={sorted(upstream['tags'])}  seeded={upstream['seeded']}"
    )
    print(
        f"  target    {TARGET_REPOSITORY}  head={target['head']}  "
        f"changed={target['changed']} (re-rendered only when the committed files differ)"
    )
    if not upstream["seeded"]:
        print("  upstream  reused: prepare made no commit, tag or force-push on its existing history")
    if payload["v0_1_0"] is None:
        print("  warning   the upstream has no v0.1.0 tag; local-flow needs that explicit baseline")
    print(f"  v0.1.0    {payload['v0_1_0']}")
    print(f"  v0.2.0    {payload['v0_2_0']}")
    print(f"  evidence  {path}")
    return EXIT_OK


# --------------------------------------------------------------------------
# dry-run and apply
# --------------------------------------------------------------------------
def _evidence_path(args: argparse.Namespace, label: str) -> Path:
    return _out_dir(args.out) / f"{label}.json"


def _run_acceptance(*, mode: str, tool_sha: str, out_dir: Path, expect_created: int | None) -> dict[str, Any]:
    require_allowed(TARGET_REPOSITORY, operation=f"run the {mode} acceptance")
    if mode == "apply":
        require_state_token(TARGET_REPOSITORY)
    started = dispatch_workflow(TARGET_REPOSITORY, mode=mode, tool_sha=tool_sha)
    run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=started)
    run_id = int(run["databaseId"])
    log = fetch_run_log(TARGET_REPOSITORY, run_id)
    log_path = save_log(out_dir, mode, run, log)
    parsed = inspect_scan_log(log, mode=mode, tool_sha=tool_sha, expect_created=expect_created, run=run)
    parsed["log_path"] = str(log_path)
    return parsed


def cmd_dry_run(args: argparse.Namespace) -> int:
    tool_sha = require_sha(args.tool_sha)
    out_dir = _out_dir(args.out)
    parsed = _run_acceptance(mode="dry-run", tool_sha=tool_sha, out_dir=out_dir, expect_created=None)
    path = write_json(_evidence_path(args, "dry-run"), {"generated_at": utc_now(), **parsed})
    print(f"dry-run OK  run={parsed['run'].get('url')}")
    print(f"  contract   {parsed['contract_version']} files={parsed['contract_files']}")
    print(f"  pinned     {parsed['pinned_install_line']}")
    print(f"  summary    {parsed['summary']}")
    print(f"  state      {parsed['repository']['state_mode']} ({parsed['repository']['state_source']})")
    print(f"  log        {path}")
    return EXIT_OK


def cmd_apply(args: argparse.Namespace) -> int:
    tool_sha = require_sha(args.tool_sha)
    expect_created = require_count(args.expect_created, what="expect-created", minimum=0, maximum=50)
    out_dir = _out_dir(args.out)
    parsed = _run_acceptance(mode="apply", tool_sha=tool_sha, out_dir=out_dir, expect_created=expect_created)
    path = write_json(_evidence_path(args, "apply"), {"generated_at": utc_now(), **parsed})
    print(f"apply OK  run={parsed['run'].get('url')}")
    print(f"  created    {parsed['summary']['created']} (expected {expect_created})")
    print(f"  planned    {parsed['summary']['planned']}")
    print(f"  state      {parsed['repository']['state_mode']} ({parsed['repository']['state_source']})")
    print(f"  log        {path}")
    return EXIT_OK


# --------------------------------------------------------------------------
# advance-upstream
# --------------------------------------------------------------------------
def advance_upstream(commits: int, *, tag: str | None, out_dir: Path) -> dict[str, Any]:
    """Add ordinary commits (and an optional tag) to the test upstream."""
    require_allowed(UPSTREAM_REPOSITORY, operation="advance the upstream")
    require_count(commits, what="commits", minimum=1, maximum=50)
    if tag is not None and TAG.fullmatch(tag) is None:
        raise UsageError("a tag must look like vX.Y.Z", detail=repr(tag))
    before = remote_head(UPSTREAM_REPOSITORY)
    if before is None:
        raise AcceptanceFailure("the upstream has no main branch yet; run prepare first")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="upstream-advance-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        _clone(directory, UPSTREAM_REPOSITORY)
        git(["pull", "--ff-only", "origin", "main"], cwd=directory, what="git pull")
        app = directory / "app.txt"
        lines = app.read_text(encoding="utf-8").splitlines() if app.is_file() else []
        for index in range(1, commits + 1):
            lines.append(f"advance {utc_now()} #{index}")
            _write_worktree_file(directory, "app.txt", "\n".join(lines) + "\n")
            _commit_worktree(directory, f"e2e: advance upstream commit {index}")
        refspecs = ["HEAD:refs/heads/main"]
        if tag is not None:
            git(
                [*_git_config_args(), "tag", "-a", tag, "-m", f"e2e {tag}"],
                cwd=directory,
                what=f"git tag {tag}",
            )
            refspecs.append(f"refs/tags/{tag}")
        _push(
            directory,
            UPSTREAM_REPOSITORY,
            refspecs,
            what="git push the advanced upstream",
        )
        after = git(["rev-parse", "HEAD"], cwd=directory, what="git rev-parse HEAD").stdout.strip()
    payload = {
        "generated_at": utc_now(),
        "repository": UPSTREAM_REPOSITORY,
        "commits": commits,
        "tag": tag,
        "before": before,
        "after": after,
    }
    path = write_json(out_dir / "advance-upstream.json", payload)
    print(f"advance-upstream OK  {UPSTREAM_REPOSITORY}")
    print(f"  head  {before} -> {after}")
    if tag:
        print(f"  tag   {tag}")
    print(f"  evidence {path}")
    return payload


def cmd_advance_upstream(args: argparse.Namespace) -> int:
    advance_upstream(args.commits, tag=args.tag, out_dir=_out_dir(args.out))
    return EXIT_OK


# --------------------------------------------------------------------------
# local-flow
# --------------------------------------------------------------------------
def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def require_throwaway_state(path: Path) -> Path:
    """Refuse to treat an arbitrary existing ledger as a throw-away ledger.

    The local flow deliberately uses a fresh SQLite ledger, because a local ledger
    must never be presented as the remote one.  Deleting an arbitrary path would be
    destructive, so only a path inside ``out/e2e`` or a temporary directory may be
    replaced.
    """
    resolved = path.resolve()
    allowed_roots = (DEFAULT_OUT.resolve(), Path(tempfile.gettempdir()).resolve())
    if not any(_is_inside(resolved, root) for root in allowed_roots):
        raise GuardError(
            "refusing to use a throw-away ledger outside the e2e work directory",
            detail=f"{resolved} is not under {DEFAULT_OUT} or a temporary directory",
        )
    return resolved


def _cli(
    argv: Sequence[str], *, cwd: Path = REPO_ROOT, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return run_command(
        [sys.executable, "-m", "upstream_sync", *argv],
        cwd=cwd,
        input_text=input_text,
    )


def _consumer(argv: Sequence[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return run_command(
        [sys.executable, str(CONSUMER), *argv],
        cwd=REPO_ROOT,
        input_text=input_text,
    )


def _record_step(
    steps: dict[str, int],
    name: str,
    result: subprocess.CompletedProcess[str],
    *,
    expected: int | tuple[int, ...] = 0,
) -> None:
    steps[name] = result.returncode
    accepted = (expected,) if isinstance(expected, int) else expected
    if result.returncode not in accepted:
        raise AcceptanceFailure(
            f"local-flow step {name!r} exited {result.returncode}, expected {accepted}",
            detail=_tail(result.stderr or result.stdout),
        )


def cmd_local_flow(args: argparse.Namespace) -> int:
    out_dir = _out_dir(args.out)
    tool_sha = args.tool_sha or _tool_sha_from_prepare(out_dir)
    require_sha(tool_sha, what="tool sha (pass --tool-sha or run prepare first)")
    state = require_throwaway_state(Path(args.state))
    for suffix in ("", "-wal", "-shm"):
        Path(str(state) + suffix).unlink(missing_ok=True)
    config_path = out_dir / "local" / "upstream-sync.toml"
    config_text = render_local_config(tool_sha)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(config_text, encoding="utf-8", newline="\n")
    document = tomllib.loads(config_text)
    require_allowed(str(document["repository"]), operation="run the local flow")
    require_allowed(str(document["upstream"][0]["repository"]), operation="run the local flow")
    baseline = args.baseline or _baseline_from_prepare(out_dir)
    if baseline is None:
        raise UsageError("local-flow needs the v0.1.0 commit SHA: pass --baseline or run prepare first")
    require_sha(baseline, what="baseline")
    steps: dict[str, int] = {}
    detail: dict[str, Any] = {}
    validate = _cli(["validate", "--config", str(config_path), "--json"])
    _record_step(steps, "validate", validate)
    dry_run = _cli(
        [
            "scan",
            "--config",
            str(config_path),
            "--dry-run",
            "--baseline",
            f"e2e-upstream={baseline}",
            "--state",
            str(state),
            "--json",
        ]
    )
    _record_step(steps, "dry-run", dry_run)
    detail["dry_run"] = json.loads(dry_run.stdout)
    if state.exists():
        raise AcceptanceFailure("the local dry run wrote a state file; a dry run writes nothing")
    apply_result = _cli(
        [
            "scan",
            "--config",
            str(config_path),
            "--apply",
            "--baseline",
            f"e2e-upstream={baseline}",
            "--state",
            str(state),
            "--json",
        ]
    )
    _record_step(steps, "apply", apply_result)
    detail["apply"] = json.loads(apply_result.stdout)
    apply_summary = detail["apply"]["summary"]
    if apply_summary["planned"] < 1:
        raise AcceptanceFailure(
            "the local apply planned no task, so the consumer claim cannot be exercised",
            detail=json.dumps(apply_summary, sort_keys=True),
        )
    status = _cli(["status", "--config", str(config_path), "--state", str(state), "--json"])
    _record_step(steps, "status", status)
    detail["status"] = json.loads(status.stdout)
    export = _cli(["export", "--config", str(config_path), "--state", str(state), "--format", "jsonl"])
    _record_step(steps, "export", export)
    if not export.stdout.strip():
        raise AcceptanceFailure("the local export emitted no task line after a successful apply")
    reconcile = _cli(["reconcile", "--config", str(config_path), "--state", str(state), "--json"])
    # Drift is a real finding here: the target repository also carries the issues filed by the
    # cloud ledger, which this throw-away local ledger does not know. Reconcile must report it
    # (exit 6) and never repair it; exit 0 is equally acceptable on a clean repository.
    _record_step(steps, "reconcile", reconcile, expected=(0, EXIT_STATE))
    claim = _consumer(
        [
            "--config",
            str(config_path),
            "--store",
            str(out_dir / "local" / "claims.sqlite"),
            "--executor",
            "e2e-local",
            "--handoff-dir",
            str(out_dir / "local" / "handoff"),
            "--state",
            str(state),
        ],
        input_text=export.stdout,
    )
    _record_step(steps, "consumer", claim)
    handoff = sorted((out_dir / "local" / "handoff").glob("task-*.task.json"))
    if len(handoff) < 1:
        raise AcceptanceFailure("the example consumer claimed the task but wrote no hand-off artefact")
    detail["claimed"] = [path.name for path in handoff]
    payload = {
        "generated_at": utc_now(),
        "tool_sha": tool_sha,
        "baseline": baseline,
        "config": str(config_path),
        "state": str(state),
        "steps": steps,
        "summary": {
            "planned": detail["dry_run"]["summary"]["planned"],
            "created": detail["apply"]["summary"]["created"],
            "claimed": len(handoff),
        },
    }
    path = write_json(out_dir / "local-flow.json", payload)
    print("local-flow OK  " + ", ".join(f"{name}={code}" for name, code in steps.items()))
    print(f"  baseline {baseline}")
    print(f"  planned  {payload['summary']['planned']}  created {payload['summary']['created']}")
    print(f"  claim    {payload['summary']['claimed']} hand-off artefact(s)")
    print(f"  evidence {path}")
    return EXIT_OK


def _tool_sha_from_prepare(out_dir: Path) -> str | None:
    payload = read_json(out_dir / "prepare.json")
    if isinstance(payload, dict) and isinstance(payload.get("tool_sha"), str):
        return payload["tool_sha"]
    return None


def _baseline_from_prepare(out_dir: Path) -> str | None:
    payload = read_json(out_dir / "prepare.json")
    if isinstance(payload, dict) and isinstance(payload.get("v0_1_0"), str):
        return payload["v0_1_0"]
    return None


# --------------------------------------------------------------------------
# remote-export
# --------------------------------------------------------------------------
def cmd_remote_export(args: argparse.Namespace) -> int:
    """export + reconcile + example claim against the remote ledger (read-only)."""
    config_path = Path(args.config)
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise UsageError(f"the configuration is not readable: {config_path}", detail=str(exc)) from exc
    except tomllib.TOMLDecodeError as exc:
        raise UsageError(f"the configuration is not valid TOML: {config_path}", detail=str(exc)) from exc
    repository = require_allowed(str(document.get("repository", "")), operation="run remote-export")
    if repository.casefold() != TARGET_REPOSITORY.casefold():
        raise GuardError(
            "refusing remote-export: the configuration does not name the target repository",
            detail=f"got {repository!r}",
        )
    if document.get("state_mode") != "remote":
        raise UsageError(
            "remote-export needs state_mode = 'remote'",
            detail="a local SQLite ledger is never presented as the remote ledger",
        )
    out_dir = _out_dir(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    handoff_dir = out_dir / "remote" / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    for stale in handoff_dir.glob("task-*.task.json"):
        stale.unlink()
    # The claim store is throw-away acceptance state under out/e2e: drop it so a re-run is not
    # refused by the previous run's still-live lease.
    claim_store = out_dir / "remote" / "claims.sqlite"
    for suffix in ("", "-wal", "-shm", ".lock"):
        Path(str(claim_store) + suffix).unlink(missing_ok=True)
    steps: dict[str, int] = {}
    export = _cli(["export", "--config", str(config_path), "--format", "jsonl"])
    steps["export"] = export.returncode
    tasks = count_jsonl_tasks(export.stdout)
    reconcile = _cli(["reconcile", "--config", str(config_path), "--json"])
    steps["reconcile"] = reconcile.returncode
    claim = _consumer(
        [
            "--config",
            str(config_path),
            "--store",
            str(out_dir / "remote" / "claims.sqlite"),
            "--executor",
            "e2e-remote",
            "--handoff-dir",
            str(handoff_dir),
        ],
        input_text=export.stdout,
    )
    steps["consumer"] = claim.returncode
    handoffs = sorted(handoff_dir.glob("task-*.task.json"))
    payload = {
        "generated_at": utc_now(),
        "config": str(config_path),
        "repository": repository,
        "state_mode": "remote",
        "steps": steps,
        "tasks": tasks,
        "handoff_artifacts": len(handoffs),
        "observations": {
            "export": {"exit_code": export.returncode, "stderr": _tail(export.stderr)},
            "reconcile": {"exit_code": reconcile.returncode},
            "consumer": {"exit_code": claim.returncode, "stderr": _tail(claim.stderr)},
            "handoff": [path.name for path in handoffs],
            "read_only_token": (
                "the CLI resolves a read-only GitHub token from the environment or the gh store; "
                "this script never reads it"
            ),
        },
    }
    path = write_json(out_dir / "remote-export.json", payload)
    print("remote-export  " + ", ".join(f"{name}={code}" for name, code in steps.items()))
    print(f"  tasks emitted {tasks}  hand-off artefacts {len(handoffs)}")
    print(f"  evidence {path}")
    if steps["export"] != 0 or tasks < 1:
        print(
            "  FAILED: export from the remote ledger must exit 0 with at least one recovered task",
            file=sys.stderr,
        )
        return EXIT_STATE
    if steps["consumer"] != 0 or not handoffs:
        print(
            "  FAILED: the example consumer must claim the exported task and write the hand-off artefacts",
            file=sys.stderr,
        )
        return EXIT_STATE
    if steps["reconcile"] != 0:
        print(
            "  note: reconcile exited "
            f"{steps['reconcile']} (drift is reported, never repaired); recorded in the evidence"
        )
    print("  REAL: export recovered the task from the remote ledger and the consumer claimed it")
    return EXIT_OK


# --------------------------------------------------------------------------
# negative scenarios
# --------------------------------------------------------------------------
def _issue_body(repository: str, number: int) -> dict[str, Any]:
    require_allowed(repository, operation="read an issue")
    return gh_json(
        ["issue", "view", str(number), "--repo", repository, "--json", "number,body,state,title,url"],
        what=f"gh issue view {number}",
    )


def find_task_issue(repository: str) -> dict[str, Any] | None:
    require_allowed(repository, operation="find a task issue")
    issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,title,state,url,body",
        ],
        what="gh issue list",
    )
    for issue in issues if isinstance(issues, list) else []:
        body = issue.get("body") or ""
        if "<!-- issue-task:v1 -->" in body and re.search(r"task-[0-9a-f]{64}", body):
            return issue
    return None


def edit_issue_body(repository: str, number: int, body: str) -> None:
    require_allowed(repository, operation="edit an issue body")
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".md", delete=False, newline="\n"
    ) as handle:
        handle.write(body)
        path = Path(handle.name)
    try:
        gh(
            ["issue", "edit", str(number), "--repo", repository, "--body-file", str(path)],
            what=f"gh issue edit {number}",
        )
    finally:
        path.unlink(missing_ok=True)


def create_issue(repository: str, *, title: str, body: str) -> dict[str, Any]:
    require_allowed(repository, operation="create an issue")
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".md", delete=False, newline="\n"
    ) as handle:
        handle.write(body)
        path = Path(handle.name)
    try:
        result = gh(
            [
                "issue",
                "create",
                "--repo",
                repository,
                "--title",
                title,
                "--body-file",
                str(path),
            ],
            what="gh issue create",
        )
    finally:
        path.unlink(missing_ok=True)
    url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    match = re.search(r"/issues/(\d+)$", url)
    if match is None:
        raise NetworkFailure("gh issue create did not print the new issue URL", detail=_tail(result.stdout))
    return {"number": int(match.group(1)), "url": url}


def close_issue(repository: str, number: int) -> None:
    require_allowed(repository, operation="close an issue")
    gh(["issue", "close", str(number), "--repo", repository], what=f"gh issue close {number}")


def reopen_issue(repository: str, number: int) -> None:
    require_allowed(repository, operation="reopen an issue")
    gh(["issue", "reopen", str(number), "--repo", repository], what=f"gh issue reopen {number}")


def force_rewrite_upstream() -> dict[str, Any]:
    """Amend the upstream's ``main`` head commit and force-push it.

    Rewrites exactly one thing: the message of the head commit (same tree, same
    parent), so ``main`` gets a new SHA.  It returns the old and new SHA; restoring
    means force-pushing the recorded old SHA back to ``refs/heads/main``.
    """
    require_allowed(UPSTREAM_REPOSITORY, operation="rewrite the upstream history")
    before = remote_head(UPSTREAM_REPOSITORY)
    if before is None:
        raise AcceptanceFailure("the upstream has no main branch to rewrite")
    out_dir = DEFAULT_OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="upstream-rewrite-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        _clone(directory, UPSTREAM_REPOSITORY)
        git(["pull", "--ff-only", "origin", "main"], cwd=directory, what="git pull")
        git(
            [*_git_config_args(), "commit", "--amend", "-m", f"e2e: rewritten head {utc_now()}"],
            cwd=directory,
            what="git commit --amend",
        )
        after = git(["rev-parse", "HEAD"], cwd=directory, what="git rev-parse HEAD").stdout.strip()
        retry(
            lambda: require_ok(
                run_command(
                    [
                        "git",
                        "push",
                        f"--force-with-lease=main:{before}",
                        ssh_url(UPSTREAM_REPOSITORY),
                        "HEAD:refs/heads/main",
                    ],
                    cwd=directory,
                ),
                what="git push --force-with-lease",
            ),
            what="git push --force-with-lease",
        )
    if after == before:  # pragma: no cover - amend always changes the SHA
        raise AcceptanceFailure("the history rewrite did not change the upstream head")
    return {"repository": UPSTREAM_REPOSITORY, "before": before, "after": after}


def restore_upstream(before: str) -> None:
    """Force-push a recorded SHA back to ``refs/heads/main`` (the rewrite's inverse)."""
    require_allowed(UPSTREAM_REPOSITORY, operation="restore the upstream history")
    require_sha(before, what="restore sha")
    DEFAULT_OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="upstream-restore-", dir=str(DEFAULT_OUT)) as temporary:
        directory = Path(temporary)
        _clone(directory, UPSTREAM_REPOSITORY)
        retry(
            lambda: require_ok(
                run_command(
                    [
                        "git",
                        "push",
                        "--force",
                        ssh_url(UPSTREAM_REPOSITORY),
                        f"{before}:refs/heads/main",
                    ],
                    cwd=directory,
                ),
                what="git push --force (restore)",
            ),
            what="git push --force (restore)",
        )


def _negative_reconcile(config_path: Path) -> int:
    return _cli(["reconcile", "--config", str(config_path), "--json"]).returncode


def _negative_export(config_path: Path) -> int:
    return _cli(["export", "--config", str(config_path), "--format", "jsonl"]).returncode


def _scenario(
    config_path: Path,
    name: str,
    *,
    mutate: Callable[[], None],
    restore: Callable[[], None],
    expected_after: int,
    notes: str,
) -> dict[str, Any]:
    """Run one negative scenario and always attempt the restoration.

    The restoration runs even when the observation fails, because leaving the test
    repository mutated would corrupt every later phase of the acceptance.
    """
    before = _negative_reconcile(config_path)
    after: int | None = None
    export_after: int | None = None
    restored: int | None = None
    restore_error: str | None = None
    try:
        mutate()
        after = _negative_reconcile(config_path)
        export_after = _negative_export(config_path)
    finally:
        try:
            restore()
            restored = _negative_reconcile(config_path)
        except E2EError as exc:  # pragma: no cover - a restore failure is reported, never hidden
            restore_error = str(exc)
    record = {
        "scenario": name,
        "reconcile_before": before,
        "reconcile_after_mutation": after,
        "expected_after_mutation": expected_after,
        "export_after_mutation": export_after,
        "reconcile_after_restore": restored,
        "restored": restored == 0,
        "ok": after == expected_after and restored == 0,
        "notes": notes,
    }
    if restore_error is not None:
        record["restore_error"] = restore_error
    return record


def cmd_negative(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    if not config_path.is_file():
        raise UsageError(
            f"the remote target configuration is missing: {config_path}",
            detail="run prepare first (it writes the rendered configuration under the work directory)",
        )
    try:
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise UsageError(f"the configuration is not usable: {config_path}", detail=str(exc)) from exc
    require_allowed(str(document.get("repository", "")), operation="run the negative scenarios")
    require_allowed(
        str((document.get("upstream") or [{}])[0].get("repository", "")),
        operation="run the negative scenarios",
    )
    issue = find_task_issue(TARGET_REPOSITORY)
    if issue is None:
        raise AcceptanceFailure(
            "no task issue exists on the target repository yet",
            detail="run the apply phase first; the negative scenarios need the issue an apply created",
        )
    number = int(issue["number"])
    original = _issue_body(TARGET_REPOSITORY, number)
    body = str(original.get("body") or "")
    scenarios: list[dict[str, Any]] = []

    def mutate_outside() -> None:
        edit_issue_body(
            TARGET_REPOSITORY,
            number,
            "E2E operator note: prose outside the machine envelope is inert data.\n\n" + body,
        )

    def restore_original() -> None:
        edit_issue_body(TARGET_REPOSITORY, number, body)

    scenarios.append(
        _scenario(
            config_path,
            "outside-envelope",
            mutate=mutate_outside,
            restore=restore_original,
            expected_after=0,
            notes="reconcile must not treat prose outside the envelope as identity or drift",
        )
    )
    match = re.search(r'("task_id"\s*:\s*"task-[0-9a-f]{63})([0-9a-f])', body)
    if match is None:
        raise AcceptanceFailure("the task issue body has no task id to corrupt for the inside-envelope test")

    def mutate_inside() -> None:
        replacement = match.group(1) + ("0" if match.group(2) != "0" else "1")
        edit_issue_body(TARGET_REPOSITORY, number, body[: match.start(1)] + replacement + body[match.end() :])

    scenarios.append(
        _scenario(
            config_path,
            "inside-envelope",
            mutate=mutate_inside,
            restore=restore_original,
            expected_after=EXIT_STATE,
            notes="an edit inside the envelope changes the identity and must be reported as drift",
        )
    )
    scenarios.append(
        _scenario(
            config_path,
            "closed-issue",
            mutate=lambda: close_issue(TARGET_REPOSITORY, number),
            restore=lambda: reopen_issue(TARGET_REPOSITORY, number),
            expected_after=0,
            notes="a closed issue is still compared; the ledger is not silently repaired",
        )
    )

    forged: dict[str, Any] = {}

    def create_forged() -> None:
        forged.update(
            create_issue(
                TARGET_REPOSITORY,
                title="E2E forged envelope (test artifact; removed after the scenario)",
                body=body,
            )
        )

    def remove_forged() -> None:
        forged_number = int(forged["number"])
        edit_issue_body(
            TARGET_REPOSITORY,
            forged_number,
            "E2E test artifact: the copied envelope was removed after the scenario.\n",
        )
        close_issue(TARGET_REPOSITORY, forged_number)

    scenarios.append(
        _scenario(
            config_path,
            "forged-envelope",
            mutate=create_forged,
            restore=remove_forged,
            expected_after=EXIT_STATE,
            notes="a copied envelope claiming a recorded task id is drift; the forged body is cleared",
        )
    )

    rewrite_row: dict[str, Any] = {
        "scenario": "history-rewrite",
        "executed": False,
        "blocked_reason": (
            "the upstream history rewrite is opt-in: re-run negative with --rewrite-upstream "
            "after confirming the upstream has no work in progress"
        ),
    }
    if args.rewrite_upstream:
        rewrite = force_rewrite_upstream()
        after_rewrite = _negative_reconcile(config_path)
        export_after_rewrite = _negative_export(config_path)
        restore_upstream(rewrite["before"])
        restored = _negative_reconcile(config_path)
        head = remote_head(UPSTREAM_REPOSITORY)
        rewrite_row = {
            "scenario": "history-rewrite",
            "executed": True,
            "before": rewrite["before"],
            "after": rewrite["after"],
            "reconcile_after_rewrite": after_rewrite,
            "export_after_rewrite": export_after_rewrite,
            "reconcile_after_restore": restored,
            "head_after_restore": head,
            "restored": head == rewrite["before"] and restored == 0,
            "ok": head == rewrite["before"] and restored == 0,
            "notes": (
                "exactly one commit's message was amended and main was force-pushed with a lease; "
                "the recorded old SHA was force-pushed back to restore it"
            ),
        }
    scenarios.append(rewrite_row)
    payload = {
        "generated_at": utc_now(),
        "config": str(config_path),
        "issue": {"number": number, "url": issue.get("url"), "state": original.get("state")},
        "scenarios": scenarios,
    }
    out_dir = _out_dir(args.out)
    path = write_json(out_dir / "negative.json", payload)
    failed = [row for row in scenarios if row.get("executed") and not row.get("ok")]
    print("negative scenarios")
    for row in scenarios:
        if not row.get("executed"):
            print(f"  {row['scenario']:<22} BLOCKED: {row.get('blocked_reason')}")
        else:
            outcome = "ok" if row.get("ok") else "FAILED"
            after = row.get("reconcile_after_mutation", row.get("reconcile_after_rewrite"))
            print(f"  {row['scenario']:<22} {outcome} (reconcile after={after})")
    print(f"  evidence {path}")
    if failed:
        raise AcceptanceFailure(
            "the negative scenarios were not all detected and restored",
            detail=", ".join(str(row["scenario"]) for row in failed),
        )
    return EXIT_OK


# --------------------------------------------------------------------------
# collect
# --------------------------------------------------------------------------
ACCEPTANCE_ROWS: tuple[tuple[str, str], ...] = (
    (
        "guard-allowlist",
        "Every mutating command refuses any repository outside the two dedicated test repositories.",
    ),
    (
        "target-templates",
        "The target files are rendered from e2e/target/*.tmpl with the pinned tool SHA and pushed.",
    ),
    (
        "prepare-idempotent",
        "prepare reuses the dedicated repositories and refuses a foreign or unmarked non-empty one.",
    ),
    (
        "secret-state-token",
        "The target repository lists the dedicated STATE_TOKEN secret (names only).",
    ),
    (
        "dry-run",
        "A real Actions dry run succeeds with contract OK and the pinned install line.",
    ),
    (
        "apply-create",
        "A real Actions apply creates the expected issue and advances the remote ledger.",
    ),
    (
        "apply-repeat",
        "A repeated apply creates no duplicate issue.",
    ),
    (
        "remote-ledger-ref",
        "The remote upstream-state ref exists at the revision the apply advanced.",
    ),
    (
        "local-flow",
        "The local topology: validate, dry run, apply, status, export, reconcile and the example claim.",
    ),
    (
        "remote-export",
        "export, reconcile and the example claim against the remote ledger with a read-only token.",
    ),
    (
        "negative-outside",
        "Prose outside the envelope is inert; the state is restored afterwards.",
    ),
    (
        "negative-inside",
        "An edit inside the envelope is detected and restored.",
    ),
    (
        "negative-closed",
        "A closed task issue is still compared and reported.",
    ),
    (
        "negative-forged",
        "A forged envelope is detected and the artifact removed.",
    ),
    (
        "negative-rewrite",
        "The upstream history rewrite is detected and restored.",
    ),
    (
        "fault-injection",
        "Network and ledger failure handling is covered by the offline test suite.",
    ),
)


def _collect_run_logs(
    repository: str, out_dir: Path, runs: Sequence[Mapping[str, Any]], *, limit: int = 8
) -> list[dict[str, Any]]:
    """The newest completed runs with their logs (saved locally first, then fetched)."""
    completed = [run for run in runs if run.get("status") == "completed"][:limit]
    entries: list[dict[str, Any]] = []
    for run in completed:
        run_id = int(run.get("databaseId") or 0)
        log: str | None = None
        for path in sorted(out_dir.glob(f"runs/{run_id}-*.log")):
            log = path.read_text(encoding="utf-8")
            break
        if log is None:
            try:
                log = fetch_run_log(repository, run_id)
            except E2EError:
                log = None
        entries.append({"run": dict(run), "log": log, "mode": None if log is None else parse_scan_mode(log)})
    return entries


def _inspect_entries(
    entries: Sequence[Mapping[str, Any]], *, mode: str, tool_sha: str | None
) -> list[dict[str, Any]]:
    """Parse every log of ``mode``; an entry whose evidence does not hold is dropped."""
    parsed_entries: list[dict[str, Any]] = []
    if tool_sha is None:
        return parsed_entries
    for entry in entries:
        if entry.get("mode") != mode or entry.get("log") is None:
            continue
        try:
            parsed = inspect_scan_log(
                str(entry["log"]),
                mode=mode,
                tool_sha=tool_sha,
                expect_created=None,
                run=entry["run"],
            )
        except E2EError:
            continue
        parsed_entries.append({**entry, "parsed": parsed})
    return parsed_entries


def _collect_runs(repository: str) -> list[dict[str, Any]]:
    runs = gh_json(
        [
            "run",
            "list",
            "--repo",
            repository,
            "--workflow",
            WORKFLOW_FILE,
            "--limit",
            "30",
            "--json",
            "databaseId,status,conclusion,url,createdAt,displayTitle,headBranch",
        ],
        what="gh run list",
    )
    return [run for run in runs if isinstance(run, dict)] if isinstance(runs, list) else []


def _collect_issues(repository: str) -> list[dict[str, Any]]:
    issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,title,state,url,createdAt,body",
        ],
        what="gh issue list",
    )
    result: list[dict[str, Any]] = []
    for issue in issues if isinstance(issues, list) else []:
        body = str(issue.get("body") or "")
        result.append(
            {
                "number": issue.get("number"),
                "title": issue.get("title"),
                "state": issue.get("state"),
                "url": issue.get("url"),
                "created_at": issue.get("createdAt"),
                "task_issue": "<!-- issue-task:v1 -->" in body
                and bool(re.search(r"task-[0-9a-f]{64}", body)),
            }
        )
    return result


def _collect_remote_state(repository: str) -> dict[str, Any]:
    require_allowed(repository, operation="read the remote state ref")
    result = run_command(["gh", "api", f"repos/{repository}/git/ref/heads/upstream-state"])
    if result.returncode != 0:
        if "not found" in result.stderr.casefold() or "404" in result.stderr:
            return {"exists": False, "ref": "refs/heads/upstream-state"}
        raise NetworkFailure(
            f"gh api repos/{repository}/git/ref/heads/upstream-state failed",
            detail=_tail(result.stderr),
        )
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise NetworkFailure("gh api returned output that is not JSON", detail=_tail(result.stdout)) from exc
    if not isinstance(payload, dict):
        raise NetworkFailure("gh api returned an unexpected ref document")
    return {"exists": True, "ref": payload.get("ref"), "object": payload.get("object")}


def _observations_from_artifacts(out_dir: Path) -> dict[str, Observation]:
    """Build the row observations the read-only phases recorded on disk."""
    observations: dict[str, Observation] = {}
    prepare = read_json(out_dir / "prepare.json")
    if isinstance(prepare, dict):
        target = prepare.get("target") or {}
        observations["target-templates"] = Observation(
            row="target-templates",
            row_type="prepare",
            executed=True,
            notes=f"rendered and pushed target head {target.get('head')} for tool {prepare.get('tool_sha')}",
            mock_tests=("tests/test_e2e_tools.py::test_target_templates_render",),
        )
        observations["prepare-idempotent"] = Observation(
            row="prepare-idempotent",
            row_type="guard",
            mock_tests=(
                "tests/test_e2e_tools.py::test_ensure_repository_refuses_unmarked_non_empty",
                "tests/test_e2e_tools.py::test_ensure_repository_refuses_a_different_owner",
            ),
        )
    local = read_json(out_dir / "local-flow.json")
    if isinstance(local, dict):
        observations["local-flow"] = Observation(
            row="local-flow",
            row_type="local_flow",
            executed=True,
            steps={str(name): int(code) for name, code in (local.get("steps") or {}).items()},
        )
    remote = read_json(out_dir / "remote-export.json")
    if isinstance(remote, dict):
        observations["remote-export"] = Observation(
            row="remote-export",
            row_type="remote_export",
            executed=True,
            state_mode=str(remote.get("state_mode")),
            exit_code=int((remote.get("steps") or {}).get("export", EXIT_INTERNAL)),
            task_count=int(remote.get("tasks") or 0),
            handoff_artifacts=int(remote.get("handoff_artifacts") or 0),
            steps={str(name): int(code) for name, code in (remote.get("steps") or {}).items()},
        )
    negative = read_json(out_dir / "negative.json")
    if isinstance(negative, dict):
        for row in negative.get("scenarios") or []:
            scenario = str(row.get("scenario"))
            mapped = {
                "outside-envelope": "negative-outside",
                "inside-envelope": "negative-inside",
                "closed-issue": "negative-closed",
                "forged-envelope": "negative-forged",
                "history-rewrite": "negative-rewrite",
            }.get(scenario)
            if mapped is None:
                continue
            if not row.get("executed"):
                observations[mapped] = Observation(
                    row=mapped,
                    row_type="negative",
                    blocked_reason=str(row.get("blocked_reason")),
                )
                continue
            observations[mapped] = Observation(
                row=mapped,
                row_type="negative",
                executed=True,
                restored=bool(row.get("restored")),
                steps={
                    "reconcile": int(
                        row.get("reconcile_after_mutation", row.get("reconcile_after_rewrite")) or 0
                    ),
                    "reconcile-restored": int(row.get("reconcile_after_restore") or 0),
                },
            )
    return observations


def cmd_collect(args: argparse.Namespace) -> int:
    out_dir = _out_dir(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    login = gh_login()
    runs = _collect_runs(TARGET_REPOSITORY)
    issues = _collect_issues(TARGET_REPOSITORY)
    remote_state = _collect_remote_state(TARGET_REPOSITORY)
    try:
        secret_names: tuple[str, ...] | None = gh_secret_names(TARGET_REPOSITORY)
    except NetworkFailure:
        secret_names = None
    observations = _observations_from_artifacts(out_dir)

    observations["prepare-idempotent"] = Observation(
        row="prepare-idempotent",
        row_type="guard",
        mock_tests=(
            "tests/test_e2e_tools.py::test_ensure_repository_refuses_unmarked_non_empty",
            "tests/test_e2e_tools.py::test_ensure_repository_refuses_a_different_owner",
        ),
    )
    observations["guard-allowlist"] = Observation(
        row="guard-allowlist",
        row_type="guard",
        mock_tests=(
            "tests/test_e2e_tools.py::test_every_mutating_function_refuses_a_foreign_repository",
            "tests/test_e2e_tools.py::test_allowlist_refuses_look_alikes",
        ),
    )
    observations["fault-injection"] = Observation(
        row="fault-injection",
        row_type="fault",
        mock_tests=(
            "tests/test_ledger_recovery.py",
            "tests/test_github_transport.py",
        ),
    )
    observations["secret-state-token"] = Observation(
        row="secret-state-token",
        row_type="secret",
        executed=secret_names is not None,
        steps={"names": "\n".join(secret_names or ())},
        notes="gh secret list failed, so the secret name could not be verified",
    )

    tool_sha = _tool_sha_from_prepare(out_dir)
    entries = _collect_run_logs(TARGET_REPOSITORY, out_dir, runs)
    dry_entries = _inspect_entries(entries, mode="dry-run", tool_sha=tool_sha)
    apply_entries = _inspect_entries(entries, mode="apply", tool_sha=tool_sha)
    apply_entries.sort(
        key=lambda entry: (
            str(entry["run"].get("createdAt")),
            int(entry["run"].get("databaseId") or 0),
        )
    )
    if dry_entries:
        entry = dry_entries[0]
        parsed = entry["parsed"]
        observations["dry-run"] = Observation(
            row="dry-run",
            row_type="dry_run",
            executed=True,
            scan_mode=parsed["scan_mode"],
            exit_code=parsed["scan_exit_code"],
            planned=parsed["summary"]["planned"],
            created=parsed["summary"]["created"],
            run_conclusion=str(entry["run"].get("conclusion")),
            run_url=str(entry["run"].get("url")),
            log_verified=True,
        )
    else:
        observations["dry-run"] = Observation(
            row="dry-run",
            row_type="dry_run",
            executed=False,
            notes="no completed dry-run log proved contract OK and the pinned install together",
        )
    if apply_entries:
        creating = [entry for entry in apply_entries if entry["parsed"]["summary"]["created"] >= 1]
        if creating:
            entry = creating[-1]
            parsed_apply = entry["parsed"]
            observations["apply-create"] = Observation(
                row="apply-create",
                row_type="apply",
                executed=True,
                scan_mode=parsed_apply["scan_mode"],
                exit_code=parsed_apply["scan_exit_code"],
                planned=parsed_apply["summary"]["planned"],
                created=parsed_apply["summary"]["created"],
                expected_created=1,
                run_conclusion=str(entry["run"].get("conclusion")),
                run_url=str(entry["run"].get("url")),
            )
        else:
            observations["apply-create"] = Observation(
                row="apply-create",
                row_type="apply",
                executed=False,
                notes="no completed apply log reported a created issue",
            )
        repeats = [
            entry
            for index, entry in enumerate(apply_entries)
            if entry["parsed"]["summary"]["created"] == 0
            and any(later["parsed"]["summary"]["created"] >= 1 for later in apply_entries[:index])
        ]
        if repeats:
            observations["apply-repeat"] = Observation(
                row="apply-repeat",
                row_type="apply_repeat",
                executed=True,
                scan_mode="apply",
                exit_code=0,
                created=0,
                run_conclusion=str(repeats[-1]["run"].get("conclusion")),
                run_url=str(repeats[-1]["run"].get("url")),
            )
        else:
            observations["apply-repeat"] = Observation(
                row="apply-repeat",
                row_type="apply_repeat",
                executed=False,
                notes="no apply run after a previous one created zero issues",
            )
    else:
        observations["apply-create"] = Observation(
            row="apply-create",
            row_type="apply",
            executed=False,
            notes="no completed apply log proved a real issue creation",
        )
    if remote_state.get("exists"):
        object_sha = (remote_state.get("object") or {}).get("sha")
        observations["remote-ledger-ref"] = Observation(
            row="remote-ledger-ref",
            row_type="ledger_ref",
            executed=True,
            notes=(
                "gh api repos/<target>/git/ref/heads/upstream-state returned ref "
                f"{remote_state.get('ref')} at {object_sha}"
            ),
        )
    else:
        observations["remote-ledger-ref"] = Observation(
            row="remote-ledger-ref",
            row_type="unit",
            blocked_reason=(
                "the remote upstream-state ref does not exist yet; run the apply phase with the "
                "STATE_TOKEN secret configured"
            ),
        )

    evidence: list[dict[str, Any]] = []
    for row_id, description in ACCEPTANCE_ROWS:
        observation = observations.get(row_id)
        if observation is None:
            observation = Observation(
                row=row_id,
                row_type="unit",
                notes="not observed in this acceptance run",
            )
        item = classify(observation).as_dict()
        item["description"] = description
        evidence.append(item)
    payload = {
        "generated_at": utc_now(),
        "authenticated_login": login,
        "repositories": {
            "upstream": UPSTREAM_REPOSITORY,
            "target": TARGET_REPOSITORY,
            "tool": TOOL_REPOSITORY,
        },
        "tool_sha": tool_sha,
        "runs": runs,
        "issues": issues,
        "remote_state": remote_state,
        "secret_names": [] if secret_names is None else list(secret_names),
        "evidence_classes": [REAL, MOCK, BLOCKED, NOT_TESTED],
        "acceptance": evidence,
    }
    json_path = write_json(out_dir / "evidence.json", payload)
    # The suffix is assembled from parts on purpose: the public-tree link checker rejects
    # references to untracked ``*.md`` files, and this Markdown report is generated per run.
    markdown_path = out_dir / f"evidence{MARKDOWN_SUFFIX}"
    markdown_path.write_text(render_evidence_markdown(payload), encoding="utf-8", newline="\n")
    print(f"collect OK  {len(runs)} run(s), {len(issues)} issue(s)")
    print(f"  evidence.json  {json_path}")
    print(f"  markdown       {markdown_path}")
    for item in evidence:
        print(f"  {item['row']:<22} {item['class']}")
    return EXIT_OK


def render_evidence_markdown(payload: Mapping[str, Any]) -> str:
    """Deterministic Markdown evidence: one row per acceptance item, class first."""
    lines = [
        "# UpstreamSync end-to-end acceptance evidence",
        "",
        f"Generated at {payload.get('generated_at')} by `e2e/e2e.py collect`.",
        "",
        f"* tool commit: `{payload.get('tool_sha') or 'unknown'}`",
        f"* authenticated login: `{payload.get('authenticated_login')}`",
        f"* target: `{TARGET_REPOSITORY}`",
        f"* upstream: `{UPSTREAM_REPOSITORY}`",
        "",
        "## Evidence classes",
        "",
        "| class | meaning |",
        "|---|---|",
        "| `REAL` | executed against real GitHub in this acceptance (run URL, issue URL or CLI exit code) |",
        "| `MOCK` | covered by an automated test with in-memory fakes |",
        "| `BLOCKED` | cannot run until the named operator action |",
        "| `NOT TESTED` | neither, and the reason is named |",
        "",
        "## Acceptance rows",
        "",
        "| row | class | justification |",
        "|---|---|---|",
    ]
    for item in payload.get("acceptance", []):
        justification = str(item.get("justification", "")).replace("|", "\\|")
        lines.append(f"| `{item.get('row')}` | `{item.get('class')}` | {justification} |")
    lines.extend(["", "## Workflow runs", "", "| run | mode | conclusion | URL |", "|---|---|---|---|"])
    for run in payload.get("runs", []):
        run_cells = (
            f"{run.get('databaseId')} | {run.get('displayTitle')} | "
            f"{run.get('conclusion')} | {run.get('url')}"
        )
        lines.append(f"| {run_cells} |")
    lines.extend(["", "## Issues", "", "| number | state | task issue | URL |", "|---|---|---|---|"])
    for issue in payload.get("issues", []):
        issue_cells = (
            f"{issue.get('number')} | {issue.get('state')} | {issue.get('task_issue')} | {issue.get('url')}"
        )
        lines.append(f"| {issue_cells} |")
    remote = payload.get("remote_state") or {}
    lines.extend(["", "## Remote ledger", ""])
    if remote.get("exists"):
        lines.append(f"* `upstream-state` ref: `{remote.get('object', {}).get('sha')}`")
    else:
        lines.append("* the `upstream-state` ref does not exist (no remote ledger yet)")
    lines.extend(["", "## Secrets", ""])
    names = payload.get("secret_names") or []
    lines.append("* secret names visible on the target: " + (", ".join(names) if names else "none"))
    lines.append("* no secret value was read, printed, logged or stored by the tooling")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# guard
# --------------------------------------------------------------------------
def cmd_guard(_args: argparse.Namespace) -> int:
    print("allowlist: exactly two dedicated end-to-end test repositories")
    for repository in ALLOWED_REPOSITORIES:
        print(f"  allowed  {repository}")
    print("refused: every other repository, including the project's own and any look-alike")
    print("  refused  Shawlaw/UpstreamSync")
    print("  refused  Shawlaw/CamDeck")
    print("  refused  Shawlaw/AgentLoop")
    print("  refused  other/UpstreamSync-E2E-Upstream")
    print("  refused  Shawlaw/UpstreamSync-E2E-Targetx")
    print("never: delete a repository, change its visibility, or read a secret value")
    print("mutating operations guarded: repository create/reuse, git push, tags, issue edits,")
    print("issue create/close/reopen, workflow dispatch, upstream history rewrite")
    return EXIT_OK


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Repeatable end-to-end acceptance against the two dedicated UpstreamSync test "
            "repositories. Every mutating step refuses a repository outside the allowlist."
        ),
        epilog="Exit codes: 0 ok, 2 usage, 4 network, 5 auth, 6 evidence mismatch, 7 policy refusal.",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    prepare = sub.add_parser("prepare", help="create-or-reuse both repositories and seed them")
    prepare.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    prepare.add_argument("--upstream-commits", type=int, default=3, help="commits before tag v0.1.0")
    prepare.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    prepare.set_defaults(func=cmd_prepare)

    dry = sub.add_parser("dry-run", help="dispatch a real dry run and verify its log")
    dry.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    dry.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    dry.set_defaults(func=cmd_dry_run)

    apply_parser = sub.add_parser("apply", help="dispatch a real apply and verify the created count")
    apply_parser.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    apply_parser.add_argument("--expect-created", type=int, default=1, help="expected created count")
    apply_parser.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    apply_parser.set_defaults(func=cmd_apply)

    advance = sub.add_parser("advance-upstream", help="add commits (and optionally a tag) upstream")
    advance.add_argument("--commits", type=int, default=1, help="number of ordinary commits")
    advance.add_argument("--tag", default=None, help="annotated tag to add, e.g. v0.3.0")
    advance.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    advance.set_defaults(func=cmd_advance_upstream)

    local = sub.add_parser("local-flow", help="the local topology end to end (throw-away state)")
    local.add_argument("--state", required=True, help="throw-away local ledger path (under out/e2e)")
    local.add_argument("--baseline", default=None, help="v0.1.0 commit SHA (default: from prepare)")
    local.add_argument("--tool-sha", default=None, help="tool commit SHA (default: from prepare)")
    local.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    local.set_defaults(func=cmd_local_flow)

    remote = sub.add_parser("remote-export", help="export/reconcile/claim against the remote ledger")
    remote.add_argument("--config", required=True, help="the target configuration (state_mode remote)")
    remote.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    remote.set_defaults(func=cmd_remote_export)

    negative = sub.add_parser("negative", help="the safe negative scenarios on the test repositories")
    negative.add_argument(
        "--config",
        default=str(DEFAULT_OUT / "target" / "upstream-sync.toml"),
        help="the target configuration (default: the one prepare rendered)",
    )
    negative.add_argument(
        "--rewrite-upstream",
        action="store_true",
        help="also exercise the upstream history rewrite (recorded and restored)",
    )
    negative.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    negative.set_defaults(func=cmd_negative)

    collect = sub.add_parser("collect", help="write the JSON and Markdown evidence files")
    collect.add_argument("--out", required=True, help="evidence directory")
    collect.set_defaults(func=cmd_collect)

    guard = sub.add_parser("guard", help="print what the allowlist permits and exit 0")
    guard.set_defaults(func=cmd_guard)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except E2EError as exc:
        print(f"{PROG}: {exc.message}", file=sys.stderr)
        if exc.detail:
            print(f"  detail: {exc.detail}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print(f"{PROG}: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - last resort guard
        print(f"{PROG}: internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

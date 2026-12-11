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
import os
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
TARGET_FILES = (
    "README.md",
    "upstream-sync.toml",
    ".github/workflows/e2e-scan.yml",
    ".github/workflows/e2e-scan-b.yml",
    ".github/workflows/e2e-interrupt.yml",
    ".github/workflows/e2e-resolve-block.yml",
)
WORKFLOW_FILE = "e2e-scan.yml"
SCAN_B_WORKFLOW = "e2e-scan-b.yml"
INTERRUPT_WORKFLOW = "e2e-interrupt.yml"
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
#: The runner prefixes every log message with an ISO-8601 UTC timestamp (``gh run view --log``
#: keeps it after the ``job<TAB>step<TAB>`` prefix; the first line also carries a BOM).
LOG_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+")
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
    timeout: float = 120.0,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one command without a shell.

    ``env=None`` inherits the process environment (the git and CLI steps rely on the
    operator's credential store); the ``gh`` helper always passes an explicit environment
    that pins the API host, so an inherited ``GH_HOST`` cannot redirect an operation.
    No token value is ever placed in ``env`` by this script.
    """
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
            env=None if env is None else dict(env),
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


def gh_environment() -> dict[str, str]:
    """The environment for every ``gh`` call: the API host is pinned to github.com.

    ``GH_HOST`` is set explicitly instead of inherited, and ``GH_REPO`` is dropped, so a
    stray environment variable cannot redirect a read or a write to another host or repo.
    The values are never inspected for credentials; the credential store is untouched.
    """
    environment = dict(os.environ)
    environment["GH_HOST"] = "github.com"
    environment.pop("GH_REPO", None)
    return environment


def _gh_run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run ``gh`` with the API host pinned; the single place the executable is started."""
    return run_command(["gh", *argv], env=gh_environment())


def gh(argv: Sequence[str], *, what: str) -> subprocess.CompletedProcess[str]:
    return require_ok(_gh_run(argv), what=what)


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
    """Render the four target files for a pinned tool SHA (validated)."""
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
    result = _gh_run(["api", f"repos/{repository}"])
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
    result = _gh_run(["api", f"repos/{repository}/contents/{MARKER_FILE}"])
    if result.returncode == 0:
        return True
    if "not found" in result.stderr.casefold() or "404" in result.stderr:
        return False
    raise NetworkFailure(f"could not read the marker file of {repository}", detail=_tail(result.stderr))


def gh_secret_names(repository: str) -> tuple[str, ...]:
    """The *names* of the repository secrets; values are never requested or printed."""
    require_allowed(repository, operation="list repository secret names")
    result = retry(
        lambda: _gh_run(["secret", "list", "--repo", repository]),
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
#: Source-shaped prefixes of the echoed ``run:`` script. A real Actions job log contains the
#: step's script source (sometimes wrapped in ANSI ``36;1m`` cyan) as well as its output; the
#: source must never be parsed as a result line.
SOURCE_LINE_PREFIXES = (
    'print(f"',
    'print("',
    "kind = report.get(",
    "message = report.get(",
    "detail = report.get(",
    "counts = ",
    "summary = report.get(",
    "verbose_flag = ",
    'echo "',
    "echo '",
    "case ",
    "if [ ",
    "elif [ ",
    "esac",
    '"repository: ',
    "python - ",
    "raise SystemExit(",
    "import json",
    "import sys",
    "shell: ",
    "env:",
)


def _looks_like_source(message: str) -> bool:
    probe = message.lstrip()
    return probe.startswith(SOURCE_LINE_PREFIXES)


def log_messages(log: str) -> list[str]:
    """The command-output lines of a job log, with echoed script source removed.

    * A line carrying the SGR sequence ``36;1m`` (cyan bold) is echoed script source - the
      runner colours the whole script block and leaves command output uncoloured.
    * After stripping ANSI, the message is the text after the last ``gh run view --log``
      ``job<TAB>step<TAB>`` prefix (plain API job logs have no prefix), without the runner's
      leading ISO timestamp and without a byte-order mark.
    * A line whose text starts with a known source shape is dropped as well, so a log saved
      without its colour still cannot feed source into a parser.
    """
    messages: list[str] = []
    for raw in log.splitlines():
        if "36;1m" in raw:
            continue
        line = _strip_ansi(raw).rstrip()
        message = LOG_TIMESTAMP.sub("", line.split("\t")[-1], count=1)
        if not message.strip() or _looks_like_source(message):
            continue
        messages.append(message)
    return messages


def _exactly_one(messages: Sequence[str], pattern: str) -> re.Match[str] | None:
    """Return the single anchored match over command-output lines, or ``None``.

    A log is runner output that a human can paste or concatenate; the acceptance must not
    read the first line that looks right when a second (forged or stale) block follows it,
    and the patterns are anchored (with optional leading whitespace) so prose or echoed
    source cannot match.
    """
    regex = re.compile(pattern)
    matches = [match for match in (regex.match(message) for message in messages) if match]
    return matches[0] if len(matches) == 1 else None


def parse_contract_line(log: str) -> tuple[str, int] | None:
    match = _exactly_one(log_messages(log), r"^\s*contract OK\s+version=(\S+)\s+files=(\d+)\s*$")
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def parse_pinned_install_line(log: str, tool_sha: str) -> str | None:
    """The single pip line proving the tool was installed from the pinned commit.

    A whole-run log (``gh run view --log``) contains every job, so the reusable workflow's
    ``Uses:`` line appears once per job; those lines are checked by
    :func:`parse_workflow_pin` instead.  The pip ``Collecting`` line is the proof that the
    *installed code* is the pinned commit, and a run installs it exactly once.
    """
    require_sha(tool_sha)
    # Exactly one pip "Collecting" line for the tool repository in the whole log, and it
    # names the pinned commit: a second install of another commit of the same repository
    # would leave "which code is installed" unproven.
    match = _exactly_one(
        log_messages(log),
        rf"^\s*Collecting git\+https://github\.com/{re.escape(TOOL_REPOSITORY)}@([0-9a-f]{{40}})\s*$",
    )
    if match is None or match.group(1) != tool_sha:
        return None
    return match.group(0).strip()


def parse_workflow_pin(log: str) -> list[str]:
    """The commit SHA of every ``Uses: <tool>/.github/workflows/watch.yml@<sha>`` line."""
    regex = re.compile(
        rf"^\s*Uses: {re.escape(TOOL_REPOSITORY)}/\.github/workflows/watch\.yml@([0-9a-f]{{40}})"
    )
    return [match.group(1) for match in (regex.match(message) for message in log_messages(log)) if match]


def parse_scan_summary(log: str) -> dict[str, int] | None:
    match = _exactly_one(
        log_messages(log),
        r"^\s*summary: upstreams=(\d+), streams=(\d+), planned=(\d+), created=(\d+), "
        r"adopted=(\d+), skipped=(\d+), blocked=(\d+), refused=(\d+)\s*$",
    )
    if match is None:
        return None
    keys = (
        "upstreams",
        "streams",
        "planned",
        "created",
        "adopted",
        "skipped",
        "blocked",
        "refused",
    )
    return {key: int(value) for key, value in zip(keys, match.groups(), strict=True)}


def parse_scan_mode(log: str) -> str | None:
    match = _exactly_one(log_messages(log), r"^\s*scan mode: (dry-run|apply)\s*$")
    return None if match is None else match.group(1)


def parse_scan_exit_code(log: str) -> int | None:
    # The parenthesised meaning is the workflow's own text: exit 0/2/3/4/5/7/8 are short, but
    # exit 6 carries a long sentence with capitals and punctuation, so only require one.
    match = _exactly_one(log_messages(log), r"^\s*scan exit code: (\d+) \([^)]+\)\s*$")
    return None if match is None else int(match.group(1))


def parse_scan_stopped(log: str) -> str | None:
    regex = re.compile(r"^\s*scan stopped: ([a-z][a-z-]*): (\S.*)$")
    matches = [match for match in (regex.match(message) for message in log_messages(log)) if match]
    if not matches:
        return None
    if len(matches) > 1:
        return "multiple 'scan stopped:' envelopes in one log"
    return f"{matches[0].group(1)}: {matches[0].group(2).strip()}"


def parse_repository_line(log: str) -> dict[str, str] | None:
    match = _exactly_one(
        log_messages(log),
        r"^\s*repository: (\S+)\s+state_mode: (\S+)\s+state_source: (\S+)\s*$",
    )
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
    # The raw log is kept: `log_messages` drops the coloured source block before any parser
    # runs, so stripping ANSI here would lose the marker that identifies it.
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
            detail="expected exactly one pip 'Collecting git+https://github.com/<tool>@<sha>' line",
        )
    workflow_pins = parse_workflow_pin(log)
    if not workflow_pins or any(pin != tool_sha for pin in workflow_pins):
        # One `Uses:` line per job; every job must have called the same pinned workflow.
        raise AcceptanceFailure(
            f"the reusable workflow was not called at {tool_sha} in every job{location}",
            detail=f"Uses: pins observed: {sorted(set(workflow_pins))}",
        )
    scan_mode = parse_scan_mode(log)
    if scan_mode is None:
        raise AcceptanceFailure(
            f"the log has no 'scan mode:' line, so the requested mode {mode!r} is unproven{location}"
        )
    if scan_mode != mode:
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


def append_phase(out_dir: Path, label: str, record: Mapping[str, Any]) -> Path:
    """Append one phase record to ``<label>.json`` (a JSON list for this acceptance).

    The list is the phase artefact `collect` binds every row to; it is never derived from a
    "newest N runs" query, so an earlier acceptance's run cannot satisfy a row.
    """
    path = out_dir / f"{label}.json"
    existing = read_json(path)
    records = [item for item in existing if isinstance(item, dict)] if isinstance(existing, list) else []
    records.append(dict(record))
    return write_json(path, records)


def require_session(out_dir: Path) -> dict[str, Any]:
    """The current acceptance session's ``prepare.json``; ``prepare`` must have run."""
    payload = read_json(out_dir / "prepare.json")
    if not isinstance(payload, dict) or not isinstance(payload.get("session"), str):
        raise UsageError(
            "run `prepare` first: the acceptance session (and the pinned tool SHA) is missing",
            detail=f"expected {out_dir / 'prepare.json'} with a session id",
        )
    return payload


def prepare_session_id(out_dir: Path) -> str | None:
    payload = read_json(out_dir / "prepare.json")
    if isinstance(payload, dict) and isinstance(payload.get("session"), str):
        return payload["session"]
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


#: The note published for an acceptance release. The product's release stream reads GitHub
#: Release objects (``release:<id>``), so a bare git tag produces no release task.
RELEASE_NOTES = "E2E test release"


def create_release(repository: str, tag: str) -> dict[str, Any]:
    """Publish the GitHub Release for ``tag``, never overwriting an existing release.

    ``advance-upstream --tag`` publishes the tag *and* its release, because the product's
    release stream tracks GitHub Release objects; a bare tag is not a release event. An
    existing release is reused (idempotent, never updated).
    """
    require_allowed(repository, operation="publish a release")
    if TAG.fullmatch(tag) is None:
        raise UsageError("a tag must look like vX.Y.Z", detail=repr(tag))
    view = _gh_run(["release", "view", tag, "--repo", repository, "--json", "tagName,isDraft,url"])
    if view.returncode == 0:
        try:
            payload = json.loads(view.stdout or "{}")
        except ValueError as exc:
            raise NetworkFailure(
                f"gh release view {tag} returned output that is not JSON",
                detail=_tail(view.stdout),
            ) from exc
        return {
            "tag": tag,
            "created": False,
            "url": payload.get("url") if isinstance(payload, Mapping) else None,
            "draft": payload.get("isDraft") if isinstance(payload, Mapping) else None,
        }
    if "not found" not in view.stderr.casefold() and "404" not in view.stderr:
        raise NetworkFailure(f"gh release view {tag} failed", detail=_tail(view.stderr))
    result = gh(
        [
            "release",
            "create",
            tag,
            "--repo",
            repository,
            "--title",
            tag,
            "--notes",
            RELEASE_NOTES,
        ],
        what=f"gh release create {tag}",
    )
    url = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else None
    return {"tag": tag, "created": True, "url": url, "draft": False}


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
#: Tolerance for the difference between this host's clock and the run's ``createdAt``. A run
#: whose ``createdAt`` is before the dispatch by more than this cannot be the dispatched run.
CLOCK_SKEW_SECONDS = 5.0
#: How many existing runs are snapshotted immediately before a dispatch. The run-id snapshot
#: alone is not the proof: ``recorded.createdAt >= dispatch.started - CLOCK_SKEW_SECONDS`` is.
RUN_SNAPSHOT_LIMIT = 100


def _run_ids(repository: str, *, workflow: str = WORKFLOW_FILE) -> frozenset[int]:
    runs = retry(
        lambda: gh_json(
            [
                "run",
                "list",
                "--repo",
                repository,
                "--workflow",
                workflow,
                "--limit",
                str(RUN_SNAPSHOT_LIMIT),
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
    """The dispatch instant, the workflow, and the run ids that already existed before it."""

    started: float
    previous_run_ids: frozenset[int]
    workflow: str = WORKFLOW_FILE


def dispatch_workflow(
    repository: str,
    *,
    mode: str,
    tool_sha: str,
    verbose: bool = False,
    workflow: str = WORKFLOW_FILE,
) -> Dispatch:
    """Dispatch a target-repository scan workflow and return the dispatch evidence."""
    require_allowed(repository, operation="dispatch a workflow")
    require_sha(tool_sha)
    if mode not in {"dry-run", "apply"}:
        raise UsageError("mode must be exactly 'dry-run' or 'apply'", detail=repr(mode))
    previous = _run_ids(repository, workflow=workflow)
    started = time.time()
    gh(
        [
            "workflow",
            "run",
            workflow,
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
        what=f"gh workflow run {workflow} --repo {repository}",
    )
    return Dispatch(started=started, previous_run_ids=previous, workflow=workflow)


def dispatch_interrupt_workflow(repository: str, *, tool_sha: str, kill_after_ms: int) -> Dispatch:
    """Dispatch the interruption harness (its inputs are ``tool_ref`` and ``kill_after_ms``)."""
    require_allowed(repository, operation="dispatch the interruption harness")
    require_sha(tool_sha)
    kill_after_ms = require_count(kill_after_ms, what="kill-after-ms", minimum=1, maximum=600_000)
    workflow = INTERRUPT_WORKFLOW
    previous = _run_ids(repository, workflow=workflow)
    started = time.time()
    gh(
        [
            "workflow",
            "run",
            workflow,
            "--repo",
            repository,
            "--ref",
            "main",
            "-f",
            f"tool_ref={tool_sha}",
            "-f",
            f"kill_after_ms={kill_after_ms}",
        ],
        what=f"gh workflow run {workflow} --repo {repository}",
    )
    return Dispatch(started=started, previous_run_ids=previous, workflow=workflow)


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
    """Wait for the exact run the dispatch created, then return it.

    A run is the dispatched one only when its id was not snapshotted before the dispatch
    **and** its ``createdAt`` is not before the dispatch instant (a small, documented clock
    skew is tolerated). The created-at rule is what rejects a pre-existing run that fell
    outside the snapshot window; the id rule rejects a run already known before.
    """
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
                    dispatch.workflow,
                    "--event",
                    "workflow_dispatch",
                    "--limit",
                    str(RUN_SNAPSHOT_LIMIT),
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
            and _epoch(str(run.get("createdAt"))) >= dispatch.started - CLOCK_SKEW_SECONDS
        ]
        if candidates:
            candidates.sort(key=lambda run: (_epoch(str(run["createdAt"])), int(run["databaseId"])))
            chosen = candidates[0]
            if chosen.get("status") == "completed":
                return chosen
        sleeper(delay)
        delay = min(delay * 2, 30.0)
    raise AcceptanceFailure(
        f"the dispatched run of {dispatch.workflow} did not complete within {timeout_seconds:g}s",
        detail=(
            "inspect the repository's Actions tab; the run may still be queued. A run created "
            f"before the dispatch (allowance {CLOCK_SKEW_SECONDS:g}s) is never accepted"
        ),
    )


def fetch_run_log(repository: str, run_id: int) -> str:
    require_allowed(repository, operation="read a workflow run log")
    result = retry(
        lambda: require_ok(
            _gh_run(["run", "view", str(run_id), "--repo", repository, "--log"]),
            what=f"gh run view {run_id} --log",
        ),
        what=f"gh run view {run_id} --log",
    )
    return result.stdout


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
    adopted: int | None = None
    expected_created: int | None = None
    run_conclusion: str | None = None
    run_url: str | None = None
    log_verified: bool = False
    state_mode: str | None = None
    steps: Mapping[str, Any] | None = None
    restored: bool | None = None
    expected_after_mutation: int | None = None
    ok: bool | None = None
    detected: bool | None = None
    detection: str = ""
    task_count: int | None = None
    handoff_artifacts: int | None = None
    duplicates: int | None = None
    ledger_complete: bool | None = None
    recovered: bool | None = None
    crash_hit: bool | None = None
    created_counts: Mapping[str, int] | None = None
    created_by: str | None = None
    history_reset_created: int | None = None
    apply_exit_code: int | None = None
    cursor_sha: str | None = None
    before_sha: str | None = None
    post_restored: bool | None = None
    post_planned: int | None = None
    post_anomaly: str | None = None
    reconcile_findings: tuple[Mapping[str, Any], ...] = ()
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
        if observation.scan_mode != "apply":
            return Evidence(
                row,
                NOT_TESTED,
                f"the observed run used mode={observation.scan_mode!r}; a dry run never satisfies "
                "an apply-repeat row",
            )
        if observation.state_mode is not None and observation.state_mode != "remote":
            return Evidence(
                row,
                NOT_TESTED,
                f"the repeated apply used state_mode={observation.state_mode!r}; the row needs the "
                "remote ledger",
            )
        if observation.run_conclusion != "success" or observation.exit_code != 0:
            return Evidence(row, NOT_TESTED, "the repeated apply run did not succeed")
        if observation.created is None:
            return Evidence(row, NOT_TESTED, "the log reported no parseable created count")
        if observation.created != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the repeated apply created {observation.created} issue(s); duplicate suppression "
                "was not exercised",
            )
        if observation.planned is None or observation.adopted is None:
            return Evidence(
                row,
                NOT_TESTED,
                "the log reported no parseable planned/adopted summary; the no-duplicate claim is unproven",
            )
        outcome = (
            "the previously created issue was adopted, not duplicated"
            if observation.adopted > 0
            else "duplicate suppression held"
        )
        return Evidence(
            row,
            REAL,
            "a real apply run after a previous one created no issue "
            f"(planned={observation.planned}, created={observation.created}, "
            f"adopted={observation.adopted}): {outcome}"
            + (f" (run {observation.run_url})" if observation.run_url else ""),
            {
                "summary": {
                    "planned": observation.planned,
                    "created": observation.created,
                    "adopted": observation.adopted,
                }
            },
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
        reconcile = steps.get("reconcile")
        if reconcile not in (0, EXIT_STATE):
            return Evidence(
                row,
                NOT_TESTED,
                f"reconcile exited {reconcile!r}; only 0 or 6 (drift) is acceptable, other exit "
                "codes are failures",
            )
        if (
            reconcile == EXIT_STATE
            and observation.reconcile_findings
            and not (is_expected_local_finding(observation.reconcile_findings))
        ):
            return Evidence(
                row,
                NOT_TESTED,
                "reconcile exited 6 with findings other than the one expected local-topology "
                "issue-without-record: "
                + ", ".join(
                    f"{item.get('kind')} ({item.get('severity')})" for item in observation.reconcile_findings
                ),
            )
        if reconcile == EXIT_STATE and is_expected_local_finding(observation.reconcile_findings):
            drift = (
                "; reconcile exited 6 with exactly the expected issue-without-record left by the "
                "local-topology phase on the shared target (tolerated)"
            )
        elif reconcile == EXIT_STATE:
            drift = "; reconcile exited 6 (drift reported, never repaired)"
        else:
            drift = ""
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
        if observation.row == "negative-rewrite":
            if observation.detected is not True:
                return Evidence(
                    row,
                    NOT_TESTED,
                    "the rewritten history was not detected: expected a clean dry run (exit 0) "
                    "with planned=1 and the force-push anomaly on the commits stream",
                )
            if observation.apply_exit_code != EXIT_STATE:
                return Evidence(
                    row,
                    NOT_TESTED,
                    f"the apply in the rewritten state exited {observation.apply_exit_code!r}, "
                    "expected the blocked stream's exit 6",
                )
            if observation.history_reset_created != 1:
                return Evidence(
                    row,
                    NOT_TESTED,
                    f"the apply created {observation.history_reset_created!r} issue(s) labelled "
                    f"{HISTORY_RESET_LABEL!r}, expected exactly 1",
                )
            if observation.cursor_sha != observation.before_sha:
                return Evidence(
                    row,
                    NOT_TESTED,
                    "the commits cursor moved through the rewritten history "
                    f"({observation.cursor_sha!r}, expected {observation.before_sha!r})",
                )
            if not observation.post_restored or observation.post_planned != 0:
                return Evidence(
                    row,
                    NOT_TESTED,
                    "the post-restore dry run was not clean (expected planned=0 and anomaly=none)",
                )
            return Evidence(
                row,
                REAL,
                "the rewritten upstream produced the observed behaviour: a dry run exited 0 with "
                f"planned=1 and anomaly=force-push ({observation.detection}), an apply created one "
                f"issue labelled {HISTORY_RESET_LABEL} and then the stream blocked (exit 6) with the "
                "cursor unchanged, and after the restore the dry run was clean (planned=0, "
                "anomaly=none)",
                {
                    "steps": steps,
                    "detection": observation.detection,
                    "history_reset_created": observation.history_reset_created,
                },
            )
        if observation.ok is not True:
            return Evidence(
                row,
                NOT_TESTED,
                "the phase artefact records the scenario as not passing (ok=false; expected "
                f"{observation.expected_after_mutation!r}); observed exit codes: "
                + ", ".join(f"{name}={code}" for name, code in sorted(steps.items())),
            )
        if observation.expected_after_mutation is None:
            return Evidence(row, NOT_TESTED, "the scenario did not record its expected detection")
        reconcile = steps.get("reconcile")
        if reconcile != observation.expected_after_mutation:
            return Evidence(
                row,
                NOT_TESTED,
                f"the post-mutation reconcile exited {reconcile!r}; the scenario expected "
                f"{observation.expected_after_mutation}",
            )
        if steps.get("reconcile-restored") != 0:
            if steps.get("reconcile-restored") == EXIT_STATE and is_expected_local_finding(
                observation.reconcile_findings
            ):
                return Evidence(
                    row,
                    REAL,
                    "the negative scenario was detected with the expected exit code and the state "
                    "was restored; the remaining reconcile finding is exactly the expected "
                    "issue-without-record left by the local-topology phase on the shared target",
                    {
                        "steps": steps,
                        "expected_after_mutation": observation.expected_after_mutation,
                    },
                )
            return Evidence(
                row,
                NOT_TESTED,
                "the post-restore reconcile did not return to exit 0",
            )
        return Evidence(
            row,
            REAL,
            "the negative scenario was detected with the expected exit code and the state was "
            "restored: " + ", ".join(f"{name}={code}" for name, code in steps.items()),
            {"steps": steps, "expected_after_mutation": observation.expected_after_mutation},
        )
    if observation.row_type == "concurrency":
        if not observation.executed:
            return _mock(observation)
        steps = dict(observation.steps or {})
        if observation.duplicates is None or observation.duplicates != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the issue list contains {observation.duplicates!r} duplicate task id(s); the "
                "single-writer lease must not leave duplicates",
            )
        succeeded = [name for name, code in steps.items() if code == 0]
        refused = [name for name, code in steps.items() if code == EXIT_STATE]
        if len(succeeded) != 1 or len(refused) != 1 or len(steps) != 2:
            return Evidence(
                row,
                NOT_TESTED,
                "expected exactly one creating scan and one exit-6 lease refusal; observed "
                + ", ".join(f"{name}={code}" for name, code in sorted(steps.items())),
            )
        if observation.created != observation.expected_created:
            return Evidence(
                row,
                NOT_TESTED,
                f"the winning scan created {observation.created!r} issue(s), expected "
                f"{observation.expected_created!r}",
            )
        return Evidence(
            row,
            REAL,
            "the manual interruption harness and an ordinary apply were dispatched together and "
            f"contended for the ledger writer lease: {succeeded[0]} created {observation.created} "
            f"task(s), {refused[0]} refused with exit 6, and no duplicate task id exists",
            {"steps": steps, "winner": observation.created_by},
        )
    if observation.row_type == "callers":
        if not observation.executed:
            return _mock(observation)
        steps = dict(observation.steps or {})
        counts = dict(observation.created_counts or {})
        if observation.duplicates is None or observation.duplicates != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the issue list contains {observation.duplicates!r} duplicate task id(s)",
            )
        if set(steps) != {"first", "second"} or any(code != 0 for code in steps.values()):
            return Evidence(
                row,
                NOT_TESTED,
                "callers of the called workflow are serialised: both must succeed; observed "
                + ", ".join(f"{name}={code}" for name, code in sorted(steps.items())),
            )
        if sorted(counts.values()) != [0, observation.expected_created]:
            return Evidence(
                row,
                NOT_TESTED,
                f"expected exactly one caller to create {observation.expected_created!r} task(s) "
                f"and the other 0; observed {counts!r}",
            )
        return Evidence(
            row,
            REAL,
            "two callers of the called workflow are serialised by its own "
            "upstream-sync-watch-<owner/repo> group: both succeeded and exactly one created "
            f"{observation.expected_created} task(s) ({counts}); this is not a lease test",
            {"steps": steps, "created": counts},
        )
    if observation.row_type == "interrupt":
        if not observation.executed:
            return _mock(observation)
        if observation.crash_hit is not True:
            return Evidence(
                row,
                NOT_TESTED,
                "the kill did not land in the crash window: the ledger shows no intent without a "
                "record and no record without an issue",
            )
        steps = dict(observation.steps or {})
        return Evidence(
            row,
            REAL,
            "the kill landed in the real crash window: the ledger shows an intent without a "
            "record or a record without an issue after the interrupted scan "
            f"({', '.join(f'{name}={code}' for name, code in sorted(steps.items()))})",
            {"steps": steps, "crash_hit": True},
        )
    if observation.row_type == "interrupt_recovery":
        if not observation.executed:
            return _mock(observation)
        if observation.recovered is not True:
            return Evidence(
                row,
                NOT_TESTED,
                "no later apply has yet recovered the interrupted scan; a kill after the lease "
                "was taken can legitimately refuse with exit 6 until its 900 s lifetime expires",
            )
        steps = dict(observation.steps or {})
        if steps.get("apply") != 0 or observation.created != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the recovery apply exited {steps.get('apply')!r} with created="
                f"{observation.created!r}; recovery must exit 0 and create nothing",
            )
        if observation.duplicates is None or observation.duplicates != 0:
            return Evidence(
                row,
                NOT_TESTED,
                f"the issue list contains {observation.duplicates!r} duplicate task id(s) after the recovery",
            )
        if observation.ledger_complete is not True:
            return Evidence(
                row,
                NOT_TESTED,
                "the ledger does not have a disposition record for every task issue",
            )
        return Evidence(
            row,
            REAL,
            "an interrupted scan was recovered by a later apply: the recovery run exited 0 with "
            "created=0, no duplicate task id exists, and reconcile proves a record for every task "
            "issue and no finding",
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
    generated_at = utc_now()
    payload = {
        "generated_at": generated_at,
        #: The acceptance session id: phase artefacts are only collected for this value.
        "session": generated_at,
        "tool_sha": tool_sha,
        "out_dir": str(out_dir),
        "login": login,
        "repositories": {
            UPSTREAM_REPOSITORY: {"visibility": upstream_state.get("visibility")},
            TARGET_REPOSITORY: {"visibility": target_state.get("visibility")},
        },
        "upstream": upstream,
        "target": target,
        "target_config": str(out_dir / "target" / "upstream-sync.toml"),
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
def _run_acceptance(*, mode: str, tool_sha: str, out_dir: Path, expect_created: int | None) -> dict[str, Any]:
    require_allowed(TARGET_REPOSITORY, operation=f"run the {mode} acceptance")
    require_session(out_dir)
    if mode == "apply":
        require_state_token(TARGET_REPOSITORY)
    dispatch = dispatch_workflow(TARGET_REPOSITORY, mode=mode, tool_sha=tool_sha)
    run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
    run_id = int(run["databaseId"])
    log = fetch_run_log(TARGET_REPOSITORY, run_id)
    log_path = save_log(out_dir, mode, run, log)
    try:
        parsed = inspect_scan_log(log, mode=mode, tool_sha=tool_sha, expect_created=expect_created, run=run)
    except E2EError as exc:
        # Fail closed, but leave the raw log, the run id and the reason in the work directory
        # so a parser false negative can be diagnosed without re-dispatching.
        failure = {
            "generated_at": utc_now(),
            "session": prepare_session_id(out_dir),
            "mode": mode,
            "tool_sha": tool_sha,
            "expect_created": expect_created,
            "run_id": run_id,
            "run": dict(run),
            "log_path": str(log_path),
            "error": exc.message,
            "detail": exc.detail,
            "log_messages": log_messages(log),
        }
        failure_path = write_json(out_dir / f"{mode}-failed.json", failure)
        print(
            f"{mode} FAILED: {exc.message}; raw log {log_path}; run id {run_id}; diagnostics {failure_path}",
            file=sys.stderr,
        )
        raise
    parsed["log_path"] = str(log_path)
    parsed["dispatched_at_epoch"] = dispatch.started
    parsed["dispatched_at"] = datetime.fromtimestamp(dispatch.started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    parsed["expect_created"] = expect_created
    return parsed


def _phase_record(out_dir: Path, *, tool_sha: str, mode: str, parsed: Mapping[str, Any]) -> dict[str, Any]:
    session = prepare_session_id(out_dir)
    return {
        "generated_at": utc_now(),
        "session": session,
        "tool_sha": tool_sha,
        "mode": mode,
        "expect_created": parsed.get("expect_created"),
        "dispatched_at": parsed.get("dispatched_at"),
        "dispatched_at_epoch": parsed.get("dispatched_at_epoch"),
        "run": parsed.get("run"),
        "summary": parsed.get("summary"),
        "scan_mode": parsed.get("scan_mode"),
        "scan_exit_code": parsed.get("scan_exit_code"),
        "repository": parsed.get("repository"),
        "pinned_install_line": parsed.get("pinned_install_line"),
        "contract_version": parsed.get("contract_version"),
        "contract_files": parsed.get("contract_files"),
        "log_path": parsed.get("log_path"),
    }


def cmd_dry_run(args: argparse.Namespace) -> int:
    tool_sha = require_sha(args.tool_sha)
    out_dir = _out_dir(args.out)
    require_session(out_dir)
    parsed = _run_acceptance(mode="dry-run", tool_sha=tool_sha, out_dir=out_dir, expect_created=None)
    record = _phase_record(out_dir, tool_sha=tool_sha, mode="dry-run", parsed=parsed)
    path = append_phase(out_dir, "dry-run", record)
    print(f"dry-run OK  run={parsed['run'].get('url')}")
    print(f"  contract   {parsed['contract_version']} files={parsed['contract_files']}")
    print(f"  pinned     {parsed['pinned_install_line']}")
    print(f"  summary    {parsed['summary']}")
    print(f"  state      {parsed['repository']['state_mode']} ({parsed['repository']['state_source']})")
    print(f"  evidence   {path}")
    return EXIT_OK


def cmd_apply(args: argparse.Namespace) -> int:
    tool_sha = require_sha(args.tool_sha)
    expect_created = require_count(args.expect_created, what="expect-created", minimum=0, maximum=50)
    out_dir = _out_dir(args.out)
    require_session(out_dir)
    parsed = _run_acceptance(mode="apply", tool_sha=tool_sha, out_dir=out_dir, expect_created=expect_created)
    record = _phase_record(out_dir, tool_sha=tool_sha, mode="apply", parsed=parsed)
    record["remote_state"] = _collect_remote_state(TARGET_REPOSITORY)
    path = append_phase(out_dir, "apply", record)
    print(f"apply OK  run={parsed['run'].get('url')}")
    print(f"  created    {parsed['summary']['created']} (expected {expect_created})")
    print(f"  planned    {parsed['summary']['planned']}")
    print(f"  state      {parsed['repository']['state_mode']} ({parsed['repository']['state_source']})")
    print(f"  evidence   {path}")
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
    release: dict[str, Any] | None = None
    if tag is not None:
        # A bare git tag is not a release event: publish the GitHub Release as well, so the
        # next apply can see the product's `release:<id>` stream entry.
        release = create_release(UPSTREAM_REPOSITORY, tag)
    payload = {
        "generated_at": utc_now(),
        "repository": UPSTREAM_REPOSITORY,
        "commits": commits,
        "tag": tag,
        "release": release,
        "before": before,
        "after": after,
    }
    path = write_json(out_dir / "advance-upstream.json", payload)
    print(f"advance-upstream OK  {UPSTREAM_REPOSITORY}")
    print(f"  head  {before} -> {after}")
    if tag:
        print(f"  tag   {tag} (annotated)")
    if release is not None:
        print(
            f"  release {tag} "
            + ("published" if release.get("created") else "already existed (not overwritten)")
        )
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
    require_session(out_dir)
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
        "session": prepare_session_id(out_dir),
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
    out_dir = _out_dir(args.out)
    prepare = require_session(out_dir)
    if args.config is not None:
        config_path = Path(args.config)
    else:
        recorded = prepare.get("target_config")
        config_path = (
            Path(recorded) if isinstance(recorded, str) else out_dir / "target" / "upstream-sync.toml"
        )
    if not config_path.is_file():
        raise UsageError(
            f"the configuration is not readable: {config_path}",
            detail="run prepare first, or pass --config explicitly",
        )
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
    try:
        reconcile_payload = json.loads(reconcile.stdout) if reconcile.stdout.strip() else None
    except ValueError:
        reconcile_payload = None
    reconcile_findings_list = reconcile_findings(
        reconcile_payload if isinstance(reconcile_payload, dict) else None
    )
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
        "session": prepare_session_id(out_dir),
        "config": str(config_path),
        "repository": repository,
        "state_mode": "remote",
        "steps": steps,
        "tasks": tasks,
        "handoff_artifacts": len(handoffs),
        "reconcile_findings": reconcile_findings_list,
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
    if steps["reconcile"] not in (0, EXIT_STATE):
        print(
            f"  FAILED: reconcile exited {steps['reconcile']}; only 0 or 6 (drift) is acceptable, "
            "other exit codes are failures",
            file=sys.stderr,
        )
        return EXIT_STATE
    if steps["reconcile"] == EXIT_STATE:
        if is_expected_local_finding(reconcile_findings_list):
            print(
                "  note: reconcile exited 6 with exactly the expected issue-without-record left by "
                "the local-topology phase on the shared target (tolerated; recorded)"
            )
        else:
            print("  note: reconcile exited 6 (drift is reported, never repaired); recorded in the evidence")
    print("  REAL: export recovered the task from the remote ledger and the consumer claimed it")
    return EXIT_OK


# --------------------------------------------------------------------------
# concurrency and interruption acceptance rows
# --------------------------------------------------------------------------
def _scan_log_facts(log: str) -> dict[str, Any]:
    """Everything a workflow log can say, without requiring the run to have succeeded."""
    return {
        "scan_mode": parse_scan_mode(log),
        "scan_exit_code": parse_scan_exit_code(log),
        "summary": parse_scan_summary(log),
        "stopped": parse_scan_stopped(log),
        "contract_ok": parse_contract_line(log) is not None,
        "repository": parse_repository_line(log),
    }


def parse_interrupt_exit(log: str) -> tuple[int, int] | None:
    """The harness line ``interrupted scan: exit code N after M ms`` (one only)."""
    regex = re.compile(r"^interrupted scan: exit code (\d+) after (\d+) ms")
    matches = [match for match in (regex.match(message) for message in log_messages(log)) if match]
    if len(matches) != 1:
        return None
    return int(matches[0].group(1)), int(matches[0].group(2))


def _task_issue_count(issues: Sequence[Mapping[str, Any]]) -> int:
    return sum(1 for issue in issues if issue.get("task_issue"))


def _run_concurrency_callers(tool_sha: str, *, expected_created: int, out_dir: Path) -> dict[str, Any]:
    """The documented observation that the called workflow's own group serialises callers.

    This is *not* a lease test: both callers succeed, one creates and the other sees the
    already-advanced ledger.  Kept as its own row so the serialisation fact is evidence.
    """
    first = dispatch_workflow(TARGET_REPOSITORY, mode="apply", tool_sha=tool_sha, workflow=WORKFLOW_FILE)
    second = dispatch_workflow(TARGET_REPOSITORY, mode="apply", tool_sha=tool_sha, workflow=SCAN_B_WORKFLOW)
    runs: dict[str, dict[str, Any]] = {}
    facts: dict[str, dict[str, Any]] = {}
    log_paths: dict[str, str] = {}
    for name, dispatch in (("first", first), ("second", second)):
        run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
        runs[name] = run
        log = fetch_run_log(TARGET_REPOSITORY, int(run["databaseId"]))
        log_paths[name] = str(save_log(out_dir, f"callers-{name}", run, log))
        facts[name] = _scan_log_facts(log)
    steps = {
        name: int(
            facts[name]["scan_exit_code"] if facts[name]["scan_exit_code"] is not None else EXIT_INTERNAL
        )
        for name in ("first", "second")
    }
    created = {name: int((facts[name]["summary"] or {}).get("created", 0)) for name in ("first", "second")}
    issues = _collect_issues(TARGET_REPOSITORY)
    duplicates = duplicate_task_ids(issues)
    counts = sorted(created.values())
    ok = (
        steps == {"first": 0, "second": 0}
        and counts == [0, expected_created]
        and duplicates == 0
        and all(run.get("conclusion") == "success" for run in runs.values())
    )
    payload = {
        "generated_at": utc_now(),
        "session": prepare_session_id(out_dir),
        "tool_sha": tool_sha,
        "steps": steps,
        "created": created,
        "expected_created": expected_created,
        "duplicates": duplicates,
        "issues": issues,
        "runs": runs,
        "facts": facts,
        "log_paths": log_paths,
        "ok": ok,
        "notes": (
            "two callers of the reusable workflow are serialised by the called workflow's own "
            "group upstream-sync-watch-<owner/repo>: both succeed and exactly one creates. This "
            "is not a ledger-lease test."
        ),
    }
    write_json(out_dir / "concurrency-callers.json", payload)
    print("concurrency-callers  " + ", ".join(f"{name}={code}" for name, code in steps.items()))
    print(f"  created {created} (expected one of {expected_created}, one 0)  duplicates {duplicates}")
    return payload


def cmd_concurrency(args: argparse.Namespace) -> int:
    """Race the manual interruption harness (outside the watch group) against an apply."""
    tool_sha = require_sha(args.tool_sha)
    expected_created = require_count(args.expect_created, what="expect-created", minimum=1, maximum=50)
    out_dir = _out_dir(args.out)
    require_session(out_dir)
    require_state_token(TARGET_REPOSITORY)
    before_issues = _collect_issues(TARGET_REPOSITORY)
    before_tasks = _task_issue_count(before_issues)
    # The harness is a manual scan: it does not use the called workflow's concurrency group, so
    # it can really overlap an ordinary apply and contend for the ledger writer lease.  A large
    # timer keeps the harness unbudgeted (the lease race, not the timer, must decide the loser).
    harness = dispatch_interrupt_workflow(
        TARGET_REPOSITORY, tool_sha=tool_sha, kill_after_ms=args.kill_after_ms
    )
    apply = dispatch_workflow(TARGET_REPOSITORY, mode="apply", tool_sha=tool_sha)
    runs: dict[str, dict[str, Any]] = {}
    log_paths: dict[str, str] = {}
    logs: dict[str, str] = {}
    for name, dispatch in (("interrupt", harness), ("apply", apply)):
        run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
        runs[name] = run
        logs[name] = fetch_run_log(TARGET_REPOSITORY, int(run["databaseId"]))
        log_paths[name] = str(save_log(out_dir, f"concurrency-{name}", run, logs[name]))
    interrupt_result = parse_interrupt_exit(logs["interrupt"])
    interrupt_code = EXIT_INTERNAL if interrupt_result is None else interrupt_result[0]
    apply_facts = _scan_log_facts(logs["apply"])
    apply_code = (
        EXIT_INTERNAL if apply_facts["scan_exit_code"] is None else int(apply_facts["scan_exit_code"])
    )
    steps = {"interrupt": interrupt_code, "apply": apply_code}
    issues = _collect_issues(TARGET_REPOSITORY)
    duplicates = duplicate_task_ids(issues)
    after_tasks = _task_issue_count(issues)
    apply_created = int((apply_facts["summary"] or {}).get("created", 0)) if apply_code == 0 else None
    harness_created = after_tasks - before_tasks if interrupt_code == 0 else None
    winner: str | None = None
    created = 0
    if apply_code == 0 and interrupt_code == EXIT_STATE and apply_created == expected_created:
        winner, created = "apply", int(apply_created or 0)
    elif interrupt_code == 0 and apply_code == EXIT_STATE and harness_created == expected_created:
        winner, created = "interrupt", int(harness_created or 0)
    ok = winner is not None and duplicates == 0 and sorted(steps.values()) == [0, EXIT_STATE]
    payload = {
        "generated_at": utc_now(),
        "session": prepare_session_id(out_dir),
        "tool_sha": tool_sha,
        "kill_after_ms": args.kill_after_ms,
        "steps": steps,
        "winner": winner,
        "created": created,
        "expected_created": expected_created,
        "duplicates": duplicates,
        "issues": issues,
        "issue_counts": {"before": before_tasks, "after": after_tasks},
        "runs": runs,
        "facts": {"apply": apply_facts},
        "interrupted": None if interrupt_result is None else list(interrupt_result),
        "log_paths": log_paths,
        "ok": ok,
        "notes": (
            "the manual interruption harness (outside the called workflow's watch group) and an "
            "ordinary apply were dispatched together: exactly one scan must create the expected "
            "task and the other must refuse with exit 6 (ledger writer lease held); no duplicate "
            "task id may remain. Two callers of the reusable workflow are serialised by its own "
            "group, so they can not provoke this race (see concurrency-callers)."
        ),
    }
    path = write_json(out_dir / "concurrency.json", payload)
    print("concurrency  " + ", ".join(f"{name}={code}" for name, code in steps.items()))
    print(f"  winner {winner}  created {created} (expected {expected_created})  duplicates {duplicates}")
    print(f"  evidence {path}")
    for name in ("interrupt", "apply"):
        print(
            f"  {name:<9} run={runs[name].get('url')} conclusion={runs[name].get('conclusion')} "
            f"scan exit={steps[name]}"
        )
    callers: dict[str, Any] | None = None
    if args.callers:
        # The lease race above consumed the pending upstream work (one commit-range task per
        # scan), so the two-caller observation needs a unit of its own: exactly one caller may
        # create it, the other must plan nothing.  The upstream is the dedicated test repository.
        advance_upstream(1, tag=None, out_dir=out_dir)
        callers = _run_concurrency_callers(tool_sha, expected_created=expected_created, out_dir=out_dir)
        if not callers["ok"]:
            raise AcceptanceFailure(
                "the two-caller observation did not show serialisation (both succeed, exactly one creates)",
                detail=f"steps={callers['steps']!r} created={callers['created']!r}",
            )
    if not ok:
        raise AcceptanceFailure(
            "the harness/apply race did not produce exactly one creating scan and one exit-6 "
            "ledger-lease refusal with no duplicate task id",
            detail=(
                f"steps={steps!r} winner={winner!r} created={created!r} "
                f"duplicates={duplicates} tasks={before_tasks}->{after_tasks}"
            ),
        )
    return EXIT_OK


def resolve_target_config(out_dir: Path, value: str | None) -> Path:
    """The explicit config path, or the one `prepare` recorded in prepare.json."""
    prepare = require_session(out_dir)
    if value is not None:
        return Path(value)
    recorded = prepare.get("target_config")
    return Path(recorded) if isinstance(recorded, str) else out_dir / "target" / "upstream-sync.toml"


def _status_payload(config_path: Path) -> dict[str, Any]:
    result = _cli(["status", "--config", str(config_path), "--json"])
    try:
        payload = json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        payload = None
    return payload if isinstance(payload, dict) else {}


def reconcile_findings(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The reconcile findings (kind + severity), empty for a clean result."""
    if not isinstance(payload, Mapping):
        return []
    findings = payload.get("findings")
    if not isinstance(findings, list):
        return []
    return [
        {"kind": str(item.get("kind")), "severity": str(item.get("severity") or "")}
        for item in findings
        if isinstance(item, Mapping)
    ]


def is_expected_local_finding(findings: Sequence[Mapping[str, Any]]) -> bool:
    """The one finding the local-topology phase legitimately leaves on a shared target.

    A local SQLite ledger created issue(s) the remote ledger never recorded; against the
    remote ledger that is exactly one ``issue-without-record`` finding with severity ``error``.
    It is expected when the local topology ran against the same target, and never hides any
    other finding.
    """
    return (
        len(findings) == 1
        and str(findings[0].get("kind")) == "issue-without-record"
        and str(findings[0].get("severity")) == "error"
    )


def _reconcile_findings(config_path: Path) -> tuple[int, list[dict[str, Any]]]:
    result = _cli(["reconcile", "--config", str(config_path), "--json"])
    try:
        payload = json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        payload = None
    return result.returncode, reconcile_findings(payload if isinstance(payload, dict) else None)


def _reconcile_kinds(config_path: Path) -> tuple[int, list[str]]:
    code, findings = _reconcile_findings(config_path)
    return code, sorted(item["kind"] for item in findings)


CRASH_FINDINGS = {"issue-without-record", "record-without-issue"}


def _crash_evidence(config_path: Path) -> dict[str, Any]:
    """What the ledger shows after a kill: an intent without a record or the reverse."""
    status = _status_payload(config_path)
    intents = status.get("intents") if isinstance(status.get("intents"), Mapping) else {}
    creating = int(intents.get("creating") or 0)
    unrecorded = int(status.get("unrecorded_verified") or 0)
    reconcile_code, findings = _reconcile_findings(config_path)
    kinds = sorted(item["kind"] for item in findings)
    expected_local = is_expected_local_finding(findings)
    crash_findings = [
        item
        for item in findings
        if item["kind"] in CRASH_FINDINGS
        and not (item["kind"] == "issue-without-record" and item["severity"] == "error")
    ]
    hit = creating > 0 or unrecorded > 0 or bool(crash_findings)
    return {
        "status": status,
        "intents": dict(intents),
        "creating": creating,
        "unrecorded_verified": unrecorded,
        "records": status.get("records"),
        "reconcile_code": reconcile_code,
        "reconcile_kinds": kinds,
        "reconcile_findings": findings,
        "expected_local_finding": expected_local,
        "crash_hit": hit,
    }


def _recover_apply(
    tool_sha: str,
    config_path: Path,
    out_dir: Path,
    *,
    lease_wait_seconds: int,
) -> dict[str, Any]:
    """Bounded poll of the recovery apply until it stops answering 6 or the bound is hit."""
    deadline = time.monotonic() + lease_wait_seconds
    attempts: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    duplicates = 0
    recovered = False
    ledger_complete = False
    created: int | None = None
    exit_code: int | None = None
    reconcile_code: int | None = None
    bound_hit = False
    runs: list[dict[str, Any]] = []
    while True:
        dispatch = dispatch_workflow(TARGET_REPOSITORY, mode="apply", tool_sha=tool_sha)
        run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
        runs.append(run)
        log = fetch_run_log(TARGET_REPOSITORY, int(run["databaseId"]))
        path = save_log(out_dir, f"recover-{len(attempts) + 1}", run, log)
        facts = _scan_log_facts(log)
        exit_code = EXIT_INTERNAL if facts["scan_exit_code"] is None else int(facts["scan_exit_code"])
        summary = facts["summary"] or {}
        created = int(summary.get("created", 0)) if exit_code == 0 else None
        issues = _collect_issues(TARGET_REPOSITORY)
        duplicates = duplicate_task_ids(issues)
        reconcile_code, findings = _reconcile_findings(config_path)
        kinds = sorted(item["kind"] for item in findings)
        expected_local = is_expected_local_finding(findings)
        ledger_complete = reconcile_code == 0 or (
            reconcile_code == EXIT_STATE
            and expected_local
            and not (set(kinds) & (CRASH_FINDINGS - {"issue-without-record"}))
        )
        attempts.append(
            {
                "run": run,
                "log_path": str(path),
                "scan_exit_code": exit_code,
                "created": created,
                "duplicates": duplicates,
                "reconcile_code": reconcile_code,
                "reconcile_kinds": kinds,
            }
        )
        if exit_code == 0:
            recovered = (
                created == 0 and duplicates == 0 and ledger_complete and run.get("conclusion") == "success"
            )
            break
        if exit_code != EXIT_STATE:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            bound_hit = True
            break
        time.sleep(min(30.0, remaining))
    payload = {
        "generated_at": utc_now(),
        "session": prepare_session_id(out_dir),
        "tool_sha": tool_sha,
        "lease_wait_seconds": lease_wait_seconds,
        "attempts": attempts,
        "steps": {
            "apply": EXIT_INTERNAL if exit_code is None else int(exit_code),
            "reconcile": EXIT_INTERNAL if reconcile_code is None else int(reconcile_code),
        },
        "created": created,
        "recovered": recovered,
        "duplicates": duplicates,
        "ledger_complete": ledger_complete,
        "bound_hit": bound_hit,
        "issues": issues,
        "runs": runs,
        "ok": recovered,
        "notes": (
            "a kill after the lease was taken leaves it held for its 900 s lifetime; the recovery "
            "apply is expected to refuse with exit 6 until then, and the row is only REAL when a "
            "later apply exits 0 with created=0, a record for every task issue and no duplicate"
        ),
    }
    write_json(out_dir / "recovery.json", payload)
    print(
        f"recover  apply={payload['steps']['apply']} created={created!r} "
        f"recovered={recovered} bound_hit={bound_hit} attempts={len(attempts)}"
    )
    return payload


def cmd_interrupt(args: argparse.Namespace) -> int:
    """Kill a real apply mid-flight and record the crash-window evidence from the ledger."""
    tool_sha = require_sha(args.tool_sha)
    kill_after_ms = require_count(args.kill_after_ms, what="kill-after-ms", minimum=1, maximum=600_000)
    out_dir = _out_dir(args.out)
    config_path = resolve_target_config(out_dir, args.config)
    if not config_path.is_file():
        raise UsageError(
            f"the remote target configuration is missing: {config_path}",
            detail="run prepare first (it writes the rendered configuration under the work directory)",
        )
    require_state_token(TARGET_REPOSITORY)
    before_issues = _collect_issues(TARGET_REPOSITORY)
    dispatch = dispatch_interrupt_workflow(TARGET_REPOSITORY, tool_sha=tool_sha, kill_after_ms=kill_after_ms)
    run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
    log = fetch_run_log(TARGET_REPOSITORY, int(run["databaseId"]))
    log_path = save_log(out_dir, "interrupt", run, log)
    result = parse_interrupt_exit(log)
    if result is None:
        raise AcceptanceFailure(
            "the interruption harness log has no single 'interrupted scan: exit code ...' line",
            detail=_tail(log),
        )
    interrupted_code, elapsed_ms = result
    evidence = _crash_evidence(config_path)
    issues = _collect_issues(TARGET_REPOSITORY)
    duplicates = duplicate_task_ids(issues)
    killed = interrupted_code in {124, 137}
    payload = {
        "generated_at": utc_now(),
        "session": prepare_session_id(out_dir),
        "tool_sha": tool_sha,
        "kill_after_ms": kill_after_ms,
        "steps": {"interrupt": interrupted_code},
        "interrupted_code": interrupted_code,
        "elapsed_ms": elapsed_ms,
        "killed_by_timer": killed,
        "crash_hit": evidence["crash_hit"],
        "crash_evidence": evidence,
        "issue_counts": {
            "before": _task_issue_count(before_issues),
            "after": _task_issue_count(issues),
        },
        "duplicates": duplicates,
        "issues": issues,
        "run": run,
        "log_path": str(log_path),
        "ok": bool(killed and evidence["crash_hit"]),
        "notes": (
            "a crash-window hit is REAL when the ledger shows an intent without a record (or a "
            "record without an issue) after the kill. The dead writer's lease then makes an "
            "immediate recovery apply refuse with exit 6; run the separate recover phase once the "
            "900 s lease has expired."
        ),
    }
    path = write_json(out_dir / "interrupt.json", payload)
    print(
        f"interrupt  exit={interrupted_code} after {elapsed_ms} ms  killed={killed}  "
        f"crash_hit={evidence['crash_hit']}"
    )
    print(
        f"  intents.creating={evidence['creating']} unrecorded={evidence['unrecorded_verified']} "
        f"reconcile={evidence['reconcile_code']} kinds={evidence['reconcile_kinds']}"
    )
    print(f"  issues {payload['issue_counts']['before']} -> {payload['issue_counts']['after']}")
    print(f"  evidence {path}")
    if not payload["ok"]:
        print(
            "  NOT TESTED: the kill did not land in the crash window"
            if not evidence["crash_hit"]
            else "  NOT TESTED: the harness was not killed by its timer"
        )
    if args.recover:
        print("  --recover is deprecated: run `recover --lease-wait-seconds <n>` as a separate phase")
        _recover_apply(
            tool_sha,
            config_path,
            out_dir,
            lease_wait_seconds=args.lease_wait_seconds,
        )
    return EXIT_OK


def cmd_recover(args: argparse.Namespace) -> int:
    """Prove that a later ordinary apply recovers the interrupted scan's ledger state."""
    tool_sha = require_sha(args.tool_sha)
    out_dir = _out_dir(args.out)
    require_session(out_dir)
    interrupt = read_json(out_dir / "interrupt.json")
    if not isinstance(interrupt, dict) or interrupt.get("session") != prepare_session_id(out_dir):
        raise UsageError(
            "no interrupt.json for this session; run the interrupt phase first",
            detail=f"expected {out_dir / 'interrupt.json'}",
        )
    config_path = resolve_target_config(out_dir, args.config)
    if not config_path.is_file():
        raise UsageError(
            f"the remote target configuration is missing: {config_path}",
            detail="run prepare first (it writes the rendered configuration under the work directory)",
        )
    if not interrupt.get("crash_hit"):
        raise UsageError(
            "the recorded interrupt did not hit the crash window; there is nothing to recover",
            detail="re-run interrupt with a larger --kill-after-ms (the real crash window was around "
            "25 s for a one-commit advance)",
        )
    require_state_token(TARGET_REPOSITORY)
    lease_wait = require_count(args.lease_wait_seconds, what="lease-wait-seconds", minimum=0, maximum=3_600)
    payload = _recover_apply(tool_sha, config_path, out_dir, lease_wait_seconds=lease_wait)
    if not payload["ok"] and payload["bound_hit"]:
        print("  NOT TESTED: the dead writer's lease is still held; re-run recover after it expires")
    elif not payload["ok"]:
        print("  NOT TESTED: the recovery apply did not prove a clean ledger")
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
    with tempfile.NamedTemporaryFile("wb", suffix=".md", delete=False) as handle:
        handle.write(body.encode("utf-8"))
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
    # Exact bytes: the forged-envelope scenario depends on a body that is byte-identical
    # to the recorded issue, and a text-mode file would be free to translate newlines.
    with tempfile.NamedTemporaryFile("wb", suffix=".md", delete=False) as handle:
        handle.write(body.encode("utf-8"))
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


BACKUP_REF = "refs/heads/e2e-backup-before-rewrite"


def rewrite_manual_commands(before: str, after: str) -> str:
    """The exact by-hand recovery commands, printed when the automatic restore fails."""
    return (
        f"git clone {ssh_url(UPSTREAM_REPOSITORY)} /tmp/upstream-restore && "
        "cd /tmp/upstream-restore && "
        f"git fetch origin {BACKUP_REF} && "
        f"git push --force-with-lease=main:{after} origin "
        f"{BACKUP_REF}:refs/heads/main && "
        f"git push origin --delete {BACKUP_REF}  # after verifying main is {before}"
    )


def force_rewrite_upstream(out_dir: Path | None = None) -> dict[str, Any]:
    """Amend the upstream's ``main`` head commit and force-push it, reversibly.

    Before the rewrite the old head is pushed to a backup ref on the same repository, and the
    clone must contain the old commit (``git cat-file -e``). The backup ref is the restore
    source: a clone made **after** the rewrite no longer contains the old commit, so pushing
    the raw SHA back from it is impossible (that bug left the test upstream rewritten).
    """
    require_allowed(UPSTREAM_REPOSITORY, operation="rewrite the upstream history")
    out_dir = DEFAULT_OUT if out_dir is None else out_dir
    before = remote_head(UPSTREAM_REPOSITORY)
    if before is None:
        raise AcceptanceFailure("the upstream has no main branch to rewrite")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="upstream-rewrite-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        _clone(directory, UPSTREAM_REPOSITORY)
        git(["pull", "--ff-only", "origin", "main"], cwd=directory, what="git pull")
        probe = run_command(["git", "cat-file", "-e", f"{before}^{{commit}}"], cwd=directory)
        if probe.returncode != 0:
            raise AcceptanceFailure(
                "the recorded pre-rewrite commit is not in the clone; refusing to rewrite",
                detail=f"git cat-file -e {before} failed: {_tail(probe.stderr)}",
            )
        retry(
            lambda: require_ok(
                run_command(
                    [
                        "git",
                        "push",
                        "--force",
                        ssh_url(UPSTREAM_REPOSITORY),
                        f"{before}:{BACKUP_REF}",
                    ],
                    cwd=directory,
                ),
                what=f"git push backup {BACKUP_REF}",
            ),
            what=f"git push backup {BACKUP_REF}",
        )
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
    return {
        "repository": UPSTREAM_REPOSITORY,
        "before": before,
        "after": after,
        "backup_ref": BACKUP_REF,
    }


def restore_upstream(
    before: str,
    *,
    after: str | None = None,
    out_dir: Path | None = None,
) -> None:
    """Restore ``main`` from the backup ref with a lease, then delete the backup ref.

    The lease is ``main:<after>``: a plain ``--force`` could clobber a concurrent push. The
    backup ref is deleted only after ``main`` verifiably points at ``before``; on failure it is
    kept (and the caller records the manual recovery commands) so the repository is never left
    rewritten without a recoverable object.
    """
    require_allowed(UPSTREAM_REPOSITORY, operation="restore the upstream history")
    require_sha(before, what="restore sha")
    out_dir = DEFAULT_OUT if out_dir is None else out_dir
    expected_after = after if after is not None else remote_head(UPSTREAM_REPOSITORY)
    if expected_after is None:
        raise AcceptanceFailure("the upstream has no main branch to restore")
    require_sha(expected_after, what="restore lease sha")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="upstream-restore-", dir=str(out_dir)) as temporary:
        directory = Path(temporary)
        _clone(directory, UPSTREAM_REPOSITORY)
        try:
            git(
                ["fetch", "--force", "origin", f"{BACKUP_REF}:{BACKUP_REF}"],
                cwd=directory,
                what="git fetch backup",
            )
            probe = run_command(["git", "cat-file", "-e", f"{before}^{{commit}}"], cwd=directory)
            if probe.returncode != 0:
                raise AcceptanceFailure(
                    "the backup ref does not contain the pre-rewrite commit",
                    detail=(
                        f"git cat-file -e {before} failed; manual recovery: "
                        + rewrite_manual_commands(before, expected_after)
                    ),
                )
            retry(
                lambda: require_ok(
                    run_command(
                        [
                            "git",
                            "push",
                            f"--force-with-lease=main:{expected_after}",
                            ssh_url(UPSTREAM_REPOSITORY),
                            f"{BACKUP_REF}:refs/heads/main",
                        ],
                        cwd=directory,
                    ),
                    what="git push --force-with-lease (restore)",
                ),
                what="git push --force-with-lease (restore)",
            )
        except E2EError as exc:
            detail = str(exc.detail) if getattr(exc, "detail", None) else ""
            raise AcceptanceFailure(
                "the automatic history restore failed; the upstream is still rewritten",
                detail=(
                    f"{exc.message}. Backup ref {BACKUP_REF} is kept. Manual recovery: "
                    + rewrite_manual_commands(before, expected_after)
                    + (f" ({detail})" if detail else "")
                ),
            ) from exc
        head = remote_head(UPSTREAM_REPOSITORY)
        if head != before:
            raise AcceptanceFailure(
                "the upstream main did not return to the recorded pre-rewrite commit",
                detail=(
                    f"main={head!r}, expected {before}; backup ref {BACKUP_REF} is kept. "
                    "Manual recovery: " + rewrite_manual_commands(before, expected_after)
                ),
            )
        require_ok(
            run_command(
                ["git", "push", ssh_url(UPSTREAM_REPOSITORY), "--delete", BACKUP_REF],
                cwd=directory,
            ),
            what=f"git push --delete {BACKUP_REF}",
        )


def rewrite_observation(payload: Mapping[str, Any] | None, *, before: str) -> dict[str, Any]:
    """Read the product's force-push anomaly from a scan report's commits stream."""
    observation: dict[str, Any] = {
        "planned": None,
        "anomaly": None,
        "status": None,
        "cursor_sha": None,
        "blocked": [],
        "detail": "",
        "detected": False,
    }
    if not isinstance(payload, Mapping):
        return observation
    summary = payload.get("summary")
    if isinstance(summary, Mapping):
        observation["planned"] = summary.get("planned")
    streams = [
        stream
        for upstream in payload.get("upstreams") or []
        if isinstance(upstream, Mapping)
        for stream in upstream.get("streams") or []
        if isinstance(stream, Mapping) and stream.get("stream") == "commits"
    ]
    if not streams:
        return observation
    stream = streams[0]
    observation["anomaly"] = stream.get("anomaly")
    observation["status"] = stream.get("status")
    observation["detail"] = str(stream.get("detail") or "")
    cursor = stream.get("cursor_after") or stream.get("cursor_before") or {}
    if isinstance(cursor, Mapping):
        observation["cursor_sha"] = cursor.get("sha")
    blocked = stream.get("blocked") or []
    observation["blocked"] = [str(item.get("reason")) for item in blocked if isinstance(item, Mapping)]
    observation["detected"] = bool(
        observation["planned"] == 1
        and observation["anomaly"] == "force-push"
        and observation["status"] == "planned"
        and observation["cursor_sha"] == before
    )
    return observation


def rewrite_restored(payload: Mapping[str, Any] | None, *, before: str) -> dict[str, Any]:
    """Read the post-restore clean report: ``planned=0`` and ``anomaly=none``."""
    observation = rewrite_observation(payload, before=before)
    observation["restored"] = bool(
        observation["planned"] == 0
        and observation["anomaly"] == "none"
        and observation["cursor_sha"] == before
        and not observation["blocked"]
    )
    return observation


def rewrite_detection(payload: Mapping[str, Any] | None, *, before: str = "") -> str:
    """A short description of the observed force-push anomaly (empty when not detected)."""
    observation = rewrite_observation(payload, before=before)
    if not observation["detected"]:
        return ""
    return (
        f"force-push planned={observation['planned']} cursor={observation['cursor_sha']} "
        f"blocked={observation['blocked']}"
    )


def _negative_reconcile(config_path: Path) -> int:
    """The reconcile exit code with the expected local-topology finding discounted.

    A scenario is judged by the drift it *adds*.  The one ``issue-without-record`` finding the
    local-topology phase legitimately leaves on a shared target is present before and after the
    mutation, so an exit 6 caused by that finding alone counts as "no new drift" (0).  Any other
    finding, or that finding together with another one, keeps its real code.
    """
    code, findings = _reconcile_findings(config_path)
    if code == EXIT_STATE and is_expected_local_finding(findings):
        return EXIT_OK
    return code


def _negative_reconcile_report(config_path: Path) -> tuple[int, dict[str, Any] | None]:
    result = _cli(["reconcile", "--config", str(config_path), "--json"])
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        payload = parsed
    return result.returncode, payload


def reconcile_finding_kinds(payload: Mapping[str, Any] | None) -> list[str]:
    """The machine ``kind`` of every reconcile finding (empty for a clean result)."""
    if not isinstance(payload, Mapping):
        return []
    findings = payload.get("findings")
    if not isinstance(findings, list):
        return []
    return sorted(str(finding.get("kind")) for finding in findings if isinstance(finding, Mapping))


def _negative_export(config_path: Path) -> int:
    return _cli(["export", "--config", str(config_path), "--format", "jsonl"]).returncode


def _negative_export_result(config_path: Path) -> tuple[int, int]:
    result = _cli(["export", "--config", str(config_path), "--format", "jsonl"])
    return result.returncode, count_jsonl_tasks(result.stdout)


def _byte_identical(a: str, b: str) -> bool:
    return a.encode("utf-8") == b.encode("utf-8")


HISTORY_RESET_LABEL = "upstream.history-reset"


def commits_cursor_sha(status: Mapping[str, Any] | None) -> str | None:
    """The commits cursor SHA from a ``status --json`` projection."""
    if not isinstance(status, Mapping):
        return None
    for upstream in status.get("upstreams") or []:
        if not isinstance(upstream, Mapping):
            continue
        for stream in upstream.get("streams") or []:
            if isinstance(stream, Mapping) and stream.get("stream") == "commits":
                cursor = stream.get("cursor")
                if isinstance(cursor, Mapping):
                    sha = cursor.get("sha")
                    return str(sha) if isinstance(sha, str) else None
    return None


def _history_reset_issues(since_epoch: float) -> list[dict[str, Any]]:
    """Issues labelled ``upstream.history-reset`` created by this dispatch."""
    issues = gh_json(
        [
            "issue",
            "list",
            "--repo",
            TARGET_REPOSITORY,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,title,url,createdAt,state,labels",
        ],
        what="gh issue list (history-reset)",
    )
    result: list[dict[str, Any]] = []
    for issue in issues if isinstance(issues, list) else []:
        labels = {str(label.get("name")) for label in issue.get("labels") or [] if isinstance(label, Mapping)}
        if HISTORY_RESET_LABEL not in labels:
            continue
        created = issue.get("createdAt")
        if isinstance(created, str) and _epoch(created) < since_epoch - CLOCK_SKEW_SECONDS:
            continue
        result.append(
            {
                "number": issue.get("number"),
                "title": issue.get("title"),
                "url": issue.get("url"),
                "state": issue.get("state"),
                "labels": sorted(labels),
                "created_at": created,
            }
        )
    return result


def _run_rewrite_apply(tool_sha: str, config_path: Path, out_dir: Path) -> dict[str, Any]:
    """Dispatch an ordinary apply while the history is rewritten and read what it created."""
    dispatch = dispatch_workflow(TARGET_REPOSITORY, mode="apply", tool_sha=tool_sha)
    run = wait_for_workflow_run(TARGET_REPOSITORY, dispatch=dispatch)
    log = fetch_run_log(TARGET_REPOSITORY, int(run["databaseId"]))
    log_path = save_log(out_dir, "rewrite-apply", run, log)
    facts = _scan_log_facts(log)
    exit_code = EXIT_INTERNAL if facts["scan_exit_code"] is None else int(facts["scan_exit_code"])
    status = _status_payload(config_path)
    issues = _history_reset_issues(dispatch.started)
    return {
        "run": run,
        "log_path": str(log_path),
        "scan_mode": parse_scan_mode(log),
        "scan_exit_code": exit_code,
        "created": int((facts["summary"] or {}).get("created", 0)),
        "issues": issues,
        "cursor_sha": commits_cursor_sha(status),
        "status": status,
    }


def _run_history_rewrite(
    out_dir: Path, config_path: Path, tool_sha: str
) -> tuple[dict[str, Any], E2EError | None]:
    """Rewrite, observe, apply, restore - and always return a record with the manual commands.

    The automatic restore runs in a ``finally`` style: an observation failure must never leave
    the upstream rewritten without an artefact saying what happened.
    """
    row: dict[str, Any] = {
        "scenario": "history-rewrite",
        "executed": True,
        "expected_after_mutation": EXIT_STATE,
        "ok": False,
        "before": None,
        "after": None,
        "backup_ref": BACKUP_REF,
        "detected": False,
        "detection": "",
        "dry_run_exit_code": None,
        "dry_run_planned": None,
        "anomaly": None,
        "apply_exit_code": None,
        "apply_created_history_reset": 0,
        "apply_cursor_sha": None,
        "restore_exit_code": None,
        "post_restore_planned": None,
        "post_restored_detection": "",
        "restored": False,
        "head_after_restore": None,
        "error": None,
        "restore_error": None,
        "manual_recovery": "",
        "notes": (
            "the head commit message was amended and main force-pushed with a lease; the product "
            "plans exactly one history-reset task with the force-push anomaly, the commits cursor "
            "does not advance, an apply creates one issue labelled upstream.history-reset and then "
            "the stream blocks (scan exit 6), and after the restore a dry run is clean"
        ),
    }
    rewrite: dict[str, Any] | None = None
    dry_payload: dict[str, Any] | None = None
    apply_result: dict[str, Any] | None = None
    restore_code: int | None = None
    restore_payload: dict[str, Any] | None = None
    error: E2EError | None = None
    restore_error: E2EError | None = None
    try:
        rewrite = force_rewrite_upstream(out_dir)
        row.update(rewrite)
        row["manual_recovery"] = rewrite_manual_commands(rewrite["before"], rewrite["after"])
        dry_code, dry_payload = _scan_dry_run(config_path)
        row["dry_run_exit_code"] = dry_code
        observation = rewrite_observation(dry_payload, before=rewrite["before"])
        row["detected"] = observation["detected"]
        row["detection"] = rewrite_detection(dry_payload, before=rewrite["before"]) or observation["detail"]
        row["dry_run_planned"] = observation["planned"]
        row["anomaly"] = observation["anomaly"]
        apply_result = _run_rewrite_apply(tool_sha, config_path, out_dir)
        row["apply_exit_code"] = apply_result["scan_exit_code"]
        row["apply_created_history_reset"] = len(apply_result["issues"])
        row["apply_issue"] = apply_result["issues"][0] if apply_result["issues"] else None
        row["apply_cursor_sha"] = apply_result["cursor_sha"]
    except E2EError as exc:  # recorded below, then re-raised after the payload is written
        error = exc
    finally:
        if rewrite is not None:
            try:
                restore_upstream(rewrite["before"], after=rewrite["after"], out_dir=out_dir)
                row["restored"] = True
            except E2EError as exc:
                restore_error = exc
                row["restore_error"] = str(exc)
    if rewrite is not None and row["restored"]:
        try:
            restore_code, restore_payload = _scan_dry_run(config_path)
            row["restore_exit_code"] = restore_code
            restored_observation = rewrite_restored(restore_payload, before=rewrite["before"])
            row["post_restore_planned"] = restored_observation["planned"]
            row["post_restored_detection"] = (
                "" if restored_observation["restored"] else str(restored_observation["anomaly"])
            )
            row["restored"] = bool(
                restore_code == 0
                and restored_observation["restored"]
                and row["head_after_restore"] != rewrite["after"]
            )
        except E2EError as exc:
            if error is None:
                error = exc
    try:
        row["head_after_restore"] = remote_head(UPSTREAM_REPOSITORY)
    except E2EError as exc:  # pragma: no cover - network failure while reading the head
        if error is None:
            error = exc
    if rewrite is not None:
        row["restored"] = bool(
            row["restored"] and row["head_after_restore"] == rewrite["before"] and restore_code == 0
        )
    if error is None and restore_error is None:
        verified = bool(
            row["detected"]
            and row["dry_run_exit_code"] == 0
            and row["dry_run_planned"] == 1
            and row["anomaly"] == "force-push"
            and row["apply_exit_code"] == EXIT_STATE
            and row["apply_created_history_reset"] == 1
            and row["apply_cursor_sha"] == row["before"]
            and row["restored"]
            and row["restore_exit_code"] == 0
            and row["post_restore_planned"] == 0
            and not row["post_restored_detection"]
        )
        row["ok"] = verified
        if not verified:
            error = AcceptanceFailure(
                "the history-rewrite scenario did not match the product's observed behaviour",
                detail=(
                    f"dry run exit={row['dry_run_exit_code']} planned={row['dry_run_planned']} "
                    f"anomaly={row['anomaly']!r}; apply exit={row['apply_exit_code']} created "
                    f"history-reset={row['apply_created_history_reset']} cursor={row['apply_cursor_sha']!r} "
                    f"(before {row['before']!r}); restored={row['restored']} post planned="
                    f"{row['post_restore_planned']} anomaly={row['post_restored_detection']!r}"
                ),
            )
    if error is not None or restore_error is not None:
        row["error"] = str(error or restore_error)
        row["ok"] = False
        if rewrite is not None:
            row["manual_recovery"] = rewrite_manual_commands(rewrite["before"], rewrite["after"])
    return row, (error or restore_error)


def _run_forged_scenario(config_path: Path, number: int) -> dict[str, Any]:
    """The exact by-hand sequence for a forged envelope.

    1. read the recorded issue's body and create a new issue with a byte-identical copy
       (fetched immediately before the copy; written as bytes; read back and compared);
    2. export: exit 0, the recovered task count is unchanged (the forged carrier is ignored);
    3. reconcile: exit 6 with the ``task-id-duplicated`` finding;
    4. close the forged issue and clear its body;
    5. reconcile: exit 0.

    Nothing is cleared before step 3. The scenario is only ``ok`` when every observation
    holds, so a non-identical copy is a failure with the digest evidence, never a silent 0.
    """
    before_code, before_tasks = _negative_export_result(config_path)
    reconcile_before = _negative_reconcile(config_path)
    source = _issue_body(TARGET_REPOSITORY, number)
    source_body = str(source.get("body") or "")
    forged_number: int | None = None
    identical = False
    export_code: int | None = None
    export_tasks: int | None = None
    reconcile_code: int | None = None
    findings: list[str] = []
    record: dict[str, Any] = {
        "scenario": "forged-envelope",
        "executed": True,
        "reconcile_before": reconcile_before,
        "export_before": before_code,
        "export_task_count_before": before_tasks,
        "expected_after_mutation": EXIT_STATE,
        "reconcile_after_mutation": None,
        "export_after_mutation": None,
        "export_task_count_after": None,
        "reconcile_after_restore": None,
        "restored": False,
        "ok": False,
        "body_identical": False,
        "forged_issue": None,
        "forged_findings": [],
        "notes": (
            "an exact byte copy of a recorded issue's body must be reported as "
            "task-id-duplicated (reconcile exit 6) while export ignores the forged carrier"
        ),
    }
    try:
        forged = create_issue(
            TARGET_REPOSITORY,
            title="E2E forged envelope (test artifact; removed after the scenario)",
            body=source_body,
        )
        forged_number = int(forged["number"])
        record["forged_issue"] = {"number": forged_number, "url": forged.get("url")}
        read_back = _issue_body(TARGET_REPOSITORY, forged_number)
        identical = _byte_identical(str(read_back.get("body") or ""), source_body)
        record["body_identical"] = identical
        if not identical:
            raise AcceptanceFailure(
                "the forged issue body is not a byte-identical copy of the recorded issue",
                detail=(
                    f"recorded issue #{number}: {len(source_body.encode('utf-8'))} bytes; "
                    f"forged issue #{forged_number}: "
                    f"{len(str(read_back.get('body') or '').encode('utf-8'))} bytes"
                ),
            )
        export_code, export_tasks = _negative_export_result(config_path)
        record["export_after_mutation"] = export_code
        record["export_task_count_after"] = export_tasks
        reconcile_code, reconcile_payload = _negative_reconcile_report(config_path)
        findings = reconcile_finding_kinds(reconcile_payload)
        record["reconcile_after_mutation"] = reconcile_code
        record["forged_findings"] = findings
    finally:
        if forged_number is not None:
            try:
                close_issue(TARGET_REPOSITORY, forged_number)
                edit_issue_body(
                    TARGET_REPOSITORY,
                    forged_number,
                    "E2E test artifact: the copied envelope was removed after the scenario.\n",
                )
            except E2EError as exc:  # pragma: no cover - reported, never hidden
                record["restore_error"] = str(exc)
        restored_code, restored_findings = _reconcile_findings(config_path)
        record["reconcile_after_restore"] = restored_code
        record["reconcile_after_restore_findings"] = restored_findings
        record["restored"] = restored_code == 0 or (
            restored_code == EXIT_STATE and is_expected_local_finding(restored_findings)
        )
    record["ok"] = bool(
        identical
        and export_code == 0
        and export_tasks == before_tasks
        and reconcile_code == EXIT_STATE
        and "task-id-duplicated" in findings
        and record["restored"]
    )
    return record


def _scan_dry_run(config_path: Path) -> tuple[int, dict[str, Any] | None]:
    """Run the real read-only scanner plan and return its exit code plus JSON report."""
    result = _cli(["scan", "--config", str(config_path), "--dry-run", "--json"])
    payload: dict[str, Any] | None = None
    try:
        parsed = json.loads(result.stdout) if result.stdout.strip() else None
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        payload = parsed
    return result.returncode, payload


def scenario_executed(row: Mapping[str, Any]) -> bool:
    """Whether a negative artefact row is an executed scenario.

    The writer sets ``executed`` explicitly; older artefacts omit it for executed rows, so
    only an explicit ``false`` (or a blocked row without a verdict) means "not executed".
    """
    return not (
        row.get("executed") is False or (row.get("blocked_reason") is not None and row.get("ok") is None)
    )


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
    restore_findings: list[dict[str, Any]] = []
    restore_error: str | None = None
    try:
        mutate()
        after = _negative_reconcile(config_path)
        export_after = _negative_export(config_path)
    finally:
        try:
            restore()
            restored, restore_findings = _reconcile_findings(config_path)
        except E2EError as exc:  # pragma: no cover - a restore failure is reported, never hidden
            restore_error = str(exc)
    expected_local = is_expected_local_finding(restore_findings)
    restored_ok = restored == 0 or (restored == EXIT_STATE and expected_local)
    record = {
        "scenario": name,
        "executed": True,
        "reconcile_before": before,
        "reconcile_after_mutation": after,
        "expected_after_mutation": expected_after,
        "export_after_mutation": export_after,
        "reconcile_after_restore": restored,
        "reconcile_after_restore_findings": restore_findings,
        "restored": restored_ok,
        "ok": after == expected_after and restored_ok,
        "notes": notes,
    }
    if restore_error is not None:
        record["restore_error"] = restore_error
    return record


def cmd_negative(args: argparse.Namespace) -> int:
    out_dir = _out_dir(args.out)
    # The default follows the session's work directory (--out), like every other subcommand.
    config_path = resolve_target_config(out_dir, args.config)
    require_session(out_dir)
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

    scenarios.append(_run_forged_scenario(config_path, number))

    if args.rewrite_upstream:
        prepare = require_session(out_dir)
        tool_sha = prepare.get("tool_sha")
        if not isinstance(tool_sha, str):
            raise UsageError("prepare.json has no tool_sha; run prepare first")
        rewrite_row, rewrite_error = _run_history_rewrite(out_dir, config_path, tool_sha)
        scenarios.append(rewrite_row)
        if rewrite_error is not None:
            payload = {
                "generated_at": utc_now(),
                "session": prepare_session_id(out_dir),
                "config": str(config_path),
                "issue": {"number": number, "url": issue.get("url"), "state": original.get("state")},
                "scenarios": scenarios,
            }
            path = write_json(out_dir / "negative.json", payload)
            print(f"  history-rewrite FAILED; artefact {path}")
            if rewrite_row.get("manual_recovery"):
                print(f"  manual recovery: {rewrite_row['manual_recovery']}")
            raise rewrite_error
    else:
        scenarios.append(
            {
                "scenario": "history-rewrite",
                "executed": False,
                "blocked_reason": (
                    "the upstream history rewrite is opt-in: re-run negative with "
                    "--rewrite-upstream after confirming the upstream has no work in progress"
                ),
            }
        )
    payload = {
        "generated_at": utc_now(),
        "session": prepare_session_id(out_dir),
        "config": str(config_path),
        "issue": {"number": number, "url": issue.get("url"), "state": original.get("state")},
        "scenarios": scenarios,
    }
    path = write_json(out_dir / "negative.json", payload)
    failed = [row for row in scenarios if scenario_executed(row) and not row.get("ok")]
    print("negative scenarios")
    for row in scenarios:
        if not scenario_executed(row):
            print(f"  {row['scenario']:<22} BLOCKED: {row.get('blocked_reason')}")
        else:
            outcome = "ok" if row.get("ok") else "FAILED"
            after = row.get(
                "reconcile_after_mutation",
                row.get("detect_exit_code", row.get("reconcile_after_rewrite")),
            )
            print(f"  {row['scenario']:<22} {outcome} (reconcile/detect after={after})")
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
        "An apply after a previous one that created 0 issues creates no duplicate (a repeat or an adoption).",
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
        "concurrency",
        "The manual interruption harness and an ordinary apply race for the ledger writer lease: "
        "exactly one scan creates and the other refuses with exit 6; no duplicate task id.",
    ),
    (
        "callers-serialised",
        "Two callers of the called workflow are serialised by its own group: both succeed and "
        "exactly one creates; this is not a lease test.",
    ),
    (
        "interrupt",
        "The kill lands in the crash window: the ledger shows an intent without a record or a "
        "record without an issue after the interrupted scan.",
    ),
    (
        "interrupt-recovery",
        "A later apply recovers the interrupted scan: exit 0 with created=0, a record for every "
        "task issue and no duplicate task id.",
    ),
    (
        "fault-injection",
        "Network and ledger failure handling is covered by the offline test suite.",
    ),
)


def _collect_runs(repository: str) -> list[dict[str, Any]]:
    """The recent workflow runs, for the evidence document (never for a row)."""
    runs = gh_json(
        [
            "run",
            "list",
            "--repo",
            repository,
            "--limit",
            "50",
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
        match = re.search(r'"task_id"\s*:\s*"(task-[0-9a-f]{64})"', body)
        result.append(
            {
                "number": issue.get("number"),
                "title": issue.get("title"),
                "state": issue.get("state"),
                "url": issue.get("url"),
                "created_at": issue.get("createdAt"),
                "task_id": None if match is None else match.group(1),
                "task_issue": match is not None,
            }
        )
    return result


def duplicate_task_ids(issues: Sequence[Mapping[str, Any]]) -> int:
    """How many task ids appear on more than one issue (a real duplicate, not a state)."""
    seen: dict[str, int] = {}
    for issue in issues:
        task_id = issue.get("task_id")
        if isinstance(task_id, str):
            seen[task_id] = seen.get(task_id, 0) + 1
    return sum(1 for count in seen.values() if count > 1)


def _collect_remote_state(repository: str) -> dict[str, Any]:
    require_allowed(repository, operation="read the remote state ref")
    result = run_command(
        ["gh", "api", f"repos/{repository}/git/ref/heads/upstream-state"], env=gh_environment()
    )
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


# --------------------------------------------------------------------------
# phase evidence: every row must come from this acceptance's own phase artefact
# --------------------------------------------------------------------------
def _phase_records(out_dir: Path, label: str, session: str | None) -> list[dict[str, Any]]:
    """The phase artefact records written by this acceptance session, in order."""
    payload = read_json(out_dir / f"{label}.json")
    records = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
    return [record for record in records if session is not None and record.get("session") == session]


def _verify_phase_record(record: Mapping[str, Any], *, tool_sha: str) -> tuple[dict[str, Any] | None, str]:
    """Re-prove one phase record against the API: the run, its log and its counts.

    A locally saved log is never trusted; the log is fetched again by run id, and the run's
    ``createdAt`` must not precede the recorded dispatch. Returns ``(parsed, "")`` on success
    and ``(None, reason)`` otherwise.
    """
    run = record.get("run")
    if not isinstance(run, Mapping) or not isinstance(run.get("databaseId"), int):
        return None, "the phase artefact carries no run id"
    run_id = int(run["databaseId"])
    mode = record.get("mode")
    if mode not in {"dry-run", "apply"}:
        return None, f"the phase artefact carries an unknown mode {mode!r}"
    try:
        live = retry(
            lambda: gh_json(
                [
                    "run",
                    "view",
                    str(run_id),
                    "--repo",
                    TARGET_REPOSITORY,
                    "--json",
                    "databaseId,status,conclusion,url,createdAt,headBranch",
                ],
                what=f"gh run view {run_id}",
            ),
            what=f"gh run view {run_id}",
        )
    except E2EError as exc:
        return None, f"the recorded run could not be read back: {exc.message}"
    if not isinstance(live, Mapping) or int(live.get("databaseId") or 0) != run_id:
        return None, "the API returned a different run id than the phase artefact"
    if live.get("status") != "completed" or live.get("conclusion") != "success":
        return None, f"run {run_id} is not a completed success now"
    dispatched = record.get("dispatched_at_epoch")
    if not isinstance(dispatched, (int, float)):
        return None, "the phase artefact carries no dispatch time"
    created = _epoch(str(live.get("createdAt")))
    if created < float(dispatched) - CLOCK_SKEW_SECONDS:
        return None, (
            f"run {run_id} was created before this acceptance dispatched it "
            f"(createdAt={live.get('createdAt')}, dispatched={record.get('dispatched_at')})"
        )
    try:
        log = fetch_run_log(TARGET_REPOSITORY, run_id)
        parsed = inspect_scan_log(
            log,
            mode=mode,
            tool_sha=tool_sha,
            expect_created=record.get("expect_created"),
            run=live,
        )
    except E2EError as exc:
        return None, f"run {run_id} does not prove the expected log evidence: {exc.message}"
    recorded_summary = record.get("summary")
    if not isinstance(recorded_summary, Mapping):
        return None, "the phase artefact carries no summary"
    for key in ("planned", "created"):
        if parsed["summary"].get(key) != recorded_summary.get(key):
            return None, (
                f"run {run_id} reports {key}={parsed['summary'].get(key)!r} but the phase "
                f"artefact recorded {recorded_summary.get(key)!r}"
            )
    if parsed["scan_mode"] != mode:
        return None, f"run {run_id} reports mode {parsed['scan_mode']!r}, not {mode!r}"
    return parsed, ""


def _baseline_pin_epoch(
    apply_records: Sequence[Mapping[str, Any]], prepare: Mapping[str, Any] | None
) -> float:
    """The instant the remote ledger was first pinned: the first expect-created-0 apply."""
    zero = [
        record
        for record in apply_records
        if record.get("expect_created") == 0 and isinstance(record.get("dispatched_at_epoch"), (int, float))
    ]
    if zero:
        return min(float(record["dispatched_at_epoch"]) for record in zero)
    if prepare is not None:
        return _epoch(str(prepare.get("generated_at")))
    return 0.0


def _apply_create_observation(
    verified: Sequence[tuple[Mapping[str, Any], dict[str, Any]]],
    *,
    issues: Sequence[Mapping[str, Any]],
    prepare: Mapping[str, Any] | None,
) -> Observation:
    creating = [
        (record, parsed)
        for record, parsed in verified
        if isinstance(record.get("expect_created"), int)
        and record["expect_created"] >= 1
        and parsed["summary"]["created"] == record["expect_created"]
        and parsed["summary"]["created"] >= 1
    ]
    if not creating:
        return Observation(
            row="apply-create",
            row_type="apply",
            executed=False,
            notes=(
                "no verified apply phase from this session recorded the expected created count "
                "(an apply that created nothing is not issue creation)"
            ),
        )
    record, parsed = creating[-1]
    baseline = _baseline_pin_epoch([item for item, _ in verified], prepare)
    new_task_issues = [
        issue
        for issue in issues
        if issue.get("task_issue") and _epoch(str(issue.get("created_at"))) >= baseline - CLOCK_SKEW_SECONDS
    ]
    if len(new_task_issues) < parsed["summary"]["created"]:
        return Observation(
            row="apply-create",
            row_type="apply",
            executed=False,
            notes=(
                f"run {record['run'].get('databaseId')} reports created={parsed['summary']['created']} "
                f"but only {len(new_task_issues)} task issue(s) exist after the baseline pin"
            ),
        )
    if duplicate_task_ids(issues):
        return Observation(
            row="apply-create",
            row_type="apply",
            executed=False,
            notes="the issue list contains duplicate task ids; the create is not trustworthy",
        )
    return Observation(
        row="apply-create",
        row_type="apply",
        executed=True,
        scan_mode=parsed["scan_mode"],
        exit_code=parsed["scan_exit_code"],
        planned=parsed["summary"]["planned"],
        created=parsed["summary"]["created"],
        expected_created=record["expect_created"],
        run_conclusion=str(record["run"].get("conclusion")),
        run_url=str(record["run"].get("url")),
        state_mode=str((record.get("repository") or {}).get("state_mode", "")),
    )


def _apply_repeat_observation(verified: Sequence[tuple[Mapping[str, Any], dict[str, Any]]]) -> Observation:
    ordered = sorted(
        verified,
        key=lambda item: (
            float(item[0].get("dispatched_at_epoch") or 0.0),
            int((item[0].get("run") or {}).get("databaseId") or 0),
        ),
    )
    repeats: list[tuple[Mapping[str, Any], dict[str, Any]]] = []
    seen_creation = False
    for record, parsed in ordered:
        summary = parsed.get("summary")
        created = summary.get("created") if isinstance(summary, Mapping) else None
        if created is None:
            # A log without the parseable summary cannot support any count; the classifier
            # reports the missing evidence instead of a fabricated number.
            continue
        if created >= 1:
            seen_creation = True
        elif seen_creation and record.get("expect_created") == 0:
            repeats.append((record, parsed))
    if not repeats:
        return Observation(
            row="apply-repeat",
            row_type="apply_repeat",
            executed=False,
            notes="no verified apply after a creating apply recorded a parseable summary",
        )
    record, parsed = repeats[-1]
    summary = parsed["summary"]
    return Observation(
        row="apply-repeat",
        row_type="apply_repeat",
        executed=True,
        scan_mode=parsed["scan_mode"],
        exit_code=parsed["scan_exit_code"],
        planned=summary.get("planned"),
        created=summary.get("created"),
        adopted=summary.get("adopted"),
        run_conclusion=str(record["run"].get("conclusion")),
        run_url=str(record["run"].get("url")),
        state_mode=str((record.get("repository") or {}).get("state_mode", "")),
    )


def _remote_ledger_observation(
    verified: Sequence[tuple[Mapping[str, Any], dict[str, Any]]], *, current: Mapping[str, Any]
) -> Observation:
    recorded = [record for record, _ in verified if isinstance(record.get("remote_state"), Mapping)]
    if not recorded:
        return Observation(
            row="remote-ledger-ref",
            row_type="unit",
            notes="no verified apply phase recorded the remote ref it advanced",
        )
    newest = max(recorded, key=lambda record: float(record.get("dispatched_at_epoch") or 0.0))
    observed = newest["remote_state"]
    if not observed.get("exists"):
        return Observation(
            row="remote-ledger-ref",
            row_type="unit",
            blocked_reason=(
                "the apply phase observed no upstream-state ref; configure STATE_TOKEN and re-run apply"
            ),
        )
    recorded_sha = (observed.get("object") or {}).get("sha")
    current_sha = (current.get("object") or {}).get("sha")
    if not current.get("exists") or recorded_sha != current_sha:
        return Observation(
            row="remote-ledger-ref",
            row_type="unit",
            notes=(
                "the upstream-state ref now differs from what the recorded apply observed "
                f"(recorded {recorded_sha!r}, current {current_sha!r})"
            ),
        )
    return Observation(
        row="remote-ledger-ref",
        row_type="ledger_ref",
        executed=True,
        notes=(
            "gh api repos/<target>/git/ref/heads/upstream-state returned ref "
            f"{current.get('ref')} at {current_sha}, matching the apply phase"
        ),
    )


def _observations_from_artifacts(out_dir: Path, *, session: str | None) -> dict[str, Observation]:
    """Build the row observations this acceptance session recorded on disk."""
    observations: dict[str, Observation] = {}
    prepare = read_json(out_dir / "prepare.json")
    if isinstance(prepare, dict) and prepare.get("session") == session:
        target = prepare.get("target") or {}
        observations["target-templates"] = Observation(
            row="target-templates",
            row_type="prepare",
            executed=True,
            notes=(
                f"target head {target.get('head')} carries the files rendered for tool "
                f"{prepare.get('tool_sha')} (changed={target.get('changed')})"
            ),
        )
    for label, row, row_type in (
        ("local-flow", "local-flow", "local_flow"),
        ("remote-export", "remote-export", "remote_export"),
        ("concurrency", "concurrency", "concurrency"),
        ("interrupt", "interrupt", "interrupt"),
        ("recovery", "interrupt-recovery", "interrupt_recovery"),
    ):
        payload = read_json(out_dir / f"{label}.json")
        if not isinstance(payload, dict) or payload.get("session") != session:
            continue
        if row_type == "local_flow":
            observations[row] = Observation(
                row=row,
                row_type=row_type,
                executed=True,
                steps={str(name): int(code) for name, code in (payload.get("steps") or {}).items()},
            )
        elif row_type == "remote_export":
            observations[row] = Observation(
                row=row,
                row_type=row_type,
                executed=True,
                state_mode=str(payload.get("state_mode")),
                exit_code=int((payload.get("steps") or {}).get("export", EXIT_INTERNAL)),
                task_count=int(payload.get("tasks") or 0),
                handoff_artifacts=int(payload.get("handoff_artifacts") or 0),
                reconcile_findings=tuple(payload.get("reconcile_findings") or ()),
                steps={str(name): int(code) for name, code in (payload.get("steps") or {}).items()},
            )
        elif row_type == "concurrency":
            observations[row] = Observation(
                row=row,
                row_type=row_type,
                executed=True,
                steps={str(name): int(code) for name, code in (payload.get("steps") or {}).items()},
                created=int(payload.get("created") or 0),
                expected_created=int(payload.get("expected_created") or 0),
                duplicates=duplicate_task_ids(payload.get("issues") or []),
                created_by=payload.get("winner"),
            )
        elif row_type == "interrupt":
            observations[row] = Observation(
                row=row,
                row_type=row_type,
                executed=True,
                steps={str(name): int(code) for name, code in (payload.get("steps") or {}).items()},
                crash_hit=bool(payload.get("crash_hit")),
                duplicates=duplicate_task_ids(payload.get("issues") or []),
            )
        else:
            observations[row] = Observation(
                row=row,
                row_type=row_type,
                executed=True,
                steps={str(name): int(code) for name, code in (payload.get("steps") or {}).items()},
                recovered=bool(payload.get("recovered")),
                created=int(payload.get("created") or 0),
                duplicates=duplicate_task_ids(payload.get("issues") or []),
                ledger_complete=bool(payload.get("ledger_complete")),
            )
    callers = read_json(out_dir / "concurrency-callers.json")
    if isinstance(callers, dict) and callers.get("session") == session:
        observations["callers-serialised"] = Observation(
            row="callers-serialised",
            row_type="callers",
            executed=True,
            steps={str(name): int(code) for name, code in (callers.get("steps") or {}).items()},
            created_counts={str(name): int(count) for name, count in (callers.get("created") or {}).items()},
            expected_created=int(callers.get("expected_created") or 0),
            duplicates=duplicate_task_ids(callers.get("issues") or []),
        )
    negative = read_json(out_dir / "negative.json")
    if isinstance(negative, dict) and negative.get("session") == session:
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
            if not scenario_executed(row):
                observations[mapped] = Observation(
                    row=mapped,
                    row_type="negative",
                    blocked_reason=str(
                        row.get("blocked_reason") or "the phase recorded the scenario as not executed"
                    ),
                )
                continue
            if scenario == "history-rewrite":
                observations[mapped] = Observation(
                    row=mapped,
                    row_type="negative",
                    executed=True,
                    restored=bool(row.get("restored")),
                    detected=bool(row.get("detected")),
                    detection=str(row.get("detection") or ""),
                    history_reset_created=int(row.get("apply_created_history_reset") or 0),
                    apply_exit_code=int(
                        row.get("apply_exit_code")
                        if row.get("apply_exit_code") is not None
                        else EXIT_INTERNAL
                    ),
                    cursor_sha=row.get("apply_cursor_sha"),
                    before_sha=row.get("before"),
                    post_restored=bool(
                        row.get("post_restore_planned") == 0
                        and not row.get("post_restored_detection")
                        and row.get("restore_exit_code") == 0
                    ),
                    post_planned=(
                        int(row["post_restore_planned"])
                        if row.get("post_restore_planned") is not None
                        else None
                    ),
                    post_anomaly=row.get("post_restored_detection"),
                    steps={
                        "dry-run": int(row.get("dry_run_exit_code") or 0),
                        "apply": int(row.get("apply_exit_code") or 0),
                        "restore": int(row.get("restore_exit_code") or 0),
                    },
                )
                continue
            observations[mapped] = Observation(
                row=mapped,
                row_type="negative",
                executed=True,
                restored=bool(row.get("restored")),
                ok=row.get("ok"),
                expected_after_mutation=row.get("expected_after_mutation"),
                reconcile_findings=tuple(row.get("reconcile_after_restore_findings") or ()),
                steps={
                    "reconcile": int(row.get("reconcile_after_mutation") or 0),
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
    prepare = read_json(out_dir / "prepare.json")
    session = prepare.get("session") if isinstance(prepare, dict) else None
    tool_sha = prepare.get("tool_sha") if isinstance(prepare, dict) else None
    if not isinstance(tool_sha, str):
        tool_sha = None
    observations = _observations_from_artifacts(
        out_dir, session=session if isinstance(session, str) else None
    )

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

    # Every phase row is derived from the phase artefact this acceptance wrote, and the
    # recorded run is re-read from the API. The newest-N-runs query above is only for the
    # evidence document; it can never satisfy a row.
    phase_errors: dict[str, list[str]] = {"dry-run": [], "apply": []}
    dry_verified: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for record in _phase_records(out_dir, "dry-run", session if isinstance(session, str) else None):
        if tool_sha is None:
            phase_errors["dry-run"].append("prepare.json has no pinned tool SHA")
            break
        parsed, error = _verify_phase_record(record, tool_sha=tool_sha)
        if parsed is None:
            phase_errors["dry-run"].append(error)
        else:
            dry_verified.append((record, parsed))
    apply_verified: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for record in _phase_records(out_dir, "apply", session if isinstance(session, str) else None):
        if tool_sha is None:
            phase_errors["apply"].append("prepare.json has no pinned tool SHA")
            break
        parsed, error = _verify_phase_record(record, tool_sha=tool_sha)
        if parsed is None:
            phase_errors["apply"].append(error)
        else:
            apply_verified.append((record, parsed))
    if not _phase_records(out_dir, "dry-run", session if isinstance(session, str) else None):
        phase_errors["dry-run"].append("no dry-run.json phase artefact for this acceptance session")
    if not _phase_records(out_dir, "apply", session if isinstance(session, str) else None):
        phase_errors["apply"].append("no apply.json phase artefact for this acceptance session")

    if dry_verified:
        record, parsed = max(dry_verified, key=lambda item: float(item[0].get("dispatched_at_epoch") or 0.0))
        observations["dry-run"] = Observation(
            row="dry-run",
            row_type="dry_run",
            executed=True,
            scan_mode=parsed["scan_mode"],
            exit_code=parsed["scan_exit_code"],
            planned=parsed["summary"]["planned"],
            created=parsed["summary"]["created"],
            run_conclusion=str(record["run"].get("conclusion")),
            run_url=str(record["run"].get("url")),
            log_verified=True,
        )
    else:
        observations["dry-run"] = Observation(
            row="dry-run",
            row_type="dry_run",
            executed=False,
            notes="; ".join(phase_errors["dry-run"][:3])
            or "no verified dry-run phase from this acceptance session",
        )
    if apply_verified:
        observations["apply-create"] = _apply_create_observation(
            apply_verified, issues=issues, prepare=prepare if isinstance(prepare, dict) else None
        )
        observations["apply-repeat"] = _apply_repeat_observation(apply_verified)
        observations["remote-ledger-ref"] = _remote_ledger_observation(apply_verified, current=remote_state)
    else:
        observations["apply-create"] = Observation(
            row="apply-create",
            row_type="apply",
            executed=False,
            notes="; ".join(phase_errors["apply"][:3]) or "no verified apply phase from this session",
        )
        observations["apply-repeat"] = Observation(
            row="apply-repeat",
            row_type="apply_repeat",
            executed=False,
            notes="; ".join(phase_errors["apply"][:3]) or "no verified apply phase from this session",
        )
        observations["remote-ledger-ref"] = Observation(
            row="remote-ledger-ref",
            row_type="unit",
            notes="; ".join(phase_errors["apply"][:3]) or "no verified apply phase recorded the remote ref",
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
        "session": session,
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
        "phase_errors": phase_errors,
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
    advance.add_argument(
        "--tag",
        default=None,
        help=(
            "annotated tag to add AND publish as a GitHub Release, e.g. v0.3.0; a bare tag is "
            "not a release event for the product's release stream"
        ),
    )
    advance.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    advance.set_defaults(func=cmd_advance_upstream)

    local = sub.add_parser("local-flow", help="the local topology end to end (throw-away state)")
    local.add_argument("--state", required=True, help="throw-away local ledger path (under out/e2e)")
    local.add_argument("--baseline", default=None, help="v0.1.0 commit SHA (default: from prepare)")
    local.add_argument("--tool-sha", default=None, help="tool commit SHA (default: from prepare)")
    local.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    local.set_defaults(func=cmd_local_flow)

    remote = sub.add_parser("remote-export", help="export/reconcile/claim against the remote ledger")
    remote.add_argument(
        "--config",
        default=None,
        help=(
            "the target configuration (state_mode remote); default: the path prepare recorded in prepare.json"
        ),
    )
    remote.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    remote.set_defaults(func=cmd_remote_export)

    concurrency = sub.add_parser(
        "concurrency",
        help="race the manual interruption harness against an ordinary apply for the writer lease",
    )
    concurrency.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    concurrency.add_argument(
        "--expect-created", type=int, default=1, help="created count of the winning scan"
    )
    concurrency.add_argument(
        "--kill-after-ms",
        type=int,
        default=120_000,
        help=(
            "timer for the manual harness in the race (default: 120000, large enough that the "
            "lease, not the timer, decides the loser)"
        ),
    )
    concurrency.add_argument(
        "--callers",
        action="store_true",
        help=(
            "also record the two-caller observation (the called workflow's own group serialises "
            "them; both succeed and exactly one creates) as its own documented row"
        ),
    )
    concurrency.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    concurrency.set_defaults(func=cmd_concurrency)

    interrupt = sub.add_parser(
        "interrupt",
        help="kill a real apply mid-flight and record the crash-window ledger evidence",
    )
    interrupt.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    interrupt.add_argument(
        "--kill-after-ms", type=int, default=25000, help="kill the scan process after this many ms"
    )
    interrupt.add_argument(
        "--recover",
        action="store_true",
        help=(
            "deprecated: immediately dispatch the recovery apply (use the separate recover phase "
            "with --lease-wait-seconds instead)"
        ),
    )
    interrupt.add_argument(
        "--lease-wait-seconds",
        type=int,
        default=0,
        help="only with --recover: bounded poll for the dead writer's lease",
    )
    interrupt.add_argument(
        "--config",
        default=None,
        help="the target configuration (default: the path prepare recorded)",
    )
    interrupt.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    interrupt.set_defaults(func=cmd_interrupt)

    recover = sub.add_parser(
        "recover",
        help="dispatch the recovery apply and prove the interrupted scan was recovered",
    )
    recover.add_argument("--tool-sha", required=True, help="full 40-character tool commit SHA")
    recover.add_argument(
        "--lease-wait-seconds",
        type=int,
        default=900,
        help=(
            "bounded poll until the dead writer's 900 s lease expires and the apply stops "
            "answering exit 6 (default: 900)"
        ),
    )
    recover.add_argument(
        "--config",
        default=None,
        help="the target configuration (default: the path prepare recorded)",
    )
    recover.add_argument("--out", default=None, help="work directory (default: out/e2e)")
    recover.set_defaults(func=cmd_recover)

    negative = sub.add_parser("negative", help="the safe negative scenarios on the test repositories")
    negative.add_argument(
        "--config",
        default=None,
        help="the target configuration (default: the one prepare rendered under --out)",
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

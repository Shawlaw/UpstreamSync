"""Emit and validate the UpstreamSync pin block that a downstream repository copies.

Why a generator instead of a hand-edited document
    A consumer must bind three independent things to **one commit**: the contract bundle (its
    git tree SHA and every file hash), the reusable workflow (`watch.yml@<sha>`) and the CLI
    (`tool_ref`, the exact commit the workflow checks out and installs).  Typing those by hand
    is how a consumer ends up mixing a workflow SHA from one commit with contract hashes from
    another.  This tool reads all of them from git objects, so the emitted block is always
    self-consistent for the commit it names, and the block carries its own SHA-256 so a
    consumer can detect an edited copy.

Usage
    python tools/pins.py --repo-sha <revision>          # print the pin block (TOML)
    python tools/pins.py --repo-sha <revision> --json   # print the same payload as JSON
    python tools/pins.py --repo-sha <candidate> --workflow-verified-at <tested>
    python tools/pins.py --check tools.lock.toml        # validate a lock file

    ``--repo-sha`` accepts anything ``git rev-parse <rev>^{commit}`` resolves (``HEAD``, a tag,
    a branch or a full SHA) because it is a developer convenience; the value written into the
    block is always the resolved **full 40-character commit SHA**, never ``main``.

Exit codes
    0  printed or validated successfully
    2  usage error, unknown revision, or an invalid lock file

The block is documentation, not a trust anchor: the contract bundle itself is verified with
``upstream-sync contract verify`` and the workflow is verified by ``docs/workflow.md``'s pinned
action/ref rules.  ``validate_lock`` only proves the *shape* and the self-checksum.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

#: Repository root (this file lives at ``<root>/tools/pins.py``).
REPO_ROOT = Path(__file__).resolve().parents[1]
#: Lock file schema version (independent of the contract version and the package version).
LOCK_SCHEMA_VERSION = "1.0.0"
#: Where the reusable workflow lives, as the consumer must spell it.
WORKFLOW_REPOSITORY = "Shawlaw/UpstreamSync"
WORKFLOW_PATH = ".github/workflows/watch.yml"
#: Path of the contract bundle inside the repository.
CONTRACT_PATH = "contracts/issue-task/v1"

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
PLACEHOLDER = re.compile(r"^<[^<>]+>$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._/-]+$")

EXIT_OK = 0
EXIT_USAGE = 2


class PinError(RuntimeError):
    """A revision could not be read or a lock file is malformed."""


# --------------------------------------------------------------------------
# reading the revision from git
# --------------------------------------------------------------------------
def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = " ".join(result.stderr.split()) or f"exit {result.returncode}"
        raise PinError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def resolve_commit(revision: str) -> str:
    """Resolve any git revision to the lowercase 40-hex commit SHA it names."""
    if not revision or any(character.isspace() for character in revision):
        raise PinError("--repo-sha must be a single git revision, not an empty or multi-line value")
    output = _git("rev-parse", "--verify", f"{revision}^{{commit}}").strip()
    if not FULL_SHA.match(output):
        raise PinError(f"{revision!r} did not resolve to a full commit SHA (got {output!r})")
    return output


def contract_tree_sha(revision: str) -> str:
    """The git tree object SHA of ``contracts/issue-task/v1`` at ``revision``."""
    output = _git("rev-parse", f"{revision}:{CONTRACT_PATH}").strip()
    if not FULL_SHA.match(output):
        raise PinError(f"{revision}:{CONTRACT_PATH} did not resolve to a tree SHA (got {output!r})")
    return output


def contract_file_hashes(revision: str) -> dict[str, str]:
    """Parse the committed ``SHA256SUMS`` at ``revision`` (never the working-tree copy)."""
    text = _git("show", f"{revision}:{CONTRACT_PATH}/SHA256SUMS")
    hashes: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        if not separator or not SHA256.match(digest) or not name:
            raise PinError(f"malformed SHA256SUMS line at {revision}: {line!r}")
        hashes[name] = digest
    if not hashes:
        raise PinError(f"{revision}:{CONTRACT_PATH}/SHA256SUMS is empty")
    return hashes


def project_version(revision: str) -> str:
    """The package version declared by ``pyproject.toml`` at ``revision``."""
    document = tomllib.loads(_git("show", f"{revision}:pyproject.toml"))
    version = document.get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise PinError(f"{revision}:pyproject.toml has no [project].version")
    return version


# --------------------------------------------------------------------------
# building and rendering the block
# --------------------------------------------------------------------------
def checksum_of(block: dict[str, Any]) -> str:
    """SHA-256 of the canonical block payload *without* the self-checksum field.

    The checksum is computed over ``json.dumps(payload, sort_keys=True, separators=(",", ":"))``
    of everything except ``upstream_sync.pin`` so the field order and the TOML formatting do not
    affect it.  It detects an edited pin block; it is not a signature.
    """
    body = {key: value for key, value in block.items()}
    upstream = dict(body["upstream_sync"])
    upstream.pop("pin", None)
    body["upstream_sync"] = upstream
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def pin_block(revision: str, *, workflow_verified_at: str | None = None) -> dict[str, Any]:
    """Build the complete, self-checksummed pin block for ``revision``.

    ``workflow_verified_at`` is optional and records a *different* commit when the reusable
    workflow was executed and verified on GitHub at a commit other than the candidate
    ``tool_ref``.  The block can therefore express "the tool you install is this commit, and the
    workflow behaviour was proven at that commit" without conflating the two.
    """
    commit = resolve_commit(revision)
    block: dict[str, Any] = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "upstream_sync": {
            "version": project_version(commit),
            "tool_ref": commit,
            "workflow": f"{WORKFLOW_REPOSITORY}/{WORKFLOW_PATH}@{commit}",
            "contract": {
                "tree_sha": contract_tree_sha(commit),
                "files": dict(sorted(contract_file_hashes(commit).items())),
            },
        },
    }
    if workflow_verified_at is not None:
        block["upstream_sync"]["workflow_verified_at"] = resolve_commit(workflow_verified_at)
    block["upstream_sync"]["pin"] = {"block_sha256": checksum_of(block)}
    return block


def _toml_string(value: str) -> str:
    """Render a string as a TOML basic string (JSON escaping is compatible here)."""
    return json.dumps(value, ensure_ascii=True)


def render_toml(block: dict[str, Any]) -> str:
    """Render the block as the TOML a consumer copies into ``tools.lock.toml``."""
    upstream = block["upstream_sync"]
    contract = upstream["contract"]
    lines = [
        "# UpstreamSync pin block - generated by tools/pins.py.",
        "# Copy it into your repository as tools.lock.toml and pin the same commit everywhere.",
        "# Never use `main`; every value below is bound to one full commit SHA.",
        f"schema_version = {_toml_string(block['schema_version'])}",
        "",
        "[upstream_sync]",
        f"version = {_toml_string(upstream['version'])}",
        f"tool_ref = {_toml_string(upstream['tool_ref'])}",
        f"workflow = {_toml_string(upstream['workflow'])}",
    ]
    if "workflow_verified_at" in upstream:
        lines.append(f"workflow_verified_at = {_toml_string(upstream['workflow_verified_at'])}")
    lines.extend(
        [
            "",
            "[upstream_sync.contract]",
            f"tree_sha = {_toml_string(contract['tree_sha'])}",
            "",
            "[upstream_sync.contract.files]",
        ]
    )
    lines.extend(
        f"{_toml_string(name)} = {_toml_string(digest)}" for name, digest in contract["files"].items()
    )
    lines.extend(
        [
            "",
            "[upstream_sync.pin]",
            f"block_sha256 = {_toml_string(upstream['pin']['block_sha256'])}",
            "",
        ]
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# validating a lock file
# --------------------------------------------------------------------------
def _expect(mapping: Any, key: str, where: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise PinError(f"{where}: missing {key!r}")
    return mapping[key]


def _check_sha(value: Any, where: str, *, allow_placeholders: bool) -> str:
    if not isinstance(value, str) or not value:
        raise PinError(f"{where}: expected a full commit SHA string")
    if allow_placeholders and PLACEHOLDER.match(value):
        return value
    if not FULL_SHA.match(value):
        raise PinError(f"{where}: expected a full 40-character lowercase commit SHA, got {value!r}")
    return value


def _check_digest(value: Any, where: str, *, allow_placeholders: bool) -> str:
    if not isinstance(value, str) or not value:
        raise PinError(f"{where}: expected a SHA-256 string")
    if allow_placeholders and PLACEHOLDER.match(value):
        return value
    if not SHA256.match(value):
        raise PinError(f"{where}: expected a 64-character lowercase SHA-256, got {value!r}")
    return value


def validate_lock_data(block: Any, *, allow_placeholders: bool = False) -> dict[str, Any]:
    """Validate the *shape* and the self-checksum of a parsed lock block.

    ``allow_placeholders`` exists for :file:`examples/tools.lock.toml`, whose numbers cannot be
    known before a release is authorized: a placeholder must be spelled ``<...>`` and is
    reported as ``placeholder`` rather than silently accepted as a real pin.  A lock that is
    meant to be used must be validated without that flag.

    Returns the (unmodified) block on success and raises :class:`PinError` otherwise.
    """
    if not isinstance(block, dict):
        raise PinError("lock: expected a TOML table")
    unknown_top = set(block) - {"schema_version", "upstream_sync"}
    if unknown_top:
        raise PinError(f"lock: unknown top-level key(s): {', '.join(sorted(unknown_top))}")
    version = _expect(block, "schema_version", "lock")
    if version != LOCK_SCHEMA_VERSION:
        raise PinError(f"lock: unsupported schema_version {version!r}; expected {LOCK_SCHEMA_VERSION!r}")

    upstream = _expect(block, "upstream_sync", "lock")
    unknown_upstream = set(upstream) - {
        "version",
        "tool_ref",
        "workflow",
        "workflow_verified_at",
        "contract",
        "pin",
    }
    if unknown_upstream:
        raise PinError(f"lock: unknown [upstream_sync] key(s): {', '.join(sorted(unknown_upstream))}")

    package_version = _expect(upstream, "version", "lock.upstream_sync")
    if not isinstance(package_version, str) or not package_version:
        raise PinError("lock.upstream_sync.version: expected a version string")

    tool_ref = _check_sha(
        _expect(upstream, "tool_ref", "lock.upstream_sync"),
        "lock.upstream_sync.tool_ref",
        allow_placeholders=allow_placeholders,
    )
    workflow = _expect(upstream, "workflow", "lock.upstream_sync")
    if not isinstance(workflow, str):
        raise PinError("lock.upstream_sync.workflow: expected a string")
    expected_prefix = f"{WORKFLOW_REPOSITORY}/{WORKFLOW_PATH}@"
    if not workflow.startswith(expected_prefix):
        raise PinError(
            f"lock.upstream_sync.workflow: expected {expected_prefix}<commit-sha>, got {workflow!r}"
        )
    workflow_ref = workflow[len(expected_prefix) :]
    if not (allow_placeholders and PLACEHOLDER.match(workflow_ref)):
        if not FULL_SHA.match(workflow_ref):
            raise PinError(f"lock.upstream_sync.workflow: {workflow_ref!r} is not a full commit SHA")
        if not (allow_placeholders and PLACEHOLDER.match(tool_ref)) and workflow_ref != tool_ref:
            raise PinError(
                "lock.upstream_sync.workflow: the workflow ref must equal tool_ref "
                f"(workflow {workflow_ref!r}, tool_ref {tool_ref!r})"
            )

    if "workflow_verified_at" in upstream:
        _check_sha(
            upstream["workflow_verified_at"],
            "lock.upstream_sync.workflow_verified_at",
            allow_placeholders=allow_placeholders,
        )

    contract = _expect(upstream, "contract", "lock.upstream_sync")
    unknown_contract = set(contract) - {"tree_sha", "files"}
    if unknown_contract:
        raise PinError(f"lock.upstream_sync.contract: unknown key(s): {', '.join(sorted(unknown_contract))}")
    _check_sha(
        _expect(contract, "tree_sha", "lock.upstream_sync.contract"),
        "lock.upstream_sync.contract.tree_sha",
        allow_placeholders=allow_placeholders,
    )
    files = _expect(contract, "files", "lock.upstream_sync.contract")
    if not isinstance(files, dict) or not files:
        raise PinError("lock.upstream_sync.contract.files: expected a non-empty table")
    for name, digest in files.items():
        if not isinstance(name, str) or not SAFE_NAME.match(name):
            raise PinError(f"lock.upstream_sync.contract.files: unsafe file name {name!r}")
        if name.startswith("/") or ".." in name.split("/"):
            raise PinError(f"lock.upstream_sync.contract.files: unsafe file name {name!r}")
        _check_digest(
            digest,
            f"lock.upstream_sync.contract.files.{name}",
            allow_placeholders=allow_placeholders,
        )

    pin = _expect(upstream, "pin", "lock.upstream_sync")
    recorded = _check_digest(
        _expect(pin, "block_sha256", "lock.upstream_sync.pin"),
        "lock.upstream_sync.pin.block_sha256",
        allow_placeholders=allow_placeholders,
    )
    if not (allow_placeholders and PLACEHOLDER.match(recorded)):
        computed = checksum_of(block)
        if computed != recorded:
            raise PinError(
                "lock.upstream_sync.pin.block_sha256: the block was edited after it was generated "
                f"(recorded {recorded}, computed {computed})"
            )
    return block


def validate_lock(path: str | Path, *, allow_placeholders: bool = False) -> dict[str, Any]:
    """Load and validate a ``tools.lock.toml`` file; raise :class:`PinError` on any problem."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise PinError(f"cannot read lock file {path}: {exc}") from exc
    try:
        block = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PinError(f"{path}: not valid TOML: {exc}") from exc
    return validate_lock_data(block, allow_placeholders=allow_placeholders)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pins.py",
        description=(
            "Print the UpstreamSync pin block for one commit, or validate a tools.lock.toml. "
            "Exit codes: 0 ok, 2 usage or invalid lock."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--repo-sha",
        metavar="REV",
        help="commit to pin (any git revision that resolves to a commit; the output is the full SHA)",
    )
    source.add_argument("--check", metavar="PATH", help="validate a tools.lock.toml instead of printing")
    source.add_argument(
        "--check-example",
        metavar="PATH",
        help="validate a template lock that still contains <...> placeholders",
    )
    parser.add_argument("--json", action="store_true", help="print the payload as JSON instead of TOML")
    parser.add_argument(
        "--workflow-verified-at",
        metavar="REV",
        default=None,
        help=(
            "optional commit whose reusable workflow was verified on GitHub, when that commit "
            "differs from the candidate --repo-sha; recorded in the block as workflow_verified_at"
        ),
    )
    args = parser.parse_args(argv)

    try:
        if args.workflow_verified_at is not None and args.repo_sha is None:
            raise PinError("--workflow-verified-at is only valid together with --repo-sha")
        if args.check is not None:
            block = validate_lock(args.check)
            print(f"lock OK  {args.check}")
            return EXIT_OK
        if args.check_example is not None:
            block = validate_lock(args.check_example, allow_placeholders=True)
            print(f"lock template OK  {args.check_example}  (placeholders are not pins)")
            return EXIT_OK
        block = pin_block(args.repo_sha, workflow_verified_at=args.workflow_verified_at)
    except PinError as exc:
        print(f"pins: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.json:
        print(json.dumps(block, indent=2, sort_keys=True))
    else:
        sys.stdout.write(render_toml(block))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())

"""Authority layer for the vendored issue-task contract (``contracts/issue-task/v1``).

Everything in this module is *contractual*: the hashes, the schemas, the
fixtures and the deterministic task id derivation are frozen by
``contracts/issue-task/v1/PROTOCOL.md``.  No other module may re-implement or
relax these rules.

Design notes
------------
* The contract directory in git is the single source of truth.  The wheel
  embeds a copy at ``upstream_sync/_contracts`` purely so that an installed
  CLI can verify itself; the embedded copy is generated at build time from the
  git directory, never edited by hand.
* Verification never trusts a locally modified file: ``SHA256SUMS`` pins every
  file listed in it, and verification fails if the directory contains files the
  manifest does not list (that is how a hand edit gets caught).
* The one exception is *installer artefacts*: ``pip`` byte-compiles the embedded
  copy when the wheel is installed, so a ``__pycache__`` directory of ``.pyc``
  files can appear inside the contract directory that was never in git.  Those
  are ignored (see :func:`_is_installer_artifact`); every other unlisted file is
  still an error, so the "unlisted file" rule keeps its force.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from . import CONTRACT_VERSION
from .errors import ContractError

CONTRACT_RELATIVE = Path("contracts") / "issue-task" / "v1"
SUMS_FILE = "SHA256SUMS"
SCHEMA_FILES = {
    "task": "task.schema.json",
    "state": "state.schema.json",
    "verdict": "verdict.schema.json",
}

#: Hard parser limits from the protocol (a 64 KiB envelope limit).
MAX_ISSUE_BODY_BYTES = 64 * 1024


# --------------------------------------------------------------------------
# locating the contract
# --------------------------------------------------------------------------
def _is_contract_dir(path: Path) -> bool:
    return (path / SUMS_FILE).is_file() and (path / SCHEMA_FILES["task"]).is_file()


def contract_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the contract directory.

    Order: explicit argument, ``UPSTREAM_SYNC_CONTRACT_DIR``, the copy embedded
    in the installed wheel, then a walk upwards from this file and from the
    current working directory (repository checkout).
    """
    candidates: list[Path] = []
    if explicit is not None:
        # An explicit path is authoritative: never silently fall back to a
        # different copy when the caller asked for a specific one.
        requested = Path(explicit)
        try:
            resolved = requested.resolve()
        except OSError as exc:  # pragma: no cover - defensive
            raise ContractError("contract directory is not accessible", detail=str(exc)) from exc
        if not _is_contract_dir(resolved):
            raise ContractError(
                "contract directory not found",
                detail=f"{requested} does not contain {SUMS_FILE} and {SCHEMA_FILES['task']}",
            )
        return resolved

    env = os.environ.get("UPSTREAM_SYNC_CONTRACT_DIR")
    if env:
        candidates.append(Path(env))

    package_dir = Path(__file__).resolve().parent
    candidates.append(package_dir / "_contracts" / "issue-task" / "v1")

    for start in (package_dir, Path.cwd().resolve()):
        for parent in (start, *start.parents):
            candidates.append(parent / CONTRACT_RELATIVE)

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:  # pragma: no cover - defensive
            continue
        if _is_contract_dir(resolved):
            return resolved

    raise ContractError(
        "contract directory not found",
        detail="looked for contracts/issue-task/v1 relative to the package, the working "
        "directory and UPSTREAM_SYNC_CONTRACT_DIR",
    )


# --------------------------------------------------------------------------
# strict JSON parsing
# --------------------------------------------------------------------------
def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ContractError("duplicate JSON key rejected", detail=key)
        seen[key] = value
    return seen


def _reject_constant(name: str) -> Any:
    raise ContractError("non-finite JSON number rejected", detail=name)


def loads_strict(text: str | bytes, *, max_bytes: int | None = MAX_ISSUE_BODY_BYTES) -> Any:
    """Parse JSON, rejecting duplicate keys, NaN/Infinity and oversized input."""
    raw = text.encode() if isinstance(text, str) else text
    if max_bytes is not None and len(raw) > max_bytes:
        raise ContractError("JSON payload too large", detail=f"{len(raw)} bytes > {max_bytes} byte limit")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError("JSON payload is not valid UTF-8", detail=str(exc)) from exc
    try:
        return json.loads(
            decoded,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        raise ContractError(
            "malformed JSON", detail=f"{exc.msg} at line {exc.lineno} col {exc.colno}"
        ) from exc


def dumps_canonical(obj: Any) -> str:
    """Compact, ASCII-only, key-order preserving serialisation used for hashing."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True)


# --------------------------------------------------------------------------
# hashes and schemas
# --------------------------------------------------------------------------
def parse_sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise ContractError("malformed SHA256SUMS line", detail=f"line {line_no}")
        digest, name = parts
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ContractError("malformed SHA256SUMS digest", detail=f"line {line_no}")
        if name in sums:
            raise ContractError("duplicate entry in SHA256SUMS", detail=name)
        sums[name] = digest
    if not sums:
        raise ContractError("SHA256SUMS is empty")
    return sums


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: Directory name an installer (``pip``, ``compileall``) uses for bytecode caches.
BYTECODE_CACHE_DIR = "__pycache__"
#: Byte-compiled file suffixes an installer may leave behind.
BYTECODE_SUFFIXES = (".pyc", ".pyo")


def _is_installer_artifact(relative: PurePosixPath) -> bool:
    """Whether ``relative`` is an installer artefact rather than contract content.

    The exemption is deliberately narrow and covers only what a byte-compiling
    installer writes:

    * the file sits **inside** a directory named ``__pycache__`` (a path component
      other than the file name itself), or
    * the file's suffix is ``.pyc`` or ``.pyo``.

    A regular *file* literally named ``__pycache__`` is therefore still an
    unexpected file, and any other extra file — including one named like a
    contract file — is rejected exactly as before.
    """
    if relative.suffix in BYTECODE_SUFFIXES:
        return True
    return BYTECODE_CACHE_DIR in relative.parts[:-1]


def _iter_manifest_files(root: Path) -> Iterable[str]:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = PurePosixPath(path.relative_to(root).as_posix())
        if _is_installer_artifact(relative):
            continue
        yield relative.as_posix()


@dataclass(frozen=True)
class ContractHashes:
    """Evidence bundle produced by :func:`verify`."""

    root: Path
    version: str
    sums: Mapping[str, str]
    files: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract_dir": str(self.root),
            "version": self.version,
            "file_count": len(self.files),
            "sha256": dict(self.sums),
        }


def verify(root: str | os.PathLike[str] | None = None) -> ContractHashes:
    """Verify hashes, schemas, fixtures and the deterministic task id."""
    base = contract_dir(root)
    sums = parse_sums((base / SUMS_FILE).read_text(encoding="utf-8"))

    actual = set(_iter_manifest_files(base))
    listed = set(sums)
    missing = sorted(listed - actual)
    # SHA256SUMS cannot hash itself and is therefore never listed.
    unexpected = sorted(actual - listed - {SUMS_FILE})
    if missing:
        raise ContractError("contract files listed in SHA256SUMS are missing", detail=", ".join(missing))
    if unexpected:
        raise ContractError(
            "contract directory contains files absent from SHA256SUMS", detail=", ".join(unexpected)
        )

    for name in sorted(sums):
        digest = sha256_file(base / name)
        if digest != sums[name]:
            raise ContractError(
                "contract file hash mismatch",
                detail=f"{name}: expected {sums[name]}, found {digest}",
            )

    verify_fixtures(base)
    verify_task_id_fixture(base)

    return ContractHashes(root=base, version=CONTRACT_VERSION, sums=sums, files=tuple(sorted(actual)))


_validator_cache: dict[tuple[str, str], Draft202012Validator] = {}


def schema(root: str | os.PathLike[str] | None, kind: str) -> Mapping[str, Any]:
    base = contract_dir(root)
    name = SCHEMA_FILES[kind]
    return json.loads((base / name).read_text(encoding="utf-8"))


def validator(root: str | os.PathLike[str] | None, kind: str) -> Draft202012Validator:
    base = contract_dir(root)
    key = (str(base), kind)
    cached = _validator_cache.get(key)
    if cached is not None:
        return cached
    document = schema(base, kind)
    Draft202012Validator.check_schema(document)
    created = Draft202012Validator(document, format_checker=FormatChecker())
    _validator_cache[key] = created
    return created


def validate(payload: Any, kind: str, *, root: str | os.PathLike[str] | None = None) -> Any:
    """Validate ``payload`` against a contract schema, raising ``ContractError``."""
    known = sorted(SCHEMA_FILES)
    if kind not in SCHEMA_FILES:
        raise ContractError("unknown contract schema", detail=f"{kind!r} not in {known}")
    check = validator(root, kind)
    errors = sorted(check.iter_errors(payload), key=lambda e: list(map(str, e.absolute_path)))
    if errors:
        rendered = "; ".join(
            f"/{'/'.join(map(str, err.absolute_path)) or '<root>'}: {err.message}" for err in errors[:10]
        )
        raise ContractError(f"{kind} payload violates contract schema", detail=rendered)
    return payload


def verify_fixtures(root: str | os.PathLike[str] | None = None) -> None:
    """Every ``fixtures/*.json`` must validate iff its filename lacks ``.invalid.``."""
    base = contract_dir(root)
    fixtures_dir = base / "fixtures"
    if not fixtures_dir.is_dir():
        raise ContractError("contract fixtures directory is missing", detail=str(fixtures_dir))
    for fixture in sorted(fixtures_dir.glob("*.json")):
        kind = fixture.name.split(".", 1)[0]
        if kind not in SCHEMA_FILES:
            raise ContractError("fixture has no matching schema", detail=fixture.name)
        payload = loads_strict(fixture.read_text(encoding="utf-8"), max_bytes=None)
        check = validator(base, kind)
        valid = check.is_valid(payload)
        expected_valid = ".invalid." not in fixture.name
        if valid != expected_valid:
            raise ContractError(
                "fixture contradicts schema",
                detail=f"{fixture.name}: expected {'valid' if expected_valid else 'invalid'}, got "
                f"{'valid' if valid else 'invalid'}",
            )
        # A valid payload must round-trip through the strict parser unchanged.
        if expected_valid and loads_strict(dumps_canonical(payload), max_bytes=None) != payload:
            raise ContractError("valid fixture does not round-trip", detail=fixture.name)


def verify_task_id_fixture(root: str | os.PathLike[str] | None = None) -> None:
    """The canonical task fixture must reproduce the documented task id exactly."""
    base = contract_dir(root)
    fixture = loads_strict(
        (base / "fixtures" / "task.valid.json").read_text(encoding="utf-8"), max_bytes=None
    )
    upstream = fixture["upstream"]
    kind, key = split_event_id(upstream["event_id"])
    expected = compute_task_id(
        source=fixture["source"],
        target_repo=fixture["repository"],
        upstream_repo=upstream["repository"],
        ref=upstream["ref"],
        from_sha=upstream["from_sha"],
        to_sha=upstream["to_sha"],
        event_kind=kind,
        event_key=key,
    )
    if expected != fixture["task_id"]:
        raise ContractError(
            "deterministic task_id mismatch",
            detail=f"fixture {fixture['task_id']} != computed {expected}",
        )


# --------------------------------------------------------------------------
# deterministic identity
# --------------------------------------------------------------------------
def split_event_id(event_id: str) -> tuple[str, str]:
    """Split ``<event_kind>:<event_key>``; the key may itself contain colons."""
    if ":" not in event_id:
        raise ContractError("event_id must be '<event_kind>:<event_key>'", detail=event_id)
    kind, key = event_id.split(":", 1)
    if not kind or not key:
        raise ContractError("event_id has an empty component", detail=event_id)
    return kind, key


def task_id_components(
    *,
    source: str,
    target_repo: str,
    upstream_repo: str,
    ref: str,
    from_sha: str | None,
    to_sha: str,
    event_kind: str,
    event_key: str,
) -> list[Any]:
    return [source, target_repo, upstream_repo, ref, from_sha, to_sha, event_kind, event_key]


def compute_task_id(
    *,
    source: str,
    target_repo: str,
    upstream_repo: str,
    ref: str,
    from_sha: str | None,
    to_sha: str,
    event_kind: str,
    event_key: str,
) -> str:
    """``task-`` + sha256 of the canonical component array (PROTOCOL.md §幂等键)."""
    payload = task_id_components(
        source=source,
        target_repo=target_repo,
        upstream_repo=upstream_repo,
        ref=ref,
        from_sha=from_sha,
        to_sha=to_sha,
        event_kind=event_kind,
        event_key=event_key,
    )
    return "task-" + hashlib.sha256(dumps_canonical(payload).encode("ascii")).hexdigest()


#: Domain separator for manually filed ("maintainer") tasks.
MAINTAINER_DOMAIN = "maintainer"


def compute_maintainer_task_id(*, target_repo: str, maintainer_key: str) -> str:
    """``task-`` + sha256 of ``["maintainer", target_repo, "maintainer", key]``.

    PROTOCOL.md §幂等键 requires maintainer tasks to use "an independent UUID or a
    stable hash of the issue number" that "must not override an existing task
    id".  This is the single implementation of that scheme, kept here — next to
    :func:`compute_task_id` — so the whole product has exactly one identity
    authority and no module rolls its own hash.
    """
    if not maintainer_key:
        raise ContractError("maintainer_key must be a non-empty string")
    payload = ["maintainer", target_repo, MAINTAINER_DOMAIN, maintainer_key]
    return "task-" + hashlib.sha256(dumps_canonical(payload).encode("ascii")).hexdigest()


def verify_task_identity(
    payload: Mapping[str, Any],
    *,
    root: str | os.PathLike[str] | None = None,
    maintainer_key: str | None = None,
) -> None:
    """Recompute the id of a task payload and reject any mismatch.

    ``upstream-sync`` tasks carry everything needed for verification inside the
    payload, so the id is always recomputed.  ``maintainer`` tasks are the
    exception: PROTOCOL.md only requires "a stable hash of an independent UUID or
    of the issue number", and the task schema has no field that could carry that
    input (``additionalProperties: false``).  Their identity therefore can only
    be pinned against a *trusted* value supplied by the caller — for example the
    id stored in the ledger for that issue.  Without such a value this function
    refuses rather than pretending the id was verified.
    """
    validate(payload, "task", root=root)
    if payload["source"] == "upstream-sync":
        upstream = payload.get("upstream")
        if not isinstance(upstream, Mapping):  # pragma: no cover - schema guarantees this
            raise ContractError("upstream-sync task without upstream block")
        kind, key = split_event_id(upstream["event_id"])
        expected = compute_task_id(
            source=payload["source"],
            target_repo=payload["repository"],
            upstream_repo=upstream["repository"],
            ref=upstream["ref"],
            from_sha=upstream["from_sha"],
            to_sha=upstream["to_sha"],
            event_kind=kind,
            event_key=key,
        )
        if expected != payload["task_id"]:
            raise ContractError(
                "task_id does not match its content",
                detail=f"claimed {payload['task_id']}, computed {expected}",
            )
        return

    if maintainer_key is None:
        raise ContractError(
            "maintainer task identity cannot be verified from the payload alone",
            detail="the contract carries no maintainer key; supply the trusted id from the "
            "ledger or issue record via maintainer_key",
        )
    expected = compute_maintainer_task_id(
        target_repo=payload["repository"],
        maintainer_key=maintainer_key,
    )
    if expected != payload["task_id"]:
        raise ContractError(
            "task_id does not match its maintainer identity",
            detail=f"claimed {payload['task_id']}, computed {expected}",
        )

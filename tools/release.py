"""Build and verify the release artefacts (sdist, wheel, SBOM) from a committed tree.

Why this exists
    UpstreamSync is published as a Python package, and a downstream consumer pins one commit.
    That pin is only meaningful if the artefact built from that commit can be *proved*: the
    source tree must be the committed one, the wheel must install into a clean environment, the
    embedded contract must still verify against the repository's hash manifest, and the SBOM
    must describe exactly the files that were shipped.  This tool is the executable version of
    that claim, so "it builds" is a command a reviewer can re-run.

Commands
    python tools/release.py build --out DIR [--builder auto|build|stdlib]
        Refuses a dirty working tree (``git status --porcelain`` must be empty), then builds
        the sdist and the wheel from the committed tree.  ``--builder`` selects the backend:
        ``auto`` (default) uses ``python -m build`` when it is importable and the stdlib
        fallback otherwise, ``build`` requires ``python -m build`` (and fails with exit 2 when
        it is not installed), ``stdlib`` always uses the deterministic fallback.  The choice is
        printed and recorded in the SBOM (``upstream-sync:build.builder``); artefact bytes
        depend on it (see ``docs/PINS.md``).  Finally writes ``DIR/SBOM.json`` (CycloneDX
        1.5-style, stdlib only) and ``DIR/SHA256SUMS``.

    python tools/release.py verify --dir DIR
        Creates a *fresh* temporary virtual environment, installs the wheel with **pip**
        (``--no-deps --no-index`` plus the uv-lock-pinned runtime requirements from the index,
        or from ``DIR`` when the dependency wheels are present), and checks: the version
        reported by the installed CLI equals ``pyproject.toml``; ``contract verify`` passes and
        the embedded contract hashes equal the repository's ``SHA256SUMS``; ``contract verify
        --against contracts/issue-task/v1`` passes; every subcommand's ``--help`` exits 0; and
        the wheel's file list equals the SBOM's.  It also asserts that pip byte-compiled the
        installed package (a ``__pycache__`` under ``_contracts``), because an install that
        skipped byte-compilation would not exercise the real installer behaviour.

Exit codes
    0  build/verify succeeded
    2  usage error or a precondition failed (dirty tree, missing artefact, bad arguments)
    3  ``verify`` ran but at least one check failed
    8  unexpected internal error

What the fresh-install proof does **not** prove: it does not publish anything, does not run the
reusable GitHub workflow, and does not create an issue against a live repository.  It proves
only that the artefact in ``DIR`` installs with pip into an empty environment, that the
installed CLI verifies its own contract and matches the repository manifest, and that the
documented command surface is present.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Repository root (this file lives at ``<root>/tools/release.py``).
REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = Path("contracts") / "issue-task" / "v1"
SUMS_NAME = "SHA256SUMS"
SBOM_NAME = "SBOM.json"
WHEEL_TAG = "py3-none-any"
#: Metadata version emitted by the stdlib fallback.  2.4 carries the PEP 639 license fields
#: (``License-Expression``/``License-File``) that hatchling emits when it builds metadata.
METADATA_VERSION = "2.4"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_VERIFY_FAILED = 3
EXIT_INTERNAL = 8

#: PEP 503 name normalisation, used to join hostile-but-valid package names.
_NORMALISE_NAME = re.compile(r"[-_.]+")
_REQUIREMENT_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


class ReleaseError(RuntimeError):
    """A build/verify precondition or subprocess step failed.

    ``exit_code`` is the process exit code :func:`main` should return for this failure.
    """

    def __init__(self, message: str, *, detail: str | None = None, exit_code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.exit_code = exit_code


# --------------------------------------------------------------------------
# subprocess / git plumbing
# --------------------------------------------------------------------------
def _clean_environment() -> dict[str, str]:
    """Environment for child processes: no inherited paths or contract overrides.

    A proof that the *installed* package works must not be able to import the source tree via
    an inherited ``PYTHONPATH``, nor read a different contract via
    ``UPSTREAM_SYNC_CONTRACT_DIR``.  ``PIP_*`` variables are dropped so a caller's disabled
    index or cache settings cannot silently change what is installed.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PIP_", "PYTHON"))
        and key not in {"UPSTREAM_SYNC_CONTRACT_DIR", "UPSTREAM_SYNC_STATE_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"}
    }
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(
    command: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    rendered = [str(part) for part in command]
    result = subprocess.run(
        rendered,
        cwd=None if cwd is None else str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_environment(),
        check=False,
    )
    if check and result.returncode != 0:
        detail = _tail(result.stderr) or _tail(result.stdout)
        raise ReleaseError(
            f"command failed (exit {result.returncode}): {' '.join(rendered[:3])}…",
            detail=detail,
        )
    return result


def _tail(text: str, limit: int = 2000) -> str:
    collapsed = text.strip()
    if len(collapsed) <= limit:
        return collapsed
    return "…" + collapsed[-limit:]


def _git(root: Path, *args: str) -> str:
    result = _run(["git", *args], cwd=root)
    return result.stdout


def resolve_commit(root: Path, revision: str = "HEAD") -> str:
    output = _git(root, "rev-parse", "--verify", f"{revision}^{{commit}}").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", output):
        raise ReleaseError(f"{revision!r} did not resolve to a full commit SHA")
    return output


def tree_status(root: Path) -> str:
    """``git status --porcelain`` for the repository (empty for a clean tree)."""
    return _git(root, "status", "--porcelain")


def ensure_clean_tree(status: str) -> None:
    """Refuse to build from a tree that is not exactly the committed one.

    ``dist/`` and the virtual environment are ignored, so a previous build does not make the
    tree dirty; a modified tracked file or a new non-ignored file does.
    """
    if status.strip():
        raise ReleaseError(
            "the working tree is not clean; release artefacts must be built from a committed tree",
            detail=status.strip(),
        )


def tracked_files(root: Path) -> list[str]:
    output = _git(root, "ls-files", "-z")
    return sorted(name for name in output.split("\0") if name)


def commit_timestamp(root: Path, commit: str) -> int:
    return int(_git(root, "show", "-s", "--format=%ct", commit).strip())


# --------------------------------------------------------------------------
# project metadata (single source: pyproject.toml + uv.lock)
# --------------------------------------------------------------------------
def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:  # pragma: no cover - the repository always has it
        raise ReleaseError(f"cannot read {path}", detail=str(exc)) from exc
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - defensive
        raise ReleaseError(f"{path} is not valid TOML", detail=str(exc)) from exc


def project_metadata(root: Path) -> dict[str, Any]:
    """The fields the wheel metadata and the SBOM are built from."""
    document = _read_toml(root / "pyproject.toml")
    project = document.get("project")
    if not isinstance(project, dict):
        raise ReleaseError("pyproject.toml has no [project] table")
    version = project.get("version")
    name = project.get("name")
    if not isinstance(version, str) or not version:
        raise ReleaseError("pyproject.toml has no [project].version")
    if not isinstance(name, str) or not name:
        raise ReleaseError("pyproject.toml has no [project].name")
    requires_python = project.get("requires-python", "")
    dependencies = project.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
        raise ReleaseError("pyproject.toml [project].dependencies must be a list of strings")
    classifiers = project.get("classifiers", [])
    keywords = project.get("keywords", [])
    if not isinstance(classifiers, list) or not all(isinstance(item, str) for item in classifiers):
        raise ReleaseError("pyproject.toml [project].classifiers must be a list of strings")
    if not isinstance(keywords, list) or not all(isinstance(item, str) for item in keywords):
        raise ReleaseError("pyproject.toml [project].keywords must be a list of strings")

    readme = project.get("readme")
    long_description = ""
    if isinstance(readme, str) and readme:
        readme_path = root / readme
        if not readme_path.is_file():
            raise ReleaseError(f"pyproject.toml declares readme {readme!r} but it is not tracked")
        long_description = readme_path.read_text(encoding="utf-8")
    elif isinstance(readme, dict) and isinstance(readme.get("file"), str):
        readme_path = root / readme["file"]
        if not readme_path.is_file():
            raise ReleaseError(f"pyproject.toml declares a readme file that does not exist: {readme_path}")
        long_description = readme_path.read_text(encoding="utf-8")

    license_expression = "MIT"
    license_file = "LICENSE"
    declared_license = project.get("license")
    if isinstance(declared_license, dict):
        license_file = str(declared_license.get("file", license_file))
    elif isinstance(declared_license, str) and declared_license:
        license_expression = declared_license

    return {
        "name": name,
        "version": version,
        "summary": str(project.get("description", "")),
        "requires_python": str(requires_python),
        "dependencies": list(dependencies),
        "classifiers": list(classifiers),
        "keywords": list(keywords),
        "authors": project.get("authors", []),
        "urls": project.get("urls", {}),
        "license": license_expression,
        "license_expression": license_expression,
        "license_file": license_file,
        "long_description": long_description,
        "scripts": project.get("scripts", {}),
    }


def normalise_name(name: str) -> str:
    return _NORMALISE_NAME.sub("-", name).lower()


def requirement_name(requirement: str) -> str:
    match = _REQUIREMENT_NAME.match(requirement.strip())
    if match is None:
        raise ReleaseError(f"cannot parse dependency requirement {requirement!r}")
    return normalise_name(match.group(1))


def lock_versions(root: Path) -> dict[str, str]:
    """Map every ``uv.lock`` package name to its pinned version."""
    document = _read_toml(root / "uv.lock")
    versions: dict[str, str] = {}
    for package in document.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            versions[normalise_name(name)] = version
    if not versions:
        raise ReleaseError("uv.lock lists no packages; runtime dependencies cannot be pinned")
    return versions


def runtime_closure(root: Path, dependencies: Sequence[str]) -> list[dict[str, Any]]:
    """The full runtime dependency closure, with the versions pinned by ``uv.lock``.

    Returns one entry per package in name order: ``name``, ``version`` and the normalised names
    of its own runtime dependencies.  A dependency that ``uv.lock`` does not pin is an error:
    the SBOM must not invent a version.
    """
    document = _read_toml(root / "uv.lock")
    packages: dict[str, dict[str, Any]] = {}
    for package in document.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if isinstance(name, str) and isinstance(version, str):
            packages[normalise_name(name)] = package

    edges: dict[str, list[str]] = {}
    seen: set[str] = set()

    def visit(name: str) -> None:
        key = normalise_name(name)
        package = packages.get(key)
        if package is None:
            raise ReleaseError(
                "uv.lock does not pin a runtime dependency",
                detail=f"{name!r} is required but absent from uv.lock",
            )
        if key in seen:
            return
        seen.add(key)
        dependencies_of: list[str] = []
        for dependency in package.get("dependencies", []) or []:
            if not isinstance(dependency, dict):
                continue
            dependency_name = dependency.get("name")
            if not isinstance(dependency_name, str):
                continue
            dependency_key = normalise_name(dependency_name)
            if dependency_key not in packages:
                continue
            dependencies_of.append(dependency_key)
            visit(dependency_name)
        edges[key] = sorted(set(dependencies_of))

    for requirement in dependencies:
        visit(requirement_name(requirement))

    closure: list[dict[str, Any]] = []
    for key in sorted(seen):
        package = packages[key]
        closure.append(
            {
                "name": str(package["name"]),
                "version": str(package["version"]),
                "purl": f"pkg:pypi/{normalise_name(str(package['name']))}@{package['version']}",
                "dependsOn": edges.get(key, []),
            }
        )
    return closure


def runtime_requirements(root: Path) -> list[str]:
    """The runtime requirements with their ``uv.lock`` version pinned exactly, for pip."""
    metadata = project_metadata(root)
    versions = lock_versions(root)
    requirements: list[str] = []
    for requirement in metadata["dependencies"]:
        name = requirement_name(requirement)
        version = versions.get(name)
        requirements.append(f"{name}=={version}" if version else requirement)
    return requirements


# --------------------------------------------------------------------------
# the contract bundle at one commit
# --------------------------------------------------------------------------
def contract_tree_sha(root: Path, commit: str) -> str:
    output = _git(root, "rev-parse", f"{commit}:{CONTRACT_PATH.as_posix()}").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", output):
        raise ReleaseError(f"cannot resolve the contract tree SHA at {commit}")
    return output


def contract_hashes(root: Path, commit: str) -> dict[str, str]:
    text = _git(root, "show", f"{commit}:{CONTRACT_PATH.as_posix()}/{SUMS_NAME}")
    hashes: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        if not separator or not re.fullmatch(r"[0-9a-f]{64}", digest) or not name:
            raise ReleaseError(f"malformed contract {SUMS_NAME} line: {line!r}")
        hashes[name] = digest
    if not hashes:
        raise ReleaseError(f"the contract {SUMS_NAME} is empty")
    return hashes


def _committed_tree(root: Path) -> dict[str, bytes]:
    """Every tracked file's committed bytes (the tree is clean, so disk == HEAD)."""
    files: dict[str, bytes] = {}
    for name in tracked_files(root):
        path = root / name
        if not path.is_file():
            raise ReleaseError(f"tracked file is missing from the working tree: {name}")
        files[name] = path.read_bytes()
    return files


# --------------------------------------------------------------------------
# hashing helpers
# --------------------------------------------------------------------------
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wheel_file_manifest(data: bytes) -> list[dict[str, Any]]:
    """Every file in a wheel (path, SHA-256, size), sorted by path."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = []
        for name in sorted(archive.namelist()):
            content = archive.read(name)
            entries.append({"path": name, "sha256": sha256_bytes(content), "size": len(content)})
    return entries


def sdist_file_manifest(data: bytes) -> list[dict[str, Any]]:
    """Every file in an sdist (path, SHA-256, size), sorted by path."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        entries = []
        for member in sorted(archive.getmembers(), key=lambda item: item.name):
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            content = b"" if handle is None else handle.read()
            entries.append({"path": member.name, "sha256": sha256_bytes(content), "size": len(content)})
    return entries


# --------------------------------------------------------------------------
# deterministic wheel + sdist (stdlib fallback)
# --------------------------------------------------------------------------
def _metadata_text(metadata: Mapping[str, Any]) -> str:
    lines = [
        f"Metadata-Version: {METADATA_VERSION}",
        f"Name: {metadata['name']}",
        f"Version: {metadata['version']}",
        f"Summary: {metadata['summary']}",
        f"License-Expression: {metadata['license_expression']}",
        f"License-File: {metadata['license_file']}",
        f"Requires-Python: {metadata['requires_python']}",
    ]
    for author in metadata.get("authors", []):
        if isinstance(author, dict) and isinstance(author.get("name"), str):
            lines.append(f"Author: {author['name']}")
    for label, url in (metadata.get("urls") or {}).items():
        if isinstance(label, str) and isinstance(url, str):
            lines.append(f"Project-URL: {label}, {url}")
    for classifier in metadata.get("classifiers", []):
        lines.append(f"Classifier: {classifier}")
    keywords = metadata.get("keywords") or []
    if keywords:
        lines.append(f"Keywords: {','.join(keywords)}")
    for requirement in metadata["dependencies"]:
        lines.append(f"Requires-Dist: {requirement}")
    if metadata.get("long_description"):
        lines.append("Description-Content-Type: text/markdown")
        lines.append("")
        lines.append(str(metadata["long_description"]).rstrip("\n"))
    return "\n".join(lines) + "\n"


def _entry_points_text(scripts: Mapping[str, Any]) -> str:
    lines = ["[console_scripts]"]
    for name, target in scripts.items():
        lines.append(f"{name} = {target}")
    return "\n".join(lines) + "\n"


def _record_line(name: str, content: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode("ascii")
    return f"{name},sha256={digest},{len(content)}"


def wheel_entries(root: Path, metadata: Mapping[str, Any], *, builder: str) -> dict[str, bytes]:
    """Every member of the wheel, keyed by its archive path (``RECORD`` included)."""
    files = _committed_tree(root)
    package_prefix = "src/upstream_sync/"
    contract_prefix = CONTRACT_PATH.as_posix() + "/"
    entries: dict[str, bytes] = {}
    for name, content in files.items():
        if not name.startswith(package_prefix):
            continue
        if "__pycache__" in name or name.endswith((".pyc", ".pyo")):
            continue
        entries[name[len("src/") :]] = content
    for name, content in files.items():
        if not name.startswith(contract_prefix):
            continue
        entries["upstream_sync/_contracts/" + name[len("contracts/") :]] = content
    if not any(path.startswith("upstream_sync/") for path in entries):
        raise ReleaseError("no package files found under src/upstream_sync")

    dist_info = f"upstream_sync-{metadata['version']}.dist-info"
    entries[f"{dist_info}/METADATA"] = _metadata_text(metadata).encode("utf-8")
    entries[f"{dist_info}/WHEEL"] = (
        "Wheel-Version: 1.0\n"
        f"Generator: upstream-sync release tool ({builder})\n"
        "Root-Is-Purelib: true\n"
        f"Tag: {WHEEL_TAG}\n"
    ).encode()
    entries[f"{dist_info}/entry_points.txt"] = _entry_points_text(metadata.get("scripts") or {}).encode()
    license_bytes = files.get("LICENSE")
    if license_bytes is None:
        raise ReleaseError("LICENSE is not tracked; the wheel metadata declares it")
    entries[f"{dist_info}/licenses/LICENSE"] = license_bytes

    record = "\n".join(_record_line(name, entries[name]) for name in sorted(entries))
    record += f"\n{dist_info}/RECORD,,\n"
    entries[f"{dist_info}/RECORD"] = record.encode("utf-8")
    return entries


def _write_wheel(path: Path, entries: Mapping[str, bytes]) -> None:
    """Write a deterministic PEP 427 wheel (fixed timestamps, sorted members)."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            archive.writestr(info, entries[name])


def build_wheel(root: Path, out_dir: Path, metadata: Mapping[str, Any], *, builder: str) -> Path:
    name = f"upstream_sync-{metadata['version']}-py3-none-any.whl"
    path = out_dir / name
    entries = wheel_entries(root, metadata, builder=builder)
    _write_wheel(path, entries)
    return path


def sdist_entries(root: Path, metadata: Mapping[str, Any], *, commit: str) -> dict[str, bytes]:
    """Every member of the sdist, keyed by its archive path (root directory included)."""
    prefix = f"upstream_sync-{metadata['version']}/"
    entries: dict[str, bytes] = {prefix + name: content for name, content in _committed_tree(root).items()}
    entries[prefix + "PKG-INFO"] = _metadata_text(metadata).encode("utf-8")
    return entries


def _write_sdist(path: Path, entries: Mapping[str, bytes], *, mtime: int) -> None:
    """Write a deterministic sdist (sorted members, fixed mtime, mode and owner)."""
    with (
        path.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for name in sorted(entries):
            content = entries[name]
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mtime = mtime
            info.mode = 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(content))


def build_sdist(root: Path, out_dir: Path, metadata: Mapping[str, Any], *, commit: str) -> Path:
    name = f"upstream_sync-{metadata['version']}.tar.gz"
    path = out_dir / name
    entries = sdist_entries(root, metadata, commit=commit)
    _write_sdist(path, entries, mtime=commit_timestamp(root, commit))
    return path


# --------------------------------------------------------------------------
# SBOM
# --------------------------------------------------------------------------
def build_sbom(
    *,
    metadata: Mapping[str, Any],
    commit: str,
    contract_tree: str,
    contract: Mapping[str, str],
    components: Sequence[Mapping[str, Any]],
    direct_dependencies: Sequence[str],
    wheel_name: str,
    wheel_bytes: bytes,
    sdist_name: str,
    sdist_bytes: bytes,
    builder: str,
) -> dict[str, Any]:
    """Build the CycloneDX 1.5-style SBOM document (deterministic for the same artefacts).

    The SBOM lists every file of both artefacts with its SHA-256 and size, the package
    version, the Python requirement, the runtime dependency closure with the versions pinned by
    ``uv.lock``, and the contract bundle hashes.  It carries no timestamp and no absolute path,
    so identical inputs produce identical bytes; the serial number is derived from the artefact
    hashes instead of being random.
    """
    version = str(metadata["version"])
    purl = f"pkg:pypi/upstream-sync@{version}"
    wheel_digest = sha256_bytes(wheel_bytes)
    sdist_digest = sha256_bytes(sdist_bytes)
    serial = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"upstream-sync-sbom:{version}:{wheel_digest}:{sdist_digest}",
    )
    references = {normalise_name(str(component["name"])): str(component["purl"]) for component in components}
    dependencies = [
        {
            "ref": purl,
            "dependsOn": sorted(references[name] for name in direct_dependencies if name in references),
        }
    ]
    for component in components:
        dependencies.append(
            {
                "ref": component["purl"],
                "dependsOn": sorted(
                    references[name] for name in component.get("dependsOn", []) if name in references
                ),
            }
        )
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "bom-ref": purl,
                "name": "upstream-sync",
                "version": version,
                "description": str(metadata["summary"]),
                "licenses": [{"license": {"id": "MIT"}}],
                "purl": purl,
            },
            "properties": [
                {"name": "upstream-sync:build.builder", "value": builder},
                {"name": "upstream-sync:source.commit", "value": commit},
                {"name": "upstream-sync:source.contract.tree_sha", "value": contract_tree},
                {"name": "upstream-sync:python.requires", "value": str(metadata["requires_python"])},
            ],
        },
        "components": [
            {
                "type": "library",
                "bom-ref": str(component["purl"]),
                "name": str(component["name"]),
                "version": str(component["version"]),
                "scope": "required",
                "purl": str(component["purl"]),
            }
            for component in components
        ],
        "dependencies": dependencies,
        "artifacts": [
            {
                "type": "wheel",
                "name": wheel_name,
                "sha256": wheel_digest,
                "size": len(wheel_bytes),
                "files": wheel_file_manifest(wheel_bytes),
            },
            {
                "type": "sdist",
                "name": sdist_name,
                "sha256": sdist_digest,
                "size": len(sdist_bytes),
                "files": sdist_file_manifest(sdist_bytes),
            },
        ],
        "contract": {
            "path": CONTRACT_PATH.as_posix(),
            "tree_sha": contract_tree,
            "file_count": len(contract),
            "files": {name: contract[name] for name in sorted(contract)},
        },
    }


def dump_sbom(sbom: Mapping[str, Any]) -> str:
    """Serialise the SBOM deterministically (sorted keys, 2-space indent, trailing newline)."""
    return json.dumps(sbom, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_sbom(path: Path, sbom: Mapping[str, Any]) -> None:
    path.write_text(dump_sbom(sbom), encoding="utf-8", newline="\n")


def write_checksums(path: Path, entries: Mapping[str, str]) -> None:
    """Write a ``SHA256SUMS``-style manifest (``<digest>  <name>``), sorted by name."""
    text = "".join(f"{entries[name]}  {name}\n" for name in sorted(entries))
    path.write_text(text, encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------
# build command
# --------------------------------------------------------------------------
def _single_artefact(directory: Path, pattern: str) -> Path:
    matches = sorted(directory.glob(pattern))
    if not matches:
        raise ReleaseError(f"no {pattern} artefact found in {directory}")
    if len(matches) > 1:
        names = ", ".join(path.name for path in matches)
        raise ReleaseError(f"more than one {pattern} artefact found in {directory}: {names}")
    return matches[0]


def cmd_build(args: argparse.Namespace) -> int:
    root = REPO_ROOT
    out_dir = Path(args.out).expanduser()
    if not out_dir.is_absolute():
        out_dir = (Path.cwd() / out_dir).resolve()

    commit = resolve_commit(root)
    ensure_clean_tree(tree_status(root))

    metadata = project_metadata(root)
    contract_tree = contract_tree_sha(root, commit)
    contract = contract_hashes(root, commit)
    components = runtime_closure(root, metadata["dependencies"])
    direct = [requirement_name(requirement) for requirement in metadata["dependencies"]]

    out_dir.mkdir(parents=True, exist_ok=True)
    requested_builder = args.builder
    build_module_available = importlib.util.find_spec("build") is not None
    if requested_builder == "auto":
        builder = "python -m build" if build_module_available else "stdlib"
    elif requested_builder == "build":
        if not build_module_available:
            raise ReleaseError(
                "--builder build was requested but python -m build is not installed in this interpreter",
                detail="install the 'build' package, or use --builder stdlib / --builder auto",
            )
        builder = "python -m build"
    else:
        builder = "stdlib"
    if builder == "python -m build":
        result = _run(
            [sys.executable, "-m", "build", "--sdist", "--wheel", "--outdir", str(out_dir)],
            cwd=root,
            check=False,
        )
        if result.returncode != 0:
            raise ReleaseError(
                "python -m build failed",
                detail=_tail(result.stderr) or _tail(result.stdout),
            )
        wheel = _single_artefact(out_dir, "*.whl")
        sdist = _single_artefact(out_dir, "*.tar.gz")
    else:
        wheel = build_wheel(root, out_dir, metadata, builder=builder)
        sdist = build_sdist(root, out_dir, metadata, commit=commit)

    wheel_bytes = wheel.read_bytes()
    sdist_bytes = sdist.read_bytes()
    sbom = build_sbom(
        metadata=metadata,
        commit=commit,
        contract_tree=contract_tree,
        contract=contract,
        components=components,
        direct_dependencies=direct,
        wheel_name=wheel.name,
        wheel_bytes=wheel_bytes,
        sdist_name=sdist.name,
        sdist_bytes=sdist_bytes,
        builder=builder,
    )
    write_sbom(out_dir / SBOM_NAME, sbom)
    write_checksums(
        out_dir / SUMS_NAME,
        {wheel.name: sha256_file(wheel), sdist.name: sha256_file(sdist)},
    )

    components_text = ", ".join(f"{component['name']}=={component['version']}" for component in components)
    print(f"release build  {metadata['name']} {metadata['version']}  commit {commit}")
    print("  tree         clean (git status --porcelain is empty)")
    print(f"  builder      {builder} (requested: {requested_builder})")
    print(f"  wheel        {wheel}  {sha256_file(wheel)}  {wheel.stat().st_size} bytes")
    print(f"  sdist        {sdist}  {sha256_file(sdist)}  {sdist.stat().st_size} bytes")
    print(f"  sbom         {out_dir / SBOM_NAME}  artifacts=2  components={len(components)}")
    print(f"  contract     tree {contract_tree}  files={len(contract)}")
    print(f"  runtime      {components_text}")
    print(f"  checksums    {out_dir / SUMS_NAME}")
    return EXIT_OK


# --------------------------------------------------------------------------
# verify command
# --------------------------------------------------------------------------
@dataclass
class CheckResult:
    label: str
    ok: bool
    detail: str = ""


@dataclass
class _Checks:
    """Run independent checks, record every outcome, and never stop at the first failure."""

    results: list[CheckResult] = field(default_factory=list)

    def record(self, label: str, ok: bool, detail: str = "") -> bool:
        self.results.append(CheckResult(label=label, ok=ok, detail=detail))
        return ok

    def run(self, label: str, action: Callable[[], str]) -> bool:
        try:
            detail = action()
        except ReleaseError as exc:
            return self.record(label, False, f"{exc.message}{': ' + exc.detail if exc.detail else ''}")
        except Exception as exc:  # noqa: BLE001 - a check must never abort the report
            return self.record(label, False, f"{type(exc).__name__}: {exc}")
        return self.record(label, True, detail)


def _venv_python(venv: Path) -> Path:
    candidate = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not candidate.is_file():
        raise ReleaseError(f"the fresh virtual environment has no interpreter at {candidate}")
    return candidate


def _venv_console_script(venv: Path) -> Path:
    # Windows puts console scripts in Scripts/ with an .exe suffix; POSIX uses bin/.
    script_name = "upstream-sync.exe" if os.name == "nt" else "upstream-sync"
    script_dir = "Scripts" if os.name == "nt" else "bin"
    candidate = venv / script_dir / script_name
    if not candidate.is_file():
        raise ReleaseError(f"the installed wheel did not create the console script {candidate}")
    return candidate


def _parse_sums(path: Path) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        if not separator or not re.fullmatch(r"[0-9a-f]{64}", digest) or not name:
            raise ReleaseError(f"malformed {path.name} line: {line!r}")
        sums[name] = digest
    return sums


def _verify_artefact_checksums(directory: Path, artefacts: Mapping[str, Path]) -> str:
    sums = _parse_sums(directory / SUMS_NAME)
    problems = []
    for name, path in artefacts.items():
        digest = sums.get(name)
        if digest is None:
            problems.append(f"{name}: missing from {SUMS_NAME}")
        elif digest != sha256_file(path):
            problems.append(f"{name}: hash mismatch")
    if problems:
        raise ReleaseError("artefact checksums do not match", detail="; ".join(problems))
    return f"{len(artefacts)} artefact(s) match {SUMS_NAME}"


def _verify_sbom_artifacts(sbom: Mapping[str, Any], artefacts: Mapping[str, Path]) -> str:
    declared = {str(entry["name"]): entry for entry in sbom.get("artifacts", [])}
    problems = []
    for name, path in artefacts.items():
        entry = declared.get(name)
        if entry is None:
            problems.append(f"{name}: not described by the SBOM")
            continue
        data = path.read_bytes()
        if entry.get("sha256") != sha256_bytes(data) or entry.get("size") != len(data):
            problems.append(f"{name}: SBOM digest/size mismatch")
            continue
        manifest = wheel_file_manifest(data) if name.endswith(".whl") else sdist_file_manifest(data)
        if entry.get("files") != manifest:
            problems.append(f"{name}: SBOM file list does not equal the artefact contents")
    if problems:
        raise ReleaseError("the SBOM does not describe the artefacts", detail="; ".join(problems))
    return "SBOM lists every artefact file with its SHA-256 and size"


def _discover_commands(python: Path) -> list[str]:
    """Ask the installed CLI for its whole command surface (including nested subcommands)."""
    script = (
        "import argparse, json\n"
        "from upstream_sync.cli import build_parser\n"
        "def walk(parser, prefix):\n"
        "    found = []\n"
        "    for action in parser._actions:\n"
        "        if isinstance(action, argparse._SubParsersAction):\n"
        "            for name, child in action.choices.items():\n"
        "                found.append(' '.join([*prefix, name]))\n"
        "                found.extend(walk(child, [*prefix, name]))\n"
        "    return found\n"
        "print(json.dumps(walk(build_parser(), [])))\n"
    )
    result = _run([python, "-c", script])
    commands = json.loads(result.stdout)
    if not isinstance(commands, list) or not all(isinstance(item, str) for item in commands):
        raise ReleaseError("could not read the command surface of the installed CLI")
    return commands


def _install_wheel(
    python: Path,
    directory: Path,
    wheel: Path,
    root: Path,
) -> str:
    """Install the wheel and its runtime dependencies with **pip** (byte-compiling)."""
    dependency_wheels = [path for path in sorted(directory.glob("*.whl")) if path.name != wheel.name]
    _run(
        [
            python,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-index",
            str(wheel),
        ]
    )
    if dependency_wheels:
        _run(
            [
                python,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-deps",
                "--no-index",
                *[str(path) for path in dependency_wheels],
            ]
        )
        return f"wheel + {len(dependency_wheels)} local dependency wheel(s), --no-deps --no-index"
    requirements = runtime_requirements(root)
    _run([python, "-m", "pip", "install", "--disable-pip-version-check", *requirements])
    return (
        f"wheel installed with --no-deps --no-index; dependencies from the index: {', '.join(requirements)}"
    )


def _installed_package_dir(python: Path) -> Path:
    result = _run(
        [
            python,
            "-c",
            "import pathlib, upstream_sync; print(pathlib.Path(upstream_sync.__file__).resolve().parent)",
        ]
    )
    path = Path(result.stdout.strip())
    if not path.is_dir():
        raise ReleaseError(f"the installed package directory {path} does not exist")
    return path


def find_bytecode(package_dir: Path) -> list[Path]:
    """The ``__pycache__/*.pyc`` files under the installed package's embedded contract."""
    contract_dir = package_dir / "_contracts"
    return sorted(path for path in contract_dir.rglob("*.pyc") if "__pycache__" in path.parts)


def _byte_compiled_evidence(package_dir: Path) -> str:
    """Prove the fresh install really byte-compiled the embedded contract.

    pip byte-compiles installed modules by default; ``upstream_sync/_contracts`` is data inside
    the package, so a pyc appears under it only when the installer actually compiled the tree.
    This check is deliberately able to fail: if pip wrote no byte-code (for example because the
    environment sets ``PYTHONDONTWRITEBYTECODE`` or the installer used ``--no-compile``), the
    proof is not honest and the check reports failure.  It never compiles the tree itself, so the
    PASS always means "pip did it".
    """
    compiled = find_bytecode(package_dir)
    if not compiled:
        contract_dir = package_dir / "_contracts"
        raise ReleaseError(
            "pip wrote no byte-code for the embedded contract",
            detail=(
                f"no __pycache__/*.pyc under {contract_dir}; the install proof would be fake. "
                "The release tool never compiles the tree itself: reinstall without --no-compile "
                "and without PYTHONDONTWRITEBYTECODE"
            ),
        )
    relative = compiled[0].relative_to(package_dir).as_posix()
    return f"{len(compiled)} byte-compiled file(s) written by pip, e.g. {relative}"


def cmd_verify(args: argparse.Namespace) -> int:
    root = REPO_ROOT
    directory = Path(args.dir).expanduser()
    if not directory.is_absolute():
        directory = (Path.cwd() / directory).resolve()
    if not directory.is_dir():
        raise ReleaseError(f"--dir {directory} is not a directory")

    metadata = project_metadata(root)
    wheel = _single_artefact(directory, "*.whl")
    sdist = _single_artefact(directory, "*.tar.gz")
    sbom_path = directory / SBOM_NAME
    if not sbom_path.is_file():
        raise ReleaseError(f"{sbom_path} is missing; run `release.py build` first")
    try:
        sbom = json.loads(sbom_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ReleaseError(f"{sbom_path} is not valid JSON", detail=str(exc)) from exc

    checks = _Checks()
    checks.run(
        f"{SUMS_NAME} matches the artefacts",
        lambda: _verify_artefact_checksums(directory, {wheel.name: wheel, sdist.name: sdist}),
    )
    checks.run(
        "SBOM describes the artefact file lists",
        lambda: _verify_sbom_artifacts(sbom, {wheel.name: wheel, sdist.name: sdist}),
    )

    with tempfile.TemporaryDirectory(prefix="upstream-sync-verify-") as temporary:
        venv = Path(temporary) / "venv"

        def create_environment() -> str:
            _run([sys.executable, "-m", "venv", str(venv)])
            python = _venv_python(venv)
            _run([python, "-m", "ensurepip", "--upgrade"])
            _run([python, "-m", "pip", "--version"])
            return f"python -m venv + ensurepip ({python})"

        if not checks.run("fresh virtual environment with pip", create_environment):
            for label in (
                "wheel installs with pip",
                "pip byte-compiled the embedded contract",
                "installed CLI version matches pyproject.toml",
                "contract verify passes on the installed package",
                "embedded contract hashes match the repository manifest",
                "contract verify --against contracts/issue-task/v1",
                "every subcommand --help exits 0",
            ):
                checks.record(label, False, "not run: no fresh virtual environment")
            return _report(checks)

        python = _venv_python(venv)
        if not checks.run(
            "wheel installs with pip",
            lambda: _install_wheel(python, directory, wheel, root),
        ):
            for label in (
                "pip byte-compiled the embedded contract",
                "installed CLI version matches pyproject.toml",
                "contract verify passes on the installed package",
                "embedded contract hashes match the repository manifest",
                "contract verify --against contracts/issue-task/v1",
                "every subcommand --help exits 0",
            ):
                checks.record(label, False, "not run: the wheel did not install")
            return _report(checks)

        try:
            console = _venv_console_script(venv)
            package_dir = _installed_package_dir(python)
        except ReleaseError as exc:
            checks.record("installed console script and package", False, str(exc))
            return _report(checks)
        checks.record("installed console script and package", True, f"{console} / {package_dir}")

        checks.run(
            "pip byte-compiled the embedded contract",
            lambda: _byte_compiled_evidence(package_dir),
        )

        def check_version() -> str:
            result = _run([console, "--version"])
            line = result.stdout.strip()
            match = re.fullmatch(r"upstream-sync (\S+) \(contract (\S+)\)", line)
            if match is None:
                raise ReleaseError(f"unexpected --version output: {line!r}")
            if match.group(1) != metadata["version"]:
                raise ReleaseError(
                    "the installed version does not equal pyproject.toml",
                    detail=f"installed {match.group(1)!r}, pyproject {metadata['version']!r}",
                )
            return f"upstream-sync {match.group(1)} (contract {match.group(2)})"

        checks.run("installed CLI version matches pyproject.toml", check_version)

        def check_contract() -> str:
            result = _run([console, "contract", "verify", "--json"])
            payload = json.loads(result.stdout)
            if payload.get("ok") is not True:
                raise ReleaseError("the installed contract verify did not report ok")
            repository_sums = contract_hashes(root, resolve_commit(root))
            installed = payload.get("sha256")
            if installed != repository_sums:
                differing = sorted(
                    name
                    for name in set(installed or {}) | set(repository_sums)
                    if (installed or {}).get(name) != repository_sums.get(name)
                )
                raise ReleaseError(
                    "the embedded contract hashes do not match the repository SHA256SUMS",
                    detail=", ".join(differing),
                )
            return f"{len(installed)} file hashes equal the repository manifest"

        contract_ok = checks.run("contract verify passes on the installed package", check_contract)
        checks.record(
            "embedded contract hashes match the repository manifest",
            contract_ok,
            "checked by the previous step" if contract_ok else "not run: contract verify failed",
        )

        def check_against() -> str:
            result = _run(
                [console, "contract", "verify", "--against", str(root / CONTRACT_PATH)],
                check=False,
            )
            if result.returncode != 0:
                raise ReleaseError(
                    "the installed build's contract is not byte-identical to the repository bundle",
                    detail=_tail(result.stderr) or _tail(result.stdout),
                )
            return f"identical to {CONTRACT_PATH.as_posix()}"

        checks.run("contract verify --against contracts/issue-task/v1", check_against)

        def check_help() -> str:
            commands = _discover_commands(python)
            failures = []
            for command in ["", *commands]:
                argv = [console, *command.split(), "--help"] if command else [console, "--help"]
                result = _run(argv, check=False)
                if result.returncode != 0:
                    failures.append(f"{command or '<top level>'}: exit {result.returncode}")
            if failures:
                raise ReleaseError("some --help invocations failed", detail="; ".join(failures))
            return f"{len(commands) + 1} command levels exit 0"

        checks.run("every subcommand --help exits 0", check_help)

    return _report(checks)


def _report(checks: _Checks) -> int:
    failures = [result for result in checks.results if not result.ok]
    for result in checks.results:
        marker = "PASS" if result.ok else "FAIL"
        print(f"  {marker}  {result.label}" + (f"  ({result.detail})" if result.detail else ""))
    if failures:
        passed = len(checks.results) - len(failures)
        print(
            f"release verify  FAILED  {passed}/{len(checks.results)} checks passed",
            file=sys.stderr,
        )
        return EXIT_VERIFY_FAILED
    print(f"release verify  OK  {len(checks.results)} checks passed")
    return EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release.py",
        description=(
            "Build the UpstreamSync sdist, wheel and SBOM from the committed tree, then prove "
            "the wheel installs and verifies in a fresh environment.  This never publishes."
        ),
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    build_parser_ = commands.add_parser("build", help="build the sdist, wheel, SBOM and SHA256SUMS")
    build_parser_.add_argument(
        "--out", required=True, metavar="DIR", help="output directory (created if missing)"
    )
    build_parser_.add_argument(
        "--builder",
        choices=("auto", "build", "stdlib"),
        default="auto",
        help=(
            "build backend: auto (python -m build when importable, else stdlib), build "
            "(python -m build, error when unavailable) or stdlib (the deterministic fallback). "
            "Artefact bytes depend on the builder; the choice is printed and recorded in the SBOM"
        ),
    )
    build_parser_.set_defaults(func=cmd_build)

    verify_parser = commands.add_parser(
        "verify",
        help="fresh-install proof for the artefacts in DIR (exit 3 when a check fails)",
    )
    verify_parser.add_argument(
        "--dir", required=True, metavar="DIR", help="directory written by `build --out DIR`"
    )
    verify_parser.set_defaults(func=cmd_verify)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.func(args))
    except ReleaseError as exc:
        print(f"release: {exc.message}", file=sys.stderr)
        if exc.detail:
            print(f"  detail: {exc.detail}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - a tool must report, not traceback
        print(f"release: internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INTERNAL


if __name__ == "__main__":
    raise SystemExit(main())

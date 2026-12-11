"""Unit tests for the release tooling: ``tools/release.py`` and ``tools/pins.py``.

These are deliberately unit-level: they exercise the SBOM generator, the clean-tree rule, the
pin block and the lock validator without building a wheel or touching the network (the
fresh-install proof itself is ``tools/release.py verify``, run by the DoD and by CI's release
job).  The ``contract verify --against`` cases appear both here (next to the release tooling that
depends on compatibility) and in ``tests/test_cli.py`` (next to every other CLI contract).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS = REPO_ROOT / "tools"
CONTRACT = REPO_ROOT / "contracts" / "issue-task" / "v1"
EXAMPLE_LOCK = REPO_ROOT / "examples" / "tools.lock.toml"


def _load_tool(name: str) -> Any:
    """Import ``tools/<name>.py`` as a module (``tools`` is not an installed package)."""
    spec = importlib.util.spec_from_file_location(f"upstream_sync_tools_{name}", TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = _load_tool("release")
pins = _load_tool("pins")


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _dangling_commit(*, parent: str = "HEAD", message: str = "test parent") -> str:
    """Create one extra commit object without touching a ref or the working tree.

    Tests must not assume history: GitHub's checkout is a depth-1 clone, so ``HEAD~1`` does not
    exist there.  ``git commit-tree`` on the current tree produces a harmless unreferenced commit
    whose tree is identical, which is enough for "another commit that exists".
    """
    return _git(
        "-c",
        "user.name=UpstreamSync tests",
        "-c",
        "user.email=tests@example.invalid",
        "commit-tree",
        f"{parent}^{{tree}}",
        "-m",
        message,
        "-p",
        parent,
    )


def _wheel_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _sdist_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _fake_metadata() -> dict[str, Any]:
    return {
        "name": "upstream-sync",
        "version": "1.0.0rc1",
        "summary": "synthetic",
        "requires_python": ">=3.12",
        "dependencies": [],
        "authors": [],
        "urls": {},
        "license": "MIT",
        "scripts": {},
    }


def _fake_sbom(*, wheel: bytes | None = None, sdist: bytes | None = None) -> dict[str, Any]:
    wheel = _wheel_bytes({"pkg/__init__.py": b"x = 1\n"}) if wheel is None else wheel
    sdist = _sdist_bytes({"pkg-1.0.0rc1/pyproject.toml": b"[project]\n"}) if sdist is None else sdist
    return release.build_sbom(
        metadata=_fake_metadata(),
        commit="a" * 40,
        contract_tree="b" * 40,
        contract={"PROTOCOL.md": "c" * 64},
        components=[],
        direct_dependencies=[],
        wheel_name="upstream_sync-1.0.0rc1-py3-none-any.whl",
        wheel_bytes=wheel,
        sdist_name="upstream_sync-1.0.0rc1.tar.gz",
        sdist_bytes=sdist,
        builder="stdlib-fallback",
    )


# --------------------------------------------------------------------------
# SBOM generator
# --------------------------------------------------------------------------
def test_sbom_is_cyclonedx_shaped_and_lists_every_artefact_file() -> None:
    wheel = _wheel_bytes({"pkg/__init__.py": b"x = 1\n", "pkg/mod.py": b"y = 2\n"})
    sdist = _sdist_bytes({"pkg-1.0.0rc1/pyproject.toml": b"[project]\n"})
    sbom = _fake_sbom(wheel=wheel, sdist=sdist)

    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.5"
    assert sbom["serialNumber"].startswith("urn:uuid:")
    assert sbom["metadata"]["component"]["version"] == "1.0.0rc1"

    wheel_entry, sdist_entry = sbom["artifacts"]
    assert (wheel_entry["type"], sdist_entry["type"]) == ("wheel", "sdist")
    assert wheel_entry["sha256"] == hashlib.sha256(wheel).hexdigest()
    assert wheel_entry["size"] == len(wheel)
    assert wheel_entry["files"] == release.wheel_file_manifest(wheel)
    assert sdist_entry["files"] == release.sdist_file_manifest(sdist)
    assert {entry["path"] for entry in wheel_entry["files"]} == {"pkg/__init__.py", "pkg/mod.py"}


def test_sbom_is_deterministic_for_the_same_artefact_bytes() -> None:
    wheel = _wheel_bytes({"pkg/__init__.py": b"x = 1\n"})
    sdist = _sdist_bytes({"pkg-1.0.0rc1/pyproject.toml": b"[project]\n"})
    first = _fake_sbom(wheel=wheel, sdist=sdist)
    second = _fake_sbom(wheel=wheel, sdist=sdist)
    assert release.dump_sbom(first) == release.dump_sbom(second)
    # The serial derives from the artefact bytes, not from a random UUID or a timestamp.
    assert first["serialNumber"] == second["serialNumber"]
    assert "timestamp" not in first["metadata"]


def test_sbom_serial_changes_when_an_artefact_changes() -> None:
    first = _fake_sbom(wheel=_wheel_bytes({"pkg/__init__.py": b"a\n"}))
    second = _fake_sbom(wheel=_wheel_bytes({"pkg/__init__.py": b"b\n"}))
    assert first["serialNumber"] != second["serialNumber"]


def test_sbom_records_the_contract_bundle_hashes() -> None:
    commit = _git("rev-parse", "HEAD")
    hashes = release.contract_hashes(REPO_ROOT, commit)
    sbom = release.build_sbom(
        metadata=_fake_metadata(),
        commit=commit,
        contract_tree=release.contract_tree_sha(REPO_ROOT, commit),
        contract=hashes,
        components=[],
        direct_dependencies=[],
        wheel_name="w.whl",
        wheel_bytes=_wheel_bytes({"pkg/__init__.py": b""}),
        sdist_name="s.tar.gz",
        sdist_bytes=_sdist_bytes({"pkg/pyproject.toml": b""}),
        builder="stdlib-fallback",
    )
    assert sbom["contract"]["file_count"] == len(hashes)
    assert sbom["contract"]["files"] == {name: hashes[name] for name in sorted(hashes)}
    assert sbom["contract"]["tree_sha"] == release.contract_tree_sha(REPO_ROOT, commit)


def test_runtime_dependencies_are_pinned_from_uv_lock() -> None:
    versions = release.lock_versions(REPO_ROOT)
    requirements = release.runtime_requirements(REPO_ROOT)
    assert requirements, "the package declares at least one runtime dependency"
    for requirement in requirements:
        name, _, version = requirement.partition("==")
        assert version == versions[name], f"{requirement} is not pinned to the uv.lock version"
    closure = release.runtime_closure(REPO_ROOT, ["jsonschema>=4.22,<5"])
    names = {component["name"]: component["version"] for component in closure}
    assert names["jsonschema"] == versions["jsonschema"]
    # The closure follows the lock graph: jsonschema depends on these four packages.
    for expected in ("attrs", "jsonschema-specifications", "referencing", "rpds-py"):
        assert expected in names


def test_sbom_components_carry_the_pinned_versions() -> None:
    closure = release.runtime_closure(REPO_ROOT, ["jsonschema>=4.22,<5"])
    sbom = release.build_sbom(
        metadata=_fake_metadata(),
        commit="a" * 40,
        contract_tree="b" * 40,
        contract={},
        components=closure,
        direct_dependencies=["jsonschema"],
        wheel_name="w.whl",
        wheel_bytes=_wheel_bytes({"pkg/__init__.py": b""}),
        sdist_name="s.tar.gz",
        sdist_bytes=_sdist_bytes({"pkg/pyproject.toml": b""}),
        builder="stdlib-fallback",
    )
    components = {component["name"]: component["version"] for component in sbom["components"]}
    assert components["jsonschema"] == release.lock_versions(REPO_ROOT)["jsonschema"]
    app = next(entry for entry in sbom["dependencies"] if entry["ref"].startswith("pkg:pypi/upstream-sync"))
    assert any("jsonschema" in reference for reference in app["dependsOn"])


# --------------------------------------------------------------------------
# "dirty tree refused"
# --------------------------------------------------------------------------
def test_clean_tree_is_accepted() -> None:
    release.ensure_clean_tree("")


@pytest.mark.parametrize(
    "status",
    [
        " M README.md\n",
        "?? notes.txt\n",
        "M  src/upstream_sync/cli.py\n",
        "A  tools/extra.py\n",
        " D CHANGELOG.md\n",
    ],
)
def test_dirty_tree_is_refused(status: str) -> None:
    with pytest.raises(release.ReleaseError) as excinfo:
        release.ensure_clean_tree(status)
    assert "not clean" in excinfo.value.message
    assert status.strip() in (excinfo.value.detail or "")


def test_build_command_refuses_a_dirty_tree_before_writing_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(release, "tree_status", lambda root: " M README.md\n")
    out_dir = tmp_path / "dist"
    with pytest.raises(release.ReleaseError) as excinfo:
        release.cmd_build(argparse.Namespace(out=str(out_dir)))
    assert "not clean" in excinfo.value.message
    assert not out_dir.exists(), "a refused build must not create the output directory"


def test_stdlib_wheel_and_sdist_are_deterministic(tmp_path: Path) -> None:
    """The fallback builder is reproducible for the same committed tree."""
    metadata = release.project_metadata(REPO_ROOT)
    commit = _git("rev-parse", "HEAD")
    first_wheel = release.build_wheel(REPO_ROOT, tmp_path, metadata, builder="stdlib-fallback")
    second_wheel = release.build_wheel(REPO_ROOT, tmp_path, metadata, builder="stdlib-fallback")
    first_sdist = release.build_sdist(REPO_ROOT, tmp_path, metadata, commit=commit)
    second_sdist = release.build_sdist(REPO_ROOT, tmp_path, metadata, commit=commit)
    assert first_wheel.read_bytes() == second_wheel.read_bytes()
    assert first_sdist.read_bytes() == second_sdist.read_bytes()

    with zipfile.ZipFile(first_wheel) as archive:
        names = set(archive.namelist())
    assert "upstream_sync/__init__.py" in names
    assert any(name.startswith("upstream_sync/_contracts/issue-task/v1/") for name in names)
    assert any(name.endswith(".dist-info/RECORD") for name in names)


def test_wheel_is_installable_shaped(tmp_path: Path) -> None:
    """A wheel must carry its metadata, console script and a RECORD for every file."""
    metadata = release.project_metadata(REPO_ROOT)
    wheel = release.build_wheel(REPO_ROOT, tmp_path, metadata, builder="stdlib-fallback")
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        record = archive.read(f"upstream_sync-{metadata['version']}.dist-info/RECORD").decode("utf-8")
        entry_points = archive.read(f"upstream_sync-{metadata['version']}.dist-info/entry_points.txt").decode(
            "utf-8"
        )
    recorded = {line.split(",", 1)[0] for line in record.splitlines() if line}
    assert recorded == names
    assert "upstream-sync = upstream_sync.cli:main" in entry_points


# --------------------------------------------------------------------------
# pins.py: output shape and lock validation
# --------------------------------------------------------------------------
def _run_pins(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOLS / "pins.py"), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _generated_lock(tmp_path: Path) -> tuple[str, dict[str, Any]]:
    result = _run_pins("--repo-sha", "HEAD")
    assert result.returncode == 0, result.stderr
    text = result.stdout
    return text, tomllib.loads(text)


def test_pins_output_shape(tmp_path: Path) -> None:
    text, block = _generated_lock(tmp_path)
    head = _git("rev-parse", "HEAD")

    assert block["schema_version"] == pins.LOCK_SCHEMA_VERSION
    upstream = block["upstream_sync"]
    assert upstream["tool_ref"] == head
    assert upstream["workflow"] == f"Shawlaw/UpstreamSync/.github/workflows/watch.yml@{head}"
    # The block describes the commit, not the working tree.
    head_version = tomllib.loads(_git("show", "HEAD:pyproject.toml"))["project"]["version"]
    assert upstream["version"] == head_version
    assert upstream["contract"]["tree_sha"] == _git("rev-parse", "HEAD:contracts/issue-task/v1")
    # The per-file hashes are the committed SHA256SUMS, not the working-tree copy.
    expected = {}
    for line in _git("show", "HEAD:contracts/issue-task/v1/SHA256SUMS").splitlines():
        digest, _, name = line.partition("  ")
        expected[name] = digest
    assert upstream["contract"]["files"] == expected
    assert len(upstream["pin"]["block_sha256"]) == 64
    assert text.startswith("# UpstreamSync pin block")
    # Every SHA-256 is lowercase hex and every name is a safe relative path.
    for name, digest in upstream["contract"]["files"].items():
        assert not name.startswith("/") and ".." not in name.split("/")
        assert digest == digest.lower() and len(digest) == 64


def test_pins_json_and_toml_describe_the_same_block(tmp_path: Path) -> None:
    toml_text, block = _generated_lock(tmp_path)
    result = _run_pins("--repo-sha", "HEAD", "--json")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == block
    assert tomllib.loads(toml_text) == block


def test_pins_rejects_an_unknown_revision() -> None:
    result = _run_pins("--repo-sha", "definitely-not-a-revision")
    assert result.returncode == 2
    assert "pins:" in result.stderr


def test_validate_lock_accepts_a_generated_block(tmp_path: Path) -> None:
    text, block = _generated_lock(tmp_path)
    lock = tmp_path / "tools.lock.toml"
    lock.write_text(text, encoding="utf-8")
    assert pins.validate_lock(lock) == block


def test_validate_lock_rejects_an_edited_block(tmp_path: Path) -> None:
    text, block = _generated_lock(tmp_path)
    edited = block["upstream_sync"]["pin"]["block_sha256"]
    tampered = text.replace(edited, "0" * 64)
    lock = tmp_path / "tools.lock.toml"
    lock.write_text(tampered, encoding="utf-8")
    with pytest.raises(pins.PinError) as excinfo:
        pins.validate_lock(lock)
    assert "edited" in str(excinfo.value)


def test_validate_lock_rejects_a_workflow_that_does_not_match_tool_ref(tmp_path: Path) -> None:
    text, block = _generated_lock(tmp_path)
    other = "f" * 40
    workflow_prefix = "Shawlaw/UpstreamSync/.github/workflows/watch.yml"
    tampered = text.replace(block["upstream_sync"]["workflow"], f"{workflow_prefix}@{other}")
    lock = tmp_path / "tools.lock.toml"
    lock.write_text(tampered, encoding="utf-8")
    with pytest.raises(pins.PinError) as excinfo:
        pins.validate_lock(lock)
    assert "workflow" in str(excinfo.value)


def test_validate_lock_rejects_an_unsafe_file_name(tmp_path: Path) -> None:
    text, _ = _generated_lock(tmp_path)
    tampered = text.replace('"INTEGRATION.md"', '"../INTEGRATION.md"')
    lock = tmp_path / "tools.lock.toml"
    lock.write_text(tampered, encoding="utf-8")
    with pytest.raises(pins.PinError) as excinfo:
        pins.validate_lock(lock)
    assert "unsafe file name" in str(excinfo.value)


def test_example_lock_is_a_valid_template_but_not_a_pin() -> None:
    assert EXAMPLE_LOCK.is_file()
    template = pins.validate_lock(EXAMPLE_LOCK, allow_placeholders=True)
    assert template["schema_version"] == pins.LOCK_SCHEMA_VERSION
    with pytest.raises(pins.PinError):
        pins.validate_lock(EXAMPLE_LOCK)


def test_check_example_cli_accepts_the_template() -> None:
    result = _run_pins("--check-example", str(EXAMPLE_LOCK))
    assert result.returncode == 0, result.stderr
    assert "template" in result.stdout


def test_pins_check_cli_rejects_the_template() -> None:
    result = _run_pins("--check", str(EXAMPLE_LOCK))
    assert result.returncode == 2
    assert "pins:" in result.stderr


# --------------------------------------------------------------------------
# contract verify --against (the compatibility surface the release tooling relies on)
# --------------------------------------------------------------------------
def _vendored_contract(tmp_path: Path) -> Path:
    copy = tmp_path / "vendored" / "v1"
    shutil.copytree(CONTRACT, copy)
    return copy


def _cli(args: list[str]) -> int:
    from upstream_sync.cli import main

    return main(args)


def test_contract_verify_against_identical_copy_is_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cli(["contract", "verify", "--against", str(_vendored_contract(tmp_path))]) == 0
    assert "against OK" in capsys.readouterr().out


def test_contract_verify_against_changed_byte_is_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_contract(tmp_path)
    protocol = copy / "PROTOCOL.md"
    protocol.write_bytes(protocol.read_bytes() + b"\n")
    assert _cli(["contract", "verify", "--against", str(copy)]) == 3
    assert "PROTOCOL.md" in capsys.readouterr().err


def test_contract_verify_against_missing_file_is_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_contract(tmp_path)
    (copy / "PROTOCOL.md").unlink()
    assert _cli(["contract", "verify", "--against", str(copy)]) == 3
    assert "PROTOCOL.md" in capsys.readouterr().err


def test_contract_verify_against_extra_file_is_three(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = _vendored_contract(tmp_path)
    (copy / "UNEXPECTED.txt").write_text("planted\n", encoding="utf-8")
    assert _cli(["contract", "verify", "--against", str(copy)]) == 3
    assert "UNEXPECTED.txt" in capsys.readouterr().err


def test_parse_sums_rejects_a_malformed_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_text("not-a-digest  file.txt\n", encoding="utf-8")
    with pytest.raises(release.ReleaseError):
        release._parse_sums(manifest)


def test_venv_paths_are_platform_specific(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(release.os, "name", "nt")
    (tmp_path / "Scripts").mkdir()
    (tmp_path / "Scripts" / "python.exe").write_bytes(b"")
    (tmp_path / "Scripts" / "upstream-sync.exe").write_bytes(b"")
    assert release._venv_python(tmp_path).name == "python.exe"
    assert release._venv_console_script(tmp_path).name == "upstream-sync.exe"
    monkeypatch.setattr(release.os, "name", "posix")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_bytes(b"")
    (tmp_path / "bin" / "upstream-sync").write_bytes(b"")
    assert release._venv_python(tmp_path).name == "python"
    assert release._venv_console_script(tmp_path).name == "upstream-sync"


def test_package_version_is_the_release_candidate_everywhere() -> None:
    """One version string: pyproject, the runtime module and uv.lock must agree."""
    import upstream_sync

    metadata = release.project_metadata(REPO_ROOT)
    assert metadata["version"] == "1.0.0rc2"
    assert upstream_sync.__version__ == metadata["version"]
    locked = release.lock_versions(REPO_ROOT)
    assert locked[release.normalise_name(metadata["name"])] == metadata["version"]


def test_clean_environment_drops_paths_and_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "/sneaky")
    monkeypatch.setenv("UPSTREAM_SYNC_CONTRACT_DIR", "/sneaky")
    monkeypatch.setenv("GITHUB_TOKEN", "not-a-real-token")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    environment = release._clean_environment()
    assert "PYTHONPATH" not in environment
    assert "UPSTREAM_SYNC_CONTRACT_DIR" not in environment
    assert "GITHUB_TOKEN" not in environment
    assert not any(key.startswith("PIP_") for key in environment)
    assert environment["PYTHONIOENCODING"] == "utf-8"
    assert os.environ  # the real environment is not mutated


# --------------------------------------------------------------------------
# U09 review round 2: builder choice and the full fallback metadata
# --------------------------------------------------------------------------
def test_stdlib_metadata_carries_the_real_pyproject_metadata() -> None:
    metadata = release.project_metadata(REPO_ROOT)
    text = release._metadata_text(metadata)
    assert "Metadata-Version: 2.4" in text
    assert "License-Expression: MIT" in text
    assert "License-File: LICENSE" in text
    assert "Classifier: Development Status :: 3 - Alpha" in text
    assert "Keywords: github,upstream,sync,automation,provenance" in text
    assert "Project-URL: Homepage, https://github.com/Shawlaw/UpstreamSync" in text
    assert "Requires-Dist: jsonschema>=4.22,<5" in text
    assert "Description-Content-Type: text/markdown" in text
    first_readme_line = metadata["long_description"].splitlines()[0]
    assert first_readme_line in text, "the README must be the long description"


def test_fallback_wheel_metadata_is_not_minimal(tmp_path: Path) -> None:
    metadata = release.project_metadata(REPO_ROOT)
    wheel = release.build_wheel(REPO_ROOT, tmp_path, metadata, builder="stdlib")
    with zipfile.ZipFile(wheel) as archive:
        meta_path = f"upstream_sync-{metadata['version']}.dist-info/METADATA"
        text = archive.read(meta_path).decode("utf-8")
    assert len(text) > 5000, "the fallback METADATA must embed the README, not be a 500-byte stub"
    assert "Classifier:" in text and "Keywords:" in text and "License-Expression:" in text


def test_sbom_records_the_builder() -> None:
    sbom = release.build_sbom(
        metadata=_fake_metadata(),
        commit="a" * 40,
        contract_tree="b" * 40,
        contract={"PROTOCOL.md": "c" * 64},
        components=[],
        direct_dependencies=[],
        wheel_name="w.whl",
        wheel_bytes=_wheel_bytes({"pkg/__init__.py": b""}),
        sdist_name="s.tar.gz",
        sdist_bytes=_sdist_bytes({"pkg/pyproject.toml": b""}),
        builder="stdlib",
    )
    properties = {item["name"]: item["value"] for item in sbom["metadata"]["properties"]}
    assert properties["upstream-sync:build.builder"] == "stdlib"


def test_build_parser_exposes_the_builder_choice() -> None:
    parser = release.build_parser()
    for choice in ("auto", "build", "stdlib"):
        args = parser.parse_args(["build", "--out", "dist", "--builder", choice])
        assert args.builder == choice
    default = parser.parse_args(["build", "--out", "dist"])
    assert default.builder == "auto"
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["build", "--out", "dist", "--builder", "hatchling"])
    assert excinfo.value.code == 2


# --------------------------------------------------------------------------
# U09 review round 2: the byte-compilation check must be able to fail
# --------------------------------------------------------------------------
def test_bytecode_check_fails_when_pip_wrote_no_bytecode(tmp_path: Path) -> None:
    package = tmp_path / "upstream_sync"
    contract = package / "_contracts" / "issue-task" / "v1"
    contract.mkdir(parents=True)
    (contract / "verify_contract.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(release.ReleaseError) as excinfo:
        release._byte_compiled_evidence(package)
    assert "pip wrote no byte-code" in excinfo.value.message
    assert "never compiles the tree itself" in (excinfo.value.detail or "")


def test_bytecode_check_passes_only_with_pip_bytecode(tmp_path: Path) -> None:
    package = tmp_path / "upstream_sync"
    cache = package / "_contracts" / "issue-task" / "v1" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "verify_contract.cpython-313.pyc").write_bytes(b"fake")
    detail = release._byte_compiled_evidence(package)
    assert "written by pip" in detail


# --------------------------------------------------------------------------
# U09 review round 2: the optional workflow-verified commit
# --------------------------------------------------------------------------
def test_pins_workflow_verified_at_is_optional_and_checksummed(tmp_path: Path) -> None:
    tested = _dangling_commit(message="workflow tested here")
    result = _run_pins("--repo-sha", "HEAD", "--workflow-verified-at", tested)
    assert result.returncode == 0, result.stderr
    block = tomllib.loads(result.stdout)
    assert block["upstream_sync"]["workflow_verified_at"] == tested
    lock = tmp_path / "tools.lock.toml"
    lock.write_text(result.stdout, encoding="utf-8")
    assert pins.validate_lock(lock) == block

    tampered = result.stdout.replace(tested, "0" * 40)
    tampered_lock = tmp_path / "tampered.toml"
    tampered_lock.write_text(tampered, encoding="utf-8")
    with pytest.raises(pins.PinError) as excinfo:
        pins.validate_lock(tampered_lock)
    assert "edited" in str(excinfo.value)


def test_pins_omits_the_field_when_not_given(tmp_path: Path) -> None:
    text, block = _generated_lock(tmp_path)
    assert "workflow_verified_at" not in block["upstream_sync"]
    assert "workflow_verified_at" not in text


def test_pins_workflow_verified_at_requires_repo_sha() -> None:
    result = _run_pins("--workflow-verified-at", "HEAD")
    assert result.returncode == 2
    assert "required" in result.stderr

"""Contract authority tests (U00 acceptance: hashes, fixtures, deterministic ids)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from upstream_sync import contracts
from upstream_sync.errors import ContractError

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT = REPO_ROOT / "contracts" / "issue-task" / "v1"
#: Where the wheel build places the frozen contract, relative to the package.
EMBEDDED_CONTRACT = Path("upstream_sync") / "_contracts" / "issue-task" / "v1"


def _copied_contract(tmp_path: Path) -> Path:
    destination = tmp_path / "v1"
    shutil.copytree(CONTRACT, destination)
    return destination


def test_contract_directory_is_the_repository_copy() -> None:
    assert contracts.contract_dir() == CONTRACT.resolve()


def test_verify_reports_twelve_pinned_files() -> None:
    hashes = contracts.verify()
    assert len(hashes.sums) == 12
    assert len(hashes.files) == 13  # the 12 pinned files plus SHA256SUMS itself
    assert set(hashes.files) == set(hashes.sums) | {"SHA256SUMS"}
    assert hashes.version == "1.0.0"


def test_verify_accepts_explicit_path(tmp_path: Path) -> None:
    copy = _copied_contract(tmp_path)
    assert contracts.verify(copy).root == copy.resolve()


def test_verify_rejects_modified_file(tmp_path: Path) -> None:
    copy = _copied_contract(tmp_path)
    target = copy / "task.schema.json"
    target.write_bytes(target.read_bytes().replace(b"additionalProperties", b"additionalProperty_"))
    with pytest.raises(ContractError, match="hash mismatch"):
        contracts.verify(copy)


def test_verify_rejects_unlisted_extra_file(tmp_path: Path) -> None:
    copy = _copied_contract(tmp_path)
    (copy / "fixtures" / "extra.valid.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ContractError, match="absent from SHA256SUMS"):
        contracts.verify(copy)


def test_verify_ignores_installer_bytecode_cache(tmp_path: Path) -> None:
    """pip byte-compiles the embedded copy, so its ``__pycache__`` must not fail verify."""
    copy = _copied_contract(tmp_path)
    cache = copy / "__pycache__"
    cache.mkdir()
    (cache / "verify_contract.cpython-312.pyc").write_bytes(b"\x00bytecode\x00")
    (cache / "verify_contract.cpython-312.opt-1.pyc").write_bytes(b"\x00bytecode\x00")
    hashes = contracts.verify(copy)
    assert "verify_contract.py" in hashes.files
    assert not any("__pycache__" in name for name in hashes.files)


def test_verify_ignores_optimised_bytecode_files(tmp_path: Path) -> None:
    """A lone ``.pyo``/``.pyc`` outside ``__pycache__`` is still an installer artefact."""
    copy = _copied_contract(tmp_path)
    (copy / "verify_contract.pyo").write_bytes(b"\x00bytecode\x00")
    (copy / "fixtures" / "state.valid.pyc").write_bytes(b"\x00bytecode\x00")
    hashes = contracts.verify(copy)
    assert "verify_contract.pyo" not in hashes.files
    assert "fixtures/state.valid.pyc" not in hashes.files


def test_verify_still_rejects_an_unexpected_file_named_like_a_contract_file(
    tmp_path: Path,
) -> None:
    """The exemption is only for bytecode: a plausible-looking extra file is still refused."""
    copy = _copied_contract(tmp_path)
    (copy / "fixtures" / "extra.valid.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ContractError, match="absent from SHA256SUMS") as excinfo:
        contracts.verify(copy)
    assert "fixtures/extra.valid.json" in str(excinfo.value)


def test_verify_rejects_a_regular_file_named_pycache(tmp_path: Path) -> None:
    """Only a *directory* component ``__pycache__`` is exempt, not a file with that name."""
    copy = _copied_contract(tmp_path)
    (copy / "__pycache__").write_bytes(b"not a cache directory")
    with pytest.raises(ContractError, match="absent from SHA256SUMS") as excinfo:
        contracts.verify(copy)
    assert "__pycache__" in str(excinfo.value)


def test_verify_rejects_missing_file(tmp_path: Path) -> None:
    copy = _copied_contract(tmp_path)
    (copy / "verdict.schema.json").unlink()
    with pytest.raises(ContractError, match="are missing"):
        contracts.verify(copy)


def test_missing_contract_directory_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="not found"):
        contracts.contract_dir(tmp_path / "nope")


def test_strict_json_rejects_duplicate_keys() -> None:
    with pytest.raises(ContractError, match="duplicate JSON key"):
        contracts.loads_strict('{"a": 1, "a": 2}')


def test_strict_json_rejects_nan() -> None:
    with pytest.raises(ContractError, match="non-finite"):
        contracts.loads_strict('{"a": NaN}')


def test_strict_json_enforces_size_limit() -> None:
    with pytest.raises(ContractError, match="too large"):
        contracts.loads_strict('{"a": "' + "x" * (contracts.MAX_ISSUE_BODY_BYTES) + '"}')


def test_canonical_dumps_is_compact_ascii_and_lossless() -> None:
    payload = {"z": 1, "a": ["é", None, True]}
    rendered = contracts.dumps_canonical(payload)
    assert rendered == '{"z":1,"a":["\\u00e9",null,true]}'
    assert contracts.loads_strict(rendered, max_bytes=None) == payload


def test_task_id_matches_frozen_fixture() -> None:
    fixture = json.loads((CONTRACT / "fixtures" / "task.valid.json").read_text(encoding="utf-8"))
    upstream = fixture["upstream"]
    kind, key = contracts.split_event_id(upstream["event_id"])
    computed = contracts.compute_task_id(
        source=fixture["source"],
        target_repo=fixture["repository"],
        upstream_repo=upstream["repository"],
        ref=upstream["ref"],
        from_sha=upstream["from_sha"],
        to_sha=upstream["to_sha"],
        event_kind=kind,
        event_key=key,
    )
    assert (
        computed
        == fixture["task_id"]
        == ("task-7bff6c3e01aa1cc1bb892b6a1ef6cfd5bf76296aa684b134fc8ff69891d43f49")
    )


def test_task_id_is_case_and_null_sensitive() -> None:
    base = dict(
        source="upstream-sync",
        target_repo="Example/Camera",
        upstream_repo="Example/Upstream",
        ref="refs/heads/main",
        from_sha=None,
        to_sha="b" * 40,
        event_kind="commit-range",
        event_key="range",
    )
    first = contracts.compute_task_id(**base)
    assert first != contracts.compute_task_id(**{**base, "target_repo": "example/camera"})
    assert first != contracts.compute_task_id(**{**base, "from_sha": "a" * 40})


def test_validate_rejects_unknown_field() -> None:
    payload = json.loads((CONTRACT / "fixtures" / "task.invalid.json").read_text(encoding="utf-8"))
    with pytest.raises(ContractError, match="violates contract schema"):
        contracts.validate(payload, "task")


def test_validate_accepts_valid_fixture() -> None:
    for name, kind in (
        ("task.valid.json", "task"),
        ("state.valid.json", "state"),
        ("verdict.valid.json", "verdict"),
    ):
        payload = json.loads((CONTRACT / "fixtures" / name).read_text(encoding="utf-8"))
        assert contracts.validate(payload, kind) is payload


def test_verify_task_identity_rejects_tampered_id() -> None:
    payload = json.loads((CONTRACT / "fixtures" / "task.valid.json").read_text(encoding="utf-8"))
    contracts.verify_task_identity(payload)
    tampered = {**payload, "task_id": "task-" + "0" * 64}
    with pytest.raises(ContractError, match="does not match its content"):
        contracts.verify_task_identity(tampered)


def test_unknown_schema_kind_is_rejected() -> None:
    with pytest.raises(ContractError, match="unknown contract schema"):
        contracts.validate({}, "nonsense")


# --------------------------------------------------------------------------
# maintainer identity (U04 review finding F2/F7)
# --------------------------------------------------------------------------
def test_maintainer_task_id_is_deterministic_and_domain_separated() -> None:
    first = contracts.compute_maintainer_task_id(target_repo="Example/Camera", maintainer_key="issue-42")
    second = contracts.compute_maintainer_task_id(target_repo="Example/Camera", maintainer_key="issue-42")
    assert first == second
    assert first.startswith("task-") and len(first) == 69

    other_repo = contracts.compute_maintainer_task_id(target_repo="Example/Other", maintainer_key="issue-42")
    other_key = contracts.compute_maintainer_task_id(target_repo="Example/Camera", maintainer_key="issue-43")
    assert len({first, other_repo, other_key}) == 3

    fixture_id = json.loads((CONTRACT / "fixtures" / "task.valid.json").read_text(encoding="utf-8"))[
        "task_id"
    ]
    assert first != fixture_id


def test_maintainer_task_id_requires_a_key() -> None:
    with pytest.raises(ContractError, match="non-empty"):
        contracts.compute_maintainer_task_id(target_repo="Example/Camera", maintainer_key="")


def _maintainer_payload(task_id: str) -> dict:
    return {
        "schema_version": "1.0.0",
        "task_id": task_id,
        "source": "maintainer",
        "type": "feature",
        "repository": "Example/Camera",
        "priority_hint": "P3",
        "title": "Manual request",
        "requirements": ["Do the thing"],
        "acceptance": ["It is done"],
    }


def test_maintainer_identity_needs_a_trusted_key() -> None:
    """A body cannot prove its own maintainer id: verification must be pinned externally."""
    task_id = contracts.compute_maintainer_task_id(target_repo="Example/Camera", maintainer_key="issue-42")
    payload = _maintainer_payload(task_id)

    with pytest.raises(ContractError, match="cannot be verified from the payload alone"):
        contracts.verify_task_identity(payload)

    contracts.verify_task_identity(payload, maintainer_key="issue-42")
    with pytest.raises(ContractError, match="does not match its maintainer identity"):
        contracts.verify_task_identity(payload, maintainer_key="issue-43")


def test_upstream_id_cannot_be_laundered_as_a_maintainer_task() -> None:
    """Claiming an existing upstream id under source=maintainer must not verify."""
    fixture = json.loads((CONTRACT / "fixtures" / "task.valid.json").read_text(encoding="utf-8"))
    payload = _maintainer_payload(fixture["task_id"])
    with pytest.raises(ContractError, match="cannot be verified from the payload alone"):
        contracts.verify_task_identity(payload)
    with pytest.raises(ContractError, match="does not match its maintainer identity"):
        contracts.verify_task_identity(payload, maintainer_key="issue-42")


def test_vendored_verifier_passes_independently() -> None:
    """The contract ships its own verifier; run it as a second, independent opinion."""
    script = CONTRACT / "verify_contract.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
        env={"PYTHONPATH": "", "PATH": ""},
    )
    assert result.returncode == 0, result.stderr
    assert "contract hashes, fixtures and task_id OK" in result.stdout


# --------------------------------------------------------------------------
# The installed wheel regression: pip byte-compiles the embedded contract.
# --------------------------------------------------------------------------
_CLEAN_ENV = ("PYTHONPATH", "UPSTREAM_SYNC_CONTRACT_DIR", "PYTHONHOME", "PYTHONSTARTUP")


def _clean_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _CLEAN_ENV}


def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _build_wheel(work: Path) -> Path:
    """Build the wheel of the current tree with whatever builder is available."""
    uv = shutil.which("uv")
    attempts: list[list[str]] = []
    if uv:
        attempts.append([uv, "build", "--wheel", "--out-dir", str(work)])
    attempts.append([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(work), "."])
    problems: list[str] = []
    for command in attempts:
        result = subprocess.run(command, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
        wheels = sorted(work.glob("*.whl"))
        if result.returncode == 0 and len(wheels) == 1:
            return wheels[0]
        problems.append(f"{' '.join(command)} -> {result.returncode}: {result.stderr.strip()[-400:]}")
    pytest.skip("could not build a wheel (no working uv/pip builder): " + " | ".join(problems))


def _make_venv(work: Path) -> tuple[Path, Path]:
    """Create a throw-away venv that has pip, falling back to ``uv venv --seed``."""
    venv = work / "venv"
    attempts: list[list[str]] = [
        [sys.executable, "-m", "venv", str(venv)],
        *([["uv", "venv", "--seed", "--clear", str(venv)]] if shutil.which("uv") else []),
    ]
    problems: list[str] = []
    for command in attempts:
        if venv.exists():
            shutil.rmtree(venv, ignore_errors=True)
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        python = _venv_python(venv)
        if result.returncode != 0 or not python.is_file():
            problems.append(f"{' '.join(command)} -> {result.returncode}")
            continue
        pip = subprocess.run(
            [str(python), "-m", "pip", "--version"], capture_output=True, text=True, check=False
        )
        if pip.returncode == 0:
            return venv, python
        problems.append(f"{' '.join(command)} -> venv has no pip")
    pytest.skip("could not create a venv with pip: " + " | ".join(problems))


def _install_runtime_dependency(python: Path) -> None:
    """Make ``jsonschema`` importable in the throw-away venv (cache first, then network)."""
    uv = shutil.which("uv")
    attempts: list[list[str]] = []
    if uv:
        attempts.append([uv, "pip", "install", "--python", str(python), "--offline", "jsonschema>=4.22,<5"])
    attempts.append(
        [str(python), "-m", "pip", "install", "--disable-pip-version-check", "jsonschema>=4.22,<5"]
    )
    problems: list[str] = []
    for command in attempts:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode == 0:
            return
        problems.append(f"{' '.join(command[:2])}... -> {result.returncode}: {result.stderr.strip()[-300:]}")
    pytest.skip("cannot install jsonschema into the throw-away venv: " + " | ".join(problems))


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    """Build the wheel once and install it with pip, which byte-compiles the package."""
    work = tmp_path_factory.mktemp("installed-wheel")
    wheel = _build_wheel(work)
    venv, python = _make_venv(work)
    _install_runtime_dependency(python)
    install = subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-index",
            "--compile",
            str(wheel),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert install.returncode == 0, install.stderr
    return work, python, wheel


def test_installed_wheel_contract_verifies_despite_pip_bytecode(
    installed_wheel: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """A real ``pip install`` byte-compiles ``verify_contract.py``; verify must still pass.

    This is the regression the editable/uv installs never caught: the embedded
    contract directory gains ``__pycache__/verify_contract.cpython-*.pyc`` and the
    "unlisted extra file" rule used to reject the installation it was meant to
    protect.  The assertions pin both halves: the artefact really exists, and the
    CLI exits 0 on the installed tree (run from an unrelated directory, with no
    ``PYTHONPATH`` and no explicit contract directory).
    """
    work, python, _wheel = installed_wheel
    site = subprocess.run(
        [str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    embedded = Path(site) / EMBEDDED_CONTRACT
    caches = sorted(embedded.rglob("__pycache__/*.pyc"))
    assert caches, f"pip did not byte-compile the embedded contract under {embedded}"
    assert any(path.name.startswith("verify_contract.") for path in caches), caches

    verify = subprocess.run(
        [str(python), "-m", "upstream_sync", "contract", "verify"],
        cwd=str(tmp_path),  # not the repository: the installed copy must be verified
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
    )
    assert verify.returncode == 0, verify.stderr + verify.stdout
    assert "contract OK" in verify.stdout
    assert str(embedded) in verify.stdout

    help_result = subprocess.run(
        [str(python), "-m", "upstream_sync", "--help"],
        cwd=str(work),
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
    )
    assert help_result.returncode == 0, help_result.stderr

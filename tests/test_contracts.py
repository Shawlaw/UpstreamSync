"""Contract authority tests (U00 acceptance: hashes, fixtures, deterministic ids)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from upstream_sync import contracts
from upstream_sync.errors import ContractError

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT = REPO_ROOT / "contracts" / "issue-task" / "v1"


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

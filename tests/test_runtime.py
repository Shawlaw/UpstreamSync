"""Tests for the shared client/ledger factories (``runtime.py``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync import github, runtime
from upstream_sync.config import Config, UpstreamConfig, WatchConfig
from upstream_sync.errors import ConfigError
from upstream_sync.github.api import GitHubClient
from upstream_sync.ledger import LocalLedger, RemoteLedger
from upstream_sync.ledger.records import validate_owner

TARGET = "Example/Consumer"
UPSTREAM = "Example/Upstream"


def _config(*, state_mode: str = "local", config_path: Path | None = None) -> Config:
    return Config(
        schema_version="1.0.0",
        repository=TARGET,
        scan_owner="local",
        execution_owner="disabled",
        priority="P2",
        state_mode=state_mode,
        watch=WatchConfig(interval_hours=6),
        upstreams=(
            UpstreamConfig(
                id="up",
                repository=UPSTREAM,
                ref="default",
                track=("commits",),
                baseline="head",
            ),
        ),
        config_path=config_path,
    )


def test_runtime_build_client_hides_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token = "runtime-test-token-value"
    client = runtime.build_client(token)
    assert isinstance(client, GitHubClient)
    assert client.has_token is True
    assert token not in repr(client)
    assert token not in str(client)


def test_runtime_build_client_without_token_resolves_anonymously(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(github.api, "resolve_token", lambda: None)
    client = runtime.build_client()
    assert client.has_token is False


def test_runtime_default_local_state_path_uses_the_config_directory(tmp_path: Path) -> None:
    config_path = tmp_path / "project" / "upstream-sync.toml"
    config = _config(config_path=config_path)
    expected = tmp_path / "project" / ".upstream-sync" / "ledger.sqlite"
    assert runtime.default_local_state_path(config) == expected


def test_runtime_default_local_state_path_without_a_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert runtime.default_local_state_path(_config()) == tmp_path / ".upstream-sync" / "ledger.sqlite"


def test_runtime_open_ledger_local_creates_and_reopens_the_store(tmp_path: Path) -> None:
    config = _config()
    state_path = tmp_path / "state" / "ledger.sqlite"
    ledger = runtime.open_ledger(config, state_path=state_path)
    try:
        assert isinstance(ledger, LocalLedger)
        assert ledger.path == state_path
        assert state_path.exists()
    finally:
        ledger.close()
    reopened = runtime.open_ledger(config, state_path=state_path)
    try:
        assert reopened.path == state_path
    finally:
        reopened.close()


def test_runtime_open_ledger_local_uses_the_default_path(tmp_path: Path) -> None:
    config = _config(config_path=tmp_path / "upstream-sync.toml")
    ledger = runtime.open_ledger(config)
    try:
        assert isinstance(ledger, LocalLedger)
        assert ledger.path == tmp_path / ".upstream-sync" / "ledger.sqlite"
    finally:
        ledger.close()


def test_runtime_open_ledger_remote_reads_without_writing(tmp_path: Path) -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    client = GitHubClient("runtime-test-token", transport=FakeTransport(fake), max_attempts=1)
    ledger = runtime.open_ledger(_config(state_mode="remote"), client=client)
    try:
        assert isinstance(ledger, RemoteLedger)
        assert ledger.state_repo == TARGET
        assert ledger.get_cursor(UPSTREAM, "refs/heads/main", "commits") is None
    finally:
        ledger.close()
    # The absent document is disambiguated from "repository not visible" by one
    # extra repository read; both requests are reads.
    assert [request.method for request in fake.requests] == ["GET", "GET"]
    assert not any(request.method == "PUT" for request in fake.requests)


def test_runtime_open_ledger_remote_builds_an_anonymous_client_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: dict[str, Any] = {}

    def fake_build(token: str | None = None) -> GitHubClient:
        built["token"] = token
        return GitHubClient("runtime-test-token")

    monkeypatch.setattr(runtime, "build_client", fake_build)
    ledger = runtime.open_ledger(_config(state_mode="remote"))
    try:
        assert isinstance(ledger, RemoteLedger)
        assert built == {"token": None}
    finally:
        ledger.close()


def test_runtime_open_ledger_rejects_a_non_config() -> None:
    with pytest.raises(ConfigError):
        runtime.open_ledger("not-a-config")  # type: ignore[arg-type]


def test_runtime_in_github_actions_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert runtime.in_github_actions() is False
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert runtime.in_github_actions() is True
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert runtime.in_github_actions() is False


def test_runtime_remote_ledger_has_no_lease_reclaimer_by_default() -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    client = GitHubClient("runtime-test-token", transport=FakeTransport(fake), max_attempts=1)
    ledger = runtime.open_ledger(_config(state_mode="remote"), client=client)
    try:
        # The private attribute is the only way to observe the documented decision:
        # expiry-only takeover until the workflow supplies a reclaimer.
        assert ledger._lease_reclaimer is None  # noqa: SLF001 - decision under test
    finally:
        ledger.close()


def test_default_owner_is_accepted_by_the_ledger() -> None:
    from upstream_sync.scan import _default_owner

    assert validate_owner(_default_owner()) == _default_owner()

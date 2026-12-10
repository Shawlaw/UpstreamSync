"""Tests for the shared client/ledger factories (``runtime.py``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.fake_github import FakeGitHub, FakeTransport

from upstream_sync import github, runtime
from upstream_sync.config import Config, UpstreamConfig, WatchConfig
from upstream_sync.errors import AuthError, ConfigError
from upstream_sync.github.api import STATE_REF, GitHubClient
from upstream_sync.ledger import Cursor, LocalLedger, RemoteLedger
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
    # extra repository read, and from "cannot read contents" by the contents-root
    # readability probe; all three requests are reads.
    assert [request.method for request in fake.requests] == ["GET", "GET", "GET"]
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


def test_runtime_open_ledger_read_only_returns_none_without_a_local_file(tmp_path: Path) -> None:
    config = _config()
    state_path = tmp_path / "state" / "ledger.sqlite"
    ledger = runtime.open_ledger(config, state_path=state_path, read_only=True)
    assert ledger is None, "an absent local ledger is simply 'no state'"
    assert not state_path.exists()
    assert not state_path.parent.exists()


def test_runtime_open_ledger_read_only_reads_an_existing_store(tmp_path: Path) -> None:
    config = _config()
    state_path = tmp_path / "state" / "ledger.sqlite"
    writer = runtime.open_ledger(config, state_path=state_path)
    assert isinstance(writer, LocalLedger)
    try:
        writer.put_cursor(
            UPSTREAM,
            "refs/heads/main",
            "commits",
            Cursor.design(UPSTREAM, "refs/heads/main", "commits", sha="a" * 40, position=0),
        )
    finally:
        writer.close()
    before = {path.name for path in state_path.parent.iterdir()}
    reader = runtime.open_ledger(config, state_path=state_path, read_only=True)
    assert isinstance(reader, LocalLedger)
    try:
        assert reader.read_only is True
        cursor = reader.get_cursor(UPSTREAM, "refs/heads/main", "commits")
        assert cursor is not None and cursor.sha == "a" * 40
    finally:
        reader.close()
    assert {path.name for path in state_path.parent.iterdir()} == before


def test_runtime_open_ledger_read_only_remote_is_a_read_only_backend() -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    client = GitHubClient("runtime-test-token", transport=FakeTransport(fake), max_attempts=1)
    ledger = runtime.open_ledger(_config(state_mode="remote"), client=client, read_only=True)
    try:
        assert isinstance(ledger, RemoteLedger)
        assert ledger.get_cursor(UPSTREAM, "refs/heads/main", "commits") is None
    finally:
        ledger.close()
    # No state document is created and nothing but GETs was sent.
    assert STATE_REF not in fake.repo(TARGET).files
    assert [request.method for request in fake.requests] == ["GET", "GET", "GET"]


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


# --------------------------------------------------------------------------
# dedicated state token for the remote ledger (UPSTREAM_SYNC_STATE_TOKEN)
# --------------------------------------------------------------------------
NORMAL_TOKEN = "runtime-normal-client-token"
STATE_TOKEN = "runtime-state-ledger-token"


def _auth(request: Any) -> str | None:
    return request.header("Authorization")


def _fake_factory(fake: FakeGitHub, built: list[str | None]) -> Any:
    """A patched ``build_client`` that always talks to the in-memory fake."""

    def factory(token: str | None = None) -> GitHubClient:
        built.append(token)
        return GitHubClient(token, transport=FakeTransport(fake), sleep=lambda _delay: None, max_attempts=1)

    return factory


def _remote_config() -> Config:
    return _config(state_mode="remote")


def _normal_client(fake: FakeGitHub) -> GitHubClient:
    return GitHubClient(
        NORMAL_TOKEN, transport=FakeTransport(fake), sleep=lambda _delay: None, max_attempts=1
    )


def test_runtime_open_ledger_remote_uses_the_state_token_for_ledger_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    built: list[str | None] = []
    monkeypatch.setenv(runtime.STATE_TOKEN_ENV, STATE_TOKEN)
    monkeypatch.setattr(runtime, "build_client", _fake_factory(fake, built))
    normal = _normal_client(fake)

    ledger = runtime.open_ledger(_remote_config(), client=normal)
    try:
        assert isinstance(ledger, RemoteLedger)
        assert ledger.get_cursor(UPSTREAM, "refs/heads/main", "commits") is None
        ledger.put_cursor(
            UPSTREAM,
            "refs/heads/main",
            "commits",
            Cursor.design(UPSTREAM, "refs/heads/main", "commits", sha="a" * 40, position=0),
        )
    finally:
        ledger.close()

    assert built == [STATE_TOKEN], "the ledger must get its own client with the state token"
    assert fake.requests
    assert all(_auth(request) == f"Bearer {STATE_TOKEN}" for request in fake.requests)
    assert all(_auth(request) != f"Bearer {NORMAL_TOKEN}" for request in fake.requests)


def test_runtime_open_ledger_remote_without_the_state_token_uses_the_normal_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    built: list[str | None] = []
    monkeypatch.delenv(runtime.STATE_TOKEN_ENV, raising=False)
    monkeypatch.setattr(runtime, "build_client", _fake_factory(fake, built))
    normal = _normal_client(fake)

    ledger = runtime.open_ledger(_remote_config(), client=normal)
    try:
        ledger.put_cursor(
            UPSTREAM,
            "refs/heads/main",
            "commits",
            Cursor.design(UPSTREAM, "refs/heads/main", "commits", sha="a" * 40, position=0),
        )
    finally:
        ledger.close()

    assert built == [], "no dedicated client is built without the environment variable"
    assert fake.requests
    assert all(_auth(request) == f"Bearer {NORMAL_TOKEN}" for request in fake.requests)


def test_runtime_state_token_is_ignored_for_local_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str | None] = []
    monkeypatch.setenv(runtime.STATE_TOKEN_ENV, STATE_TOKEN)
    monkeypatch.setattr(runtime, "build_client", _fake_factory(FakeGitHub(), built))
    config = _config()
    ledger = runtime.open_ledger(config, state_path=tmp_path / "state" / "ledger.sqlite")
    try:
        assert isinstance(ledger, LocalLedger)
    finally:
        ledger.close()
    assert built == []


def test_runtime_state_token_never_appears_in_an_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.add_repo(TARGET)
    fake.route(
        "PUT",
        "/repos/{owner}/{repo}/contents/{path:path}",
        lambda request: (403, {"message": "Forbidden"}),
    )
    monkeypatch.setenv(runtime.STATE_TOKEN_ENV, STATE_TOKEN)
    monkeypatch.setattr(runtime, "build_client", _fake_factory(fake, []))
    normal = _normal_client(fake)
    ledger = runtime.open_ledger(_remote_config(), client=normal)
    try:
        with pytest.raises(AuthError) as excinfo:
            ledger.put_cursor(
                UPSTREAM,
                "refs/heads/main",
                "commits",
                Cursor.design(UPSTREAM, "refs/heads/main", "commits", sha="a" * 40, position=0),
            )
    finally:
        ledger.close()
    rendered = " ".join([str(excinfo.value), repr(excinfo.value), str(excinfo.value.to_dict())])
    assert STATE_TOKEN not in rendered

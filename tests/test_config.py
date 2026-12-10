"""Strict configuration tests (U01: unknown fields, bad targets, multiple upstreams).

Every rejection rule is exercised through the public :func:`load_config` API with
a real (temporary) TOML file, so the tests cover the same path the CLI uses.
"""

from __future__ import annotations

import textwrap
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from upstream_sync.config import (
    Config,
    load_config,
    render_example_config,
    write_example_config,
)
from upstream_sync.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[1]

_HEADER = textwrap.dedent(
    """\
    schema_version = "1.0.0"
    repository = "Example/Consumer"
    scan_owner = "local"
    execution_owner = "disabled"
    priority = "P2"
    state_mode = "local"

    [watch]
    interval_hours = 6

    """
)

_UPSTREAM_BLOCK = textwrap.dedent(
    """\
    [[upstream]]
    id = "example"
    repository = "Example/Upstream"
    ref = "default"
    track = ["commits", "releases", "security"]
    baseline = "explicit"
    """
)

BASE = _HEADER + _UPSTREAM_BLOCK


def _write(tmp_path: Path, text: str, name: str = "upstream-sync.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _second_upstream(identifier: str = "other", repository: str = "Example/Other") -> str:
    return (
        "\n[[upstream]]\n"
        f'id = "{identifier}"\n'
        f'repository = "{repository}"\n'
        'ref = "refs/heads/main"\n'
        'track = ["commits"]\n'
        'baseline = "head"\n'
    )


def _error_text(tmp_path: Path, text: str) -> str:
    path = _write(tmp_path, text)
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    return str(excinfo.value)


# --------------------------------------------------------------------------
# rejection rules: one table row per rule
# --------------------------------------------------------------------------
_REJECTION_CASES: list[tuple[str, str, str]] = [
    # unknown keys at every level
    (
        "unknown-root-key",
        BASE.replace('schema_version = "1.0.0"', 'schema_version = "1.0.0"\nunexpected = true'),
        "unexpected: unknown key",
    ),
    (
        "unknown-watch-key",
        BASE.replace("interval_hours = 6", "interval_hours = 6\nunknown_watch = true"),
        "watch.unknown_watch: unknown key",
    ),
    (
        "unknown-upstream-key",
        BASE.replace('baseline = "explicit"', 'baseline = "explicit"\nextra = "x"'),
        "upstream[0].extra: unknown key",
    ),
    # schema version
    (
        "bad-schema-version",
        BASE.replace('schema_version = "1.0.0"', 'schema_version = "2.0.0"'),
        "schema_version",
    ),
    (
        "missing-schema-version",
        BASE.replace('schema_version = "1.0.0"\n', ""),
        "schema_version: missing required key",
    ),
    # repository names
    (
        "malformed-repository-no-owner",
        BASE.replace('repository = "Example/Consumer"', 'repository = "ExampleConsumer"'),
        "repository: malformed repository",
    ),
    (
        "malformed-repository-two-slashes",
        BASE.replace('repository = "Example/Consumer"', 'repository = "a/b/c"'),
        "repository: malformed repository",
    ),
    (
        "malformed-repository-empty",
        BASE.replace('repository = "Example/Consumer"', 'repository = ""'),
        "repository: malformed repository",
    ),
    (
        "repository-wrong-type",
        BASE.replace('repository = "Example/Consumer"', "repository = 42"),
        "repository: must be a string",
    ),
    (
        "malformed-upstream-repository",
        BASE.replace('repository = "Example/Upstream"', 'repository = "ExampleUpstream"'),
        "upstream[0].repository: malformed repository",
    ),
    # repository path components: the contract regex accepts these, but they are
    # not canonical Owner/Name values and must never become write targets.
    (
        "repository-dot-dot-owner",
        BASE.replace('repository = "Example/Consumer"', 'repository = "../your-fork"'),
        "repository: repository '../your-fork' contains a '.' or '..' path component",
    ),
    (
        "repository-dot-dot-name",
        BASE.replace('repository = "Example/Consumer"', 'repository = "your-org/.."'),
        "repository: repository 'your-org/..' contains a '.' or '..' path component",
    ),
    (
        "repository-dot-name",
        BASE.replace('repository = "Example/Consumer"', 'repository = "your-org/."'),
        "repository: repository 'your-org/.' contains a '.' or '..' path component",
    ),
    (
        "repository-dot-owner",
        BASE.replace('repository = "Example/Consumer"', 'repository = "./your-fork"'),
        "repository: repository './your-fork' contains a '.' or '..' path component",
    ),
    (
        "upstream-repository-dot-dot-owner",
        BASE.replace('repository = "Example/Upstream"', 'repository = "../upstream-project"'),
        "upstream[0].repository: repository '../upstream-project' contains a '.' or '..' path component",
    ),
    (
        "upstream-repository-dot-dot-name",
        BASE.replace('repository = "Example/Upstream"', 'repository = "Example/.."'),
        "upstream[0].repository: repository 'Example/..' contains a '.' or '..' path component",
    ),
    (
        "upstream-repository-dot-name",
        BASE.replace('repository = "Example/Upstream"', 'repository = "Example/."'),
        "upstream[0].repository: repository 'Example/.' contains a '.' or '..' path component",
    ),
    # duplicate upstream ids
    (
        "duplicate-upstream-id",
        BASE + _second_upstream("example"),
        "duplicate upstream id 'example'",
    ),
    (
        "duplicate-upstream-id-casefold",
        BASE + _second_upstream("EXAMPLE"),
        "duplicate upstream id 'EXAMPLE'",
    ),
    # track values
    (
        "unknown-track-value",
        BASE.replace('track = ["commits", "releases", "security"]', 'track = ["commits", "stars"]'),
        "upstream[0].track[1]: unknown track value 'stars'",
    ),
    (
        "empty-track-list",
        BASE.replace('track = ["commits", "releases", "security"]', "track = []"),
        "upstream[0].track: must list at least one",
    ),
    (
        "duplicate-track-value",
        BASE.replace('track = ["commits", "releases", "security"]', 'track = ["commits", "commits"]'),
        "duplicate track value(s): commits",
    ),
    (
        "track-not-an-array",
        BASE.replace('track = ["commits", "releases", "security"]', 'track = "commits"'),
        "upstream[0].track: must be an array",
    ),
    (
        "missing-track",
        BASE.replace('track = ["commits", "releases", "security"]\n', ""),
        "upstream[0].track: missing required key",
    ),
    # upstream list
    (
        "missing-upstream-list",
        BASE.replace(_UPSTREAM_BLOCK, ""),
        "upstream: missing required",
    ),
    (
        "empty-upstream-list",
        BASE.replace(_UPSTREAM_BLOCK, "").replace("[watch]", "upstream = []\n\n[watch]"),
        "upstream: at least one [[upstream]] entry is required",
    ),
    (
        "upstream-entry-not-a-table",
        BASE.replace(_UPSTREAM_BLOCK, "").replace("[watch]", 'upstream = ["Example/Upstream"]\n\n[watch]'),
        "upstream[0]: must be a table",
    ),
    # refs
    (
        "ref-without-prefix",
        BASE.replace('ref = "default"', 'ref = "main"'),
        "upstream[0].ref: unsupported ref 'main'",
    ),
    (
        "ref-remote-tracking",
        BASE.replace('ref = "default"', 'ref = "refs/remotes/origin/main"'),
        "upstream[0].ref: unsupported ref",
    ),
    (
        "ref-empty-branch",
        BASE.replace('ref = "default"', 'ref = "refs/heads/"'),
        "upstream[0].ref: malformed ref",
    ),
    (
        "ref-dotdot",
        BASE.replace('ref = "default"', 'ref = "refs/heads/feature..x"'),
        "upstream[0].ref: malformed ref",
    ),
    (
        "ref-with-space",
        BASE.replace('ref = "default"', 'ref = "refs/heads/feature x"'),
        "upstream[0].ref: malformed ref",
    ),
    (
        "ref-too-long",
        BASE.replace('ref = "default"', f'ref = "refs/heads/{"a" * 200}"'),
        "upstream[0].ref: ref must be at most 200 characters",
    ),
    # baseline
    (
        "bad-baseline",
        BASE.replace('baseline = "explicit"', 'baseline = "merge-base"'),
        "upstream[0].baseline: must be one of explicit, head",
    ),
    (
        "missing-baseline",
        BASE.replace('baseline = "explicit"\n', ""),
        "upstream[0].baseline: missing required key",
    ),
    # priority
    (
        "bad-priority",
        BASE.replace('priority = "P2"', 'priority = "P5"'),
        "priority: must be one of P0, P1, P2, P3, P4",
    ),
    # owners and state mode
    (
        "bad-scan-owner",
        BASE.replace('scan_owner = "local"', 'scan_owner = "github"'),
        "scan_owner: must be one of local, cloud, disabled",
    ),
    (
        "bad-execution-owner",
        BASE.replace('execution_owner = "disabled"', 'execution_owner = "robot"'),
        "execution_owner: must be one of local, cloud, disabled",
    ),
    (
        "bad-state-mode",
        BASE.replace('state_mode = "local"', 'state_mode = "database"'),
        "state_mode: must be one of local, remote",
    ),
    # watch interval
    (
        "watch-missing",
        BASE.replace("[watch]\ninterval_hours = 6\n\n", ""),
        "watch: missing required [watch] table",
    ),
    (
        "watch-not-a-table",
        BASE.replace("[watch]\ninterval_hours = 6", "watch = 6"),
        "watch: must be a table",
    ),
    (
        "interval-not-integer",
        BASE.replace("interval_hours = 6", 'interval_hours = "6"'),
        "watch.interval_hours: must be an integer",
    ),
    (
        "interval-boolean",
        BASE.replace("interval_hours = 6", "interval_hours = true"),
        "watch.interval_hours: must be an integer",
    ),
    (
        "interval-zero",
        BASE.replace("interval_hours = 6", "interval_hours = 0"),
        "watch.interval_hours: must be between 1 and 168",
    ),
    (
        "interval-too-large",
        BASE.replace("interval_hours = 6", "interval_hours = 169"),
        "watch.interval_hours: must be between 1 and 168",
    ),
    # self-monitoring
    (
        "self-monitoring-exact",
        BASE.replace('repository = "Example/Upstream"', 'repository = "Example/Consumer"'),
        "upstream[0].repository: 'Example/Consumer' is the configured target repository",
    ),
    (
        "self-monitoring-casefold",
        BASE.replace('repository = "Example/Upstream"', 'repository = "example/consumer"'),
        "a repository may not monitor itself",
    ),
]


@pytest.mark.parametrize(
    ("case_id", "text", "needle"),
    _REJECTION_CASES,
    ids=[case[0] for case in _REJECTION_CASES],
)
def test_u01_rejects_invalid_configuration(tmp_path: Path, case_id: str, text: str, needle: str) -> None:
    path = _write(tmp_path, text)
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    message = str(excinfo.value)
    assert needle in message, f"{case_id}: {message!r} does not contain {needle!r}"
    # Every config problem names the file, so an operator can find it.
    assert str(path) in message


# --------------------------------------------------------------------------
# file level failures
# --------------------------------------------------------------------------
def test_u01_missing_config_file_is_reported(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.toml"
    with pytest.raises(ConfigError, match="configuration file not found") as excinfo:
        load_config(missing)
    assert str(missing) in str(excinfo.value)


def test_u01_malformed_toml_is_reported(tmp_path: Path) -> None:
    path = _write(tmp_path, "schema_version = \n")
    with pytest.raises(ConfigError, match="malformed TOML configuration") as excinfo:
        load_config(path)
    assert str(path) in str(excinfo.value)


def test_u01_non_utf8_config_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "upstream-sync.toml"
    path.write_bytes(b'schema_version = "\xff\xfe"\n')
    with pytest.raises(ConfigError, match="not valid UTF-8"):
        load_config(path)


def test_u01_utf8_bom_is_tolerated(tmp_path: Path) -> None:
    path = tmp_path / "upstream-sync.toml"
    path.write_bytes(b"\xef\xbb\xbf" + BASE.encode("utf-8"))
    config = load_config(path)
    assert config.repository == "Example/Consumer"


# --------------------------------------------------------------------------
# accepted configurations
# --------------------------------------------------------------------------
def test_u01_loads_valid_config_with_typed_fields(tmp_path: Path) -> None:
    path = _write(tmp_path, BASE)
    config = load_config(path)
    assert isinstance(config, Config)
    assert config.schema_version == "1.0.0"
    assert config.repository == "Example/Consumer"
    assert config.scan_owner == "local"
    assert config.execution_owner == "disabled"
    assert config.priority == "P2"
    assert config.state_mode == "local"
    assert config.watch.interval_hours == 6
    assert config.config_path == path
    assert len(config.upstreams) == 1
    upstream = config.upstreams[0]
    assert upstream.id == "example"
    assert upstream.repository == "Example/Upstream"
    assert upstream.ref == "default"
    assert upstream.ref_kind == "default"
    assert upstream.track == ("commits", "releases", "security")
    assert upstream.baseline == "explicit"


def test_u01_load_config_accepts_path_and_str(tmp_path: Path) -> None:
    path = _write(tmp_path, BASE)
    assert load_config(path).repository == "Example/Consumer"
    assert load_config(str(path)).repository == "Example/Consumer"


def test_u01_config_is_frozen(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, BASE))
    with pytest.raises(FrozenInstanceError):
        config.repository = "Other/Consumer"  # type: ignore[misc]


@pytest.mark.parametrize("hours", [1, 168])
def test_u01_watch_interval_bounds_are_accepted(tmp_path: Path, hours: int) -> None:
    text = BASE.replace("interval_hours = 6", f"interval_hours = {hours}")
    assert load_config(_write(tmp_path, text)).watch.interval_hours == hours


def test_u01_supports_multiple_upstreams_and_canonical_refs(tmp_path: Path) -> None:
    text = (
        _HEADER
        + _UPSTREAM_BLOCK.replace('ref = "default"', 'ref = "refs/heads/main"')
        + _second_upstream("pinned", "Example/Pinned").replace(
            'ref = "refs/heads/main"', 'ref = "refs/tags/v1.2.3"'
        )
    )
    config = load_config(_write(tmp_path, text))
    assert [upstream.id for upstream in config.upstreams] == ["example", "pinned"]
    assert [upstream.ref_kind for upstream in config.upstreams] == ["branch", "tag"]
    assert config.upstreams[1].track == ("commits",)


def test_u01_state_mode_remote_and_cloud_owner_are_accepted(tmp_path: Path) -> None:
    text = (
        BASE.replace('scan_owner = "local"', 'scan_owner = "cloud"')
        .replace('state_mode = "local"', 'state_mode = "remote"')
        .replace('execution_owner = "disabled"', 'execution_owner = "disabled"')
    )
    config = load_config(_write(tmp_path, text))
    assert config.scan_owner == "cloud"
    assert config.state_mode == "remote"


# --------------------------------------------------------------------------
# scan_owner and execution_owner are independent roles: all nine combinations
# --------------------------------------------------------------------------
@pytest.mark.parametrize("scan_owner", ["local", "cloud", "disabled"])
@pytest.mark.parametrize("execution_owner", ["local", "cloud", "disabled"])
def test_roles_every_owner_combination_is_a_valid_configuration(
    tmp_path: Path, scan_owner: str, execution_owner: str
) -> None:
    """The two owner fields are independent; no combination is rejected.

    In particular ``cloud``/``local`` (cloud scanner + local executor) and
    ``local``/``local`` must load -- the old "set exactly one to disabled" rule is gone.
    """
    text = BASE.replace('scan_owner = "local"', f'scan_owner = "{scan_owner}"').replace(
        'execution_owner = "disabled"', f'execution_owner = "{execution_owner}"'
    )
    config = load_config(_write(tmp_path, text))
    assert config.scan_owner == scan_owner
    assert config.execution_owner == execution_owner


def test_roles_the_init_template_does_not_restate_the_old_mutual_exclusion(tmp_path: Path) -> None:
    """``init`` writes a template whose comment explains the roles, not the deleted rule."""
    text = render_example_config("Example/Consumer")
    assert "independent roles" in text
    assert "may not both" not in text
    assert "concrete executor" not in text
    config = load_config(_write(tmp_path, text))
    assert (config.scan_owner, config.execution_owner) == ("local", "disabled")


def test_u01_repository_components_with_dots_are_accepted(tmp_path: Path) -> None:
    # Only the literal components '.' and '..' are rejected; real repositories
    # such as '.github' legitimately contain a dot in the name.
    text = BASE.replace('repository = "Example/Consumer"', 'repository = "Example/.github"')
    assert load_config(_write(tmp_path, text)).repository == "Example/.github"


def test_u01_example_config_in_repository_is_valid() -> None:
    config = load_config(REPO_ROOT / "examples" / "upstream-sync.toml")
    assert config.schema_version == "1.0.0"
    assert len(config.upstreams) == 2
    assert {upstream.ref_kind for upstream in config.upstreams} == {"default", "tag"}


# --------------------------------------------------------------------------
# example rendering / writing
# --------------------------------------------------------------------------
def test_u01_render_example_config_round_trips(tmp_path: Path) -> None:
    text = render_example_config("Example/Consumer")
    assert 'schema_version = "1.0.0"' in text
    assert 'repository = "Example/Consumer"' in text
    config = load_config(_write(tmp_path, text))
    assert config.repository == "Example/Consumer"
    assert len(config.upstreams) == 1


def test_u01_render_example_config_supports_multiple_upstreams(tmp_path: Path) -> None:
    text = render_example_config("Example/Consumer", upstreams=["Example/Upstream", "Example/Other"])
    config = load_config(_write(tmp_path, text))
    assert [upstream.repository for upstream in config.upstreams] == [
        "Example/Upstream",
        "Example/Other",
    ]
    assert len({upstream.id for upstream in config.upstreams}) == 2


def test_u01_render_example_config_avoids_self_monitoring(tmp_path: Path) -> None:
    # The default upstream placeholder is "example/upstream"; when that *is* the
    # target, init must pick a different placeholder instead of writing an
    # invalid file.
    text = render_example_config("example/upstream")
    config = load_config(_write(tmp_path, text))
    assert config.upstreams[0].repository != config.repository


def test_u01_render_example_config_rejects_bad_input() -> None:
    with pytest.raises(ConfigError, match="malformed repository"):
        render_example_config("not-a-repository")
    with pytest.raises(ConfigError, match="path component"):
        render_example_config("../your-fork")
    with pytest.raises(ConfigError, match="at least one upstream"):
        render_example_config("Example/Consumer", upstreams=[])


def test_u01_write_example_config_creates_parent_directories(tmp_path: Path) -> None:
    destination = tmp_path / "nested" / "deeper" / "upstream-sync.toml"
    written = write_example_config(destination, "Example/Consumer")
    assert written == destination
    assert destination.is_file()
    assert destination.read_text(encoding="utf-8").endswith("\n")
    assert load_config(destination).repository == "Example/Consumer"


def test_u01_write_example_config_refuses_to_overwrite(tmp_path: Path) -> None:
    destination = tmp_path / "upstream-sync.toml"
    destination.write_text("sentinel = true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="refusing to overwrite") as excinfo:
        write_example_config(destination, "Example/Consumer")
    assert str(destination) in str(excinfo.value)
    assert destination.read_text(encoding="utf-8") == "sentinel = true\n"

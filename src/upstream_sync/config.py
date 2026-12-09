"""Strict configuration loading for UpstreamSync.

The configuration file is untrusted input: it selects the repositories this tool
is allowed to touch, so anything ambiguous is a hard error rather than an
implicit default.  The shape is fixed by ``docs/architecture.md`` (§
``config.py``); this module is the only place that parses it.

Strictness rules
----------------
* Every documented field is **required**.  There are no implicit defaults, so a
  typo cannot silently change a policy decision.
* Unknown keys are rejected at every level (root, ``[watch]`` and every
  ``[[upstream]]`` entry), because a misspelled key would otherwise be ignored.
* ``schema_version`` must be exactly :data:`SCHEMA_VERSION`.
* ``repository`` values must be canonical ``Owner/Name`` names, matching the
  ``repository`` pattern in ``contracts/issue-task/v1/task.schema.json``.
* Upstream ids are unique (case-insensitively: they become ledger keys) and the
  target repository may not appear in its own upstream list — monitoring
  yourself would generate tasks against the repository that receives them.
* ``ref`` is the literal ``default`` or a fully qualified
  ``refs/heads/<branch>`` / ``refs/tags/<tag>`` ref; the GitHub API resolves
  ``default`` to the actual default branch during a scan.
* ``scan_owner`` and ``execution_owner`` may each be ``local``, ``cloud`` or
  ``disabled``, and they are **independent roles**: the first names the scanner
  of the upstreams, the second the consumer of the task queue.  A cloud scanner
  with a local executor is a supported topology, so every combination is a
  valid configuration.  The rules that keep two uncoordinated scanners or two
  uncoordinated executors apart are enforced where they belong (the scan policy
  gate on ``scan_owner``, the consumer on ``execution_owner``, and the ledger's
  own writer lock/lease), not by rejecting a configuration.
* A UTF-8 BOM is tolerated because Windows editors add one; nothing else is.
  Every failure raises :class:`~upstream_sync.errors.ConfigError` (exit code 2).

Nothing in this module performs I/O beyond reading the configuration file and
writing a brand-new example file; it never talks to GitHub or writes state.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Never

from .errors import ConfigError

#: Only this configuration schema is understood; a different version is an error.
SCHEMA_VERSION = "1.0.0"

#: Allowed values for ``scan_owner`` and ``execution_owner``.
OWNER_VALUES = ("local", "cloud", "disabled")
#: Allowed values for ``state_mode``.
STATE_MODES = ("local", "remote")
#: Allowed default priority hints (see ``task.schema.json``).
PRIORITIES = ("P0", "P1", "P2", "P3", "P4")
#: Trackable upstream event streams.
TRACK_VALUES = ("commits", "releases", "security")
#: Baseline policies for the first scan of an upstream.
BASELINES = ("explicit", "head")
#: Inclusive bounds for ``[watch] interval_hours``.
MIN_WATCH_INTERVAL_HOURS = 1
MAX_WATCH_INTERVAL_HOURS = 168

#: Repository pattern shared with ``contracts/issue-task/v1/task.schema.json``.
REPOSITORY_PATTERN = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
#: Fully qualified refs are limited by the contract's ``upstream.ref`` maxLength.
MAX_REF_LENGTH = 200

_ROOT_KEYS = (
    "schema_version",
    "repository",
    "scan_owner",
    "execution_owner",
    "priority",
    "state_mode",
    "watch",
    "upstream",
)
_WATCH_KEYS = ("interval_hours",)
_UPSTREAM_KEYS = ("id", "repository", "ref", "track", "baseline")

_REPOSITORY_RE = re.compile(REPOSITORY_PATTERN)
_REF_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


# --------------------------------------------------------------------------
# value objects
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class WatchConfig:
    """The ``[watch]`` table."""

    interval_hours: int


@dataclass(frozen=True, slots=True)
class UpstreamConfig:
    """One ``[[upstream]]`` entry: a repository ref that is monitored."""

    id: str
    repository: str
    ref: str
    track: tuple[str, ...]
    baseline: str

    @property
    def ref_kind(self) -> str:
        """``default``, ``branch`` or ``tag`` — how ``ref`` must be resolved."""
        if self.ref == "default":
            return "default"
        return "branch" if self.ref.startswith("refs/heads/") else "tag"

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repository": self.repository,
            "ref": self.ref,
            "ref_kind": self.ref_kind,
            "track": list(self.track),
            "baseline": self.baseline,
        }


@dataclass(frozen=True, slots=True)
class Config:
    """A fully validated configuration; ``config_path`` records its origin."""

    schema_version: str
    repository: str
    scan_owner: str
    execution_owner: str
    priority: str
    state_mode: str
    watch: WatchConfig
    upstreams: tuple[UpstreamConfig, ...]
    config_path: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repository": self.repository,
            "scan_owner": self.scan_owner,
            "execution_owner": self.execution_owner,
            "priority": self.priority,
            "state_mode": self.state_mode,
            "watch": {"interval_hours": self.watch.interval_hours},
            "upstream_count": len(self.upstreams),
            "upstreams": [upstream.as_dict() for upstream in self.upstreams],
            "config_path": None if self.config_path is None else str(self.config_path),
        }


# --------------------------------------------------------------------------
# validation helpers
# --------------------------------------------------------------------------
def _error(source: Path | None, key: str, message: str) -> Never:
    location = "" if source is None else f"{source}: "
    raise ConfigError(f"{location}{key}: {message}")


def _require_table(source: Path | None, value: Any, key: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        _error(source, key, f"must be a table, got {type(value).__name__}")
    return value


def _check_unknown_keys(
    source: Path | None, table: Mapping[str, Any], allowed: Sequence[str], prefix: str
) -> None:
    for key in table:
        if key not in allowed:
            full_key = f"{prefix}.{key}" if prefix else key
            _error(source, full_key, "unknown key")


def _get_string(source: Path | None, table: Mapping[str, Any], key: str, *, key_path: str) -> str:
    if key not in table:
        _error(source, key_path, "missing required key")
    value = table[key]
    if not isinstance(value, str):
        _error(source, key_path, f"must be a string, got {type(value).__name__}")
    return value


def _get_integer(source: Path | None, table: Mapping[str, Any], key: str, *, key_path: str) -> int:
    if key not in table:
        _error(source, key_path, "missing required key")
    value = table[key]
    # ``bool`` is a subclass of ``int`` in Python; a TOML ``true`` is not an interval.
    if isinstance(value, bool) or not isinstance(value, int):
        _error(source, key_path, f"must be an integer, got {type(value).__name__}")
    return value


def _get_choice(
    source: Path | None,
    table: Mapping[str, Any],
    key: str,
    allowed: Sequence[str],
    *,
    key_path: str,
) -> str:
    value = _get_string(source, table, key, key_path=key_path)
    if value not in allowed:
        _error(source, key_path, f"must be one of {', '.join(allowed)}; got {value!r}")
    return value


def _validate_repository(source: Path | None, value: str, key_path: str) -> str:
    if _REPOSITORY_RE.fullmatch(value) is None:
        _error(source, key_path, f"malformed repository {value!r}; expected 'Owner/Name'")
    # The contract regex deliberately allows ``.``/``..`` components because it
    # only validates payload shape.  The configuration is the write-target
    # allowlist for later milestones, so it must be stricter: GitHub can never
    # return such a full_name, and path normalisation would make the configured
    # target ambiguous.
    if any(component in (".", "..") for component in value.split("/")):
        _error(
            source,
            key_path,
            f"repository {value!r} contains a '.' or '..' path component; expected 'Owner/Name'",
        )
    return value


def _validate_ref(source: Path | None, value: str, key_path: str) -> str:
    if value == "default":
        return value
    if len(value) > MAX_REF_LENGTH:
        _error(source, key_path, f"ref must be at most {MAX_REF_LENGTH} characters")
    if not value.startswith(("refs/heads/", "refs/tags/")):
        _error(
            source,
            key_path,
            f"unsupported ref {value!r}; use 'default', 'refs/heads/<branch>' or 'refs/tags/<tag>'",
        )
    name = value.split("/", 2)[2]
    if (
        not name
        or _REF_NAME_RE.fullmatch(name) is None
        or ".." in name
        or "//" in name
        or name.startswith(("/", "."))
        or name.endswith(("/", ".", ".lock"))
    ):
        _error(source, key_path, f"malformed ref {value!r}")
    return value


def _build_watch(source: Path | None, document: Mapping[str, Any]) -> WatchConfig:
    if "watch" not in document:
        _error(source, "watch", "missing required [watch] table")
    table = _require_table(source, document["watch"], "watch")
    _check_unknown_keys(source, table, _WATCH_KEYS, "watch")
    hours = _get_integer(source, table, "interval_hours", key_path="watch.interval_hours")
    if not MIN_WATCH_INTERVAL_HOURS <= hours <= MAX_WATCH_INTERVAL_HOURS:
        _error(
            source,
            "watch.interval_hours",
            f"must be between {MIN_WATCH_INTERVAL_HOURS} and {MAX_WATCH_INTERVAL_HOURS}; got {hours}",
        )
    return WatchConfig(interval_hours=hours)


def _build_track(source: Path | None, table: Mapping[str, Any], prefix: str) -> tuple[str, ...]:
    key_path = f"{prefix}.track"
    if "track" not in table:
        _error(source, key_path, "missing required key")
    raw = table["track"]
    if not isinstance(raw, list):
        _error(source, key_path, f"must be an array of track names, got {type(raw).__name__}")
    if not raw:
        _error(source, key_path, f"must list at least one of {', '.join(TRACK_VALUES)}")
    values: list[str] = []
    for index, value in enumerate(raw):
        item_path = f"{key_path}[{index}]"
        if not isinstance(value, str):
            _error(source, item_path, f"must be a string, got {type(value).__name__}")
        if value not in TRACK_VALUES:
            _error(source, item_path, f"unknown track value {value!r}; allowed: {', '.join(TRACK_VALUES)}")
        values.append(value)
    duplicates = sorted({value for value in values if values.count(value) > 1})
    if duplicates:
        _error(source, key_path, f"duplicate track value(s): {', '.join(duplicates)}")
    return tuple(values)


def _build_upstreams(source: Path | None, document: Mapping[str, Any]) -> tuple[UpstreamConfig, ...]:
    if "upstream" not in document:
        _error(source, "upstream", "missing required [[upstream]] entries")
    raw = document["upstream"]
    if not isinstance(raw, list):
        _error(source, "upstream", "must be an array of tables ([[upstream]]), not a table")
    if not raw:
        _error(source, "upstream", "at least one [[upstream]] entry is required")
    upstreams: list[UpstreamConfig] = []
    for index, entry in enumerate(raw):
        prefix = f"upstream[{index}]"
        table = _require_table(source, entry, prefix)
        _check_unknown_keys(source, table, _UPSTREAM_KEYS, prefix)
        identifier = _get_string(source, table, "id", key_path=f"{prefix}.id")
        if not identifier or identifier != identifier.strip() or any(ch.isspace() for ch in identifier):
            _error(source, f"{prefix}.id", "must be a non-empty identifier without whitespace")
        repository = _validate_repository(
            source,
            _get_string(source, table, "repository", key_path=f"{prefix}.repository"),
            f"{prefix}.repository",
        )
        ref = _validate_ref(
            source,
            _get_string(source, table, "ref", key_path=f"{prefix}.ref"),
            f"{prefix}.ref",
        )
        track = _build_track(source, table, prefix)
        baseline = _get_choice(source, table, "baseline", BASELINES, key_path=f"{prefix}.baseline")
        upstreams.append(
            UpstreamConfig(
                id=identifier,
                repository=repository,
                ref=ref,
                track=track,
                baseline=baseline,
            )
        )
    return tuple(upstreams)


def _reject_self_monitoring(
    source: Path | None, repository: str, upstreams: Sequence[UpstreamConfig]
) -> None:
    target = repository.casefold()
    for index, upstream in enumerate(upstreams):
        if upstream.repository.casefold() == target:
            _error(
                source,
                f"upstream[{index}].repository",
                f"{upstream.repository!r} is the configured target repository; "
                "a repository may not monitor itself",
            )


def _reject_duplicate_ids(source: Path | None, upstreams: Sequence[UpstreamConfig]) -> None:
    seen: dict[str, int] = {}
    for index, upstream in enumerate(upstreams):
        key = upstream.id.casefold()
        if key in seen:
            _error(
                source,
                f"upstream[{index}].id",
                f"duplicate upstream id {upstream.id!r} (already used by upstream[{seen[key]}])",
            )
        seen[key] = index


def _build_config(document: Mapping[str, Any], source: Path | None) -> Config:
    _check_unknown_keys(source, document, _ROOT_KEYS, "")
    schema_version = _get_string(source, document, "schema_version", key_path="schema_version")
    if schema_version != SCHEMA_VERSION:
        _error(
            source,
            "schema_version",
            f"unsupported schema version {schema_version!r}; expected {SCHEMA_VERSION!r}",
        )
    repository = _validate_repository(
        source, _get_string(source, document, "repository", key_path="repository"), "repository"
    )
    scan_owner = _get_choice(source, document, "scan_owner", OWNER_VALUES, key_path="scan_owner")
    execution_owner = _get_choice(
        source, document, "execution_owner", OWNER_VALUES, key_path="execution_owner"
    )
    # ``scan_owner`` and ``execution_owner`` are independent roles: a cloud scanner with a
    # local executor (and every other combination) is a valid configuration.  The scanner
    # fence lives in the scan policy gate and the ledger's writer lock/lease; the executor
    # fence lives in the consumer's claim authorization.  Rejecting a combination here would
    # forbid the required cloud-scanner/local-executor topology.
    priority = _get_choice(source, document, "priority", PRIORITIES, key_path="priority")
    state_mode = _get_choice(source, document, "state_mode", STATE_MODES, key_path="state_mode")
    watch = _build_watch(source, document)
    upstreams = _build_upstreams(source, document)
    _reject_duplicate_ids(source, upstreams)
    _reject_self_monitoring(source, repository, upstreams)
    return Config(
        schema_version=schema_version,
        repository=repository,
        scan_owner=scan_owner,
        execution_owner=execution_owner,
        priority=priority,
        state_mode=state_mode,
        watch=watch,
        upstreams=upstreams,
        config_path=source,
    )


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------
def load_config(path: str | os.PathLike[str]) -> Config:
    """Read and strictly validate ``path``, returning a frozen :class:`Config`.

    Every problem (missing file, unreadable file, non-UTF-8 text, malformed
    TOML, unknown key, wrong type, bad value) raises
    :class:`~upstream_sync.errors.ConfigError` naming the file and the
    offending key path.
    """
    source = Path(path)
    try:
        raw = source.read_bytes()
    except FileNotFoundError as exc:
        raise ConfigError(f"{source}: configuration file not found") from exc
    except OSError as exc:
        raise ConfigError(f"{source}: configuration file is not readable: {exc}") from exc
    try:
        # utf-8-sig tolerates the BOM Windows editors like to prepend; the rest
        # of the file must still be valid UTF-8 and valid TOML.
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{source}: configuration file is not valid UTF-8: {exc}") from exc
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{source}: malformed TOML configuration: {exc}") from exc
    return _build_config(document, source)


def render_example_config(repository: str, *, upstreams: Sequence[str] | None = None) -> str:
    """Return the commented template written by ``upstream-sync init``.

    ``repository`` is the target repository; ``upstreams`` are the placeholder
    upstream repositories (defaults to one synthetic example).  The rendered
    text is re-parsed and validated before it is returned, so the template can
    never drift from what :func:`load_config` accepts.
    """
    _validate_repository(None, repository, "repository")
    if upstreams is None:
        placeholder = "example/upstream"
        if placeholder.casefold() == repository.casefold():
            placeholder = "example/upstream-project"
        repositories = [placeholder]
    else:
        repositories = list(upstreams)
    if not repositories:
        _error(None, "upstream", "at least one upstream repository is required")
    for index, upstream_repository in enumerate(repositories):
        _validate_repository(None, upstream_repository, f"upstream[{index}].repository")

    used_ids: set[str] = set()
    upstream_blocks: list[str] = []
    for repository_name in repositories:
        identifier = _example_upstream_id(repository_name, used_ids)
        upstream_blocks.append(
            "[[upstream]]\n"
            f'id = "{identifier}"\n'
            f'repository = "{repository_name}"\n'
            'ref = "default"               # "default" | refs/heads/... | refs/tags/...\n'
            'track = ["commits", "releases", "security"]\n'
            'baseline = "explicit"          # explicit | head\n'
        )
    text = (
        "# UpstreamSync configuration (schema 1.0.0).\n"
        "# Written by `upstream-sync init`; review every value before use.\n"
        "#\n"
        "# repository is the target repository that receives issues.\n"
        "# scan_owner / execution_owner are each one of local, cloud, disabled and name\n"
        "# independent roles: the scanner of the upstreams and the consumer of the task\n"
        "# queue. A cloud scanner with a local executor is supported; set execution_owner\n"
        "# to 'local' before a local consumer may claim (the default 'disabled' authorizes\n"
        "# nothing to execute).\n"
        "# Repeat [[upstream]] for every monitored repository; id must be unique.\n"
        f'schema_version = "{SCHEMA_VERSION}"\n'
        f'repository = "{repository}"\n'
        'scan_owner = "local"             # local | cloud | disabled\n'
        'execution_owner = "disabled"     # local | cloud | disabled\n'
        'priority = "P2"                  # P0 | P1 | P2 | P3 | P4\n'
        'state_mode = "local"             # local | remote\n'
        "\n"
        "[watch]\n"
        "interval_hours = 6               # 1..168\n"
        "\n" + "\n".join(upstream_blocks)
    )
    # Self-check: a template that does not validate would be a bug.
    _build_config(tomllib.loads(text), None)
    return text


def _example_upstream_id(repository: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9._-]+", "-", repository.rsplit("/", 1)[-1].casefold()).strip("-._")
    if not base:
        base = "upstream"
    identifier = base
    suffix = 2
    while identifier.casefold() in used:
        identifier = f"{base}-{suffix}"
        suffix += 1
    used.add(identifier.casefold())
    return identifier


def write_example_config(
    path: str | os.PathLike[str],
    repository: str,
    *,
    upstreams: Sequence[str] | None = None,
) -> Path:
    """Write the example template to ``path``; refuse to overwrite a file.

    Missing parent directories are created.  The file is opened with exclusive
    creation (``"x"``) so two concurrent ``init`` runs cannot overwrite each
    other.  Returns the path that was written.
    """
    destination = Path(path)
    if destination.exists():
        raise ConfigError(f"{destination}: refusing to overwrite an existing configuration file")
    text = render_example_config(repository, upstreams=upstreams)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except FileExistsError as exc:
        raise ConfigError(f"{destination}: refusing to overwrite an existing configuration file") from exc
    except OSError as exc:
        raise ConfigError(f"{destination}: could not write example configuration: {exc}") from exc
    return destination


__all__ = [
    "BASELINES",
    "Config",
    "MAX_WATCH_INTERVAL_HOURS",
    "MIN_WATCH_INTERVAL_HOURS",
    "OWNER_VALUES",
    "PRIORITIES",
    "SCHEMA_VERSION",
    "STATE_MODES",
    "TRACK_VALUES",
    "UpstreamConfig",
    "WatchConfig",
    "load_config",
    "render_example_config",
    "write_example_config",
]

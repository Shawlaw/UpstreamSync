"""Shared factories the CLI commands use to reach the outside world.

Keeping construction in one place means every command builds the network client and
the durable state store the same way, and that no command can invent its own path,
token source or ledger backend.

Decisions recorded here
-----------------------
Token resolution
    :func:`build_client` delegates to
    :class:`~upstream_sync.github.api.GitHubClient`, which resolves the token from
    ``GITHUB_TOKEN``, then ``GH_TOKEN``, then ``gh auth token --hostname github.com``.
    An absent token is legitimate (anonymous reads); writes fail closed later.  The
    value is only ever placed in the ``Authorization`` header and never appears in a
    repr, a message or a detail string, so nothing built here can log it.

Local state path
    ``state_mode = "local"`` keeps one SQLite ledger per configuration directory:
    ``<config dir>/.upstream-sync/ledger.sqlite`` unless ``state_path`` overrides it.
    A configuration object without a ``config_path`` (constructed programmatically)
    falls back to the current working directory, so the store can never be created in
    an unrelated location.  ``LocalLedger`` creates the file and its sidecar lock as
    soon as it is opened, which is why a dry run never calls :func:`open_ledger`.

Remote ledger
    ``state_mode = "remote"`` uses :class:`~upstream_sync.ledger.RemoteLedger`, whose
    document lives on the dedicated ``upstream-state`` ref of ``config.repository``
    and is updated only through ``write_state_ledger`` CAS.  No ``lease_reclaimer`` is
    configured here: until the reusable workflow supplies one, a lease held by a
    killed runner is reclaimed only by expiry (``PROTOCOL.md`` §Claim 与证据), never by
    guessing that its owner is gone.
"""

from __future__ import annotations

import os
from pathlib import Path

from .config import Config
from .errors import ConfigError
from .github.api import GitHubClient
from .ledger import Ledger, LocalLedger, RemoteLedger

#: Directory (under the configuration directory) that holds local state.
STATE_DIRECTORY = ".upstream-sync"
#: File name of the local SQLite ledger inside :data:`STATE_DIRECTORY`.
LEDGER_FILE = "ledger.sqlite"


def build_client(token: str | None = None) -> GitHubClient:
    """Build the GitHub client, resolving the token from the environment/``gh``.

    Passing ``token`` explicitly is for callers that already hold one (never a CLI
    flag: a token on the command line is a leak).  ``token=None`` lets the client
    resolve ``GITHUB_TOKEN``, ``GH_TOKEN`` or the GitHub CLI store; the resolved
    value is never echoed.
    """
    return GitHubClient(token)


def default_local_state_path(config: Config) -> Path:
    """The default local ledger path: ``<config dir>/.upstream-sync/ledger.sqlite``."""
    base = config.config_path.parent if config.config_path is not None else Path.cwd()
    return Path(base) / STATE_DIRECTORY / LEDGER_FILE


def open_ledger(
    config: Config,
    state_path: str | os.PathLike[str] | None = None,
    client: GitHubClient | None = None,
) -> Ledger:
    """Open the durable state store selected by ``config.state_mode``.

    ``local`` opens (creating when absent) :class:`~upstream_sync.ledger.LocalLedger`
    at ``state_path`` or :func:`default_local_state_path`.  ``remote`` returns
    :class:`~upstream_sync.ledger.RemoteLedger` over ``config.repository``; opening it
    performs no write, but every cursor/intent read and write goes through the
    ``upstream-state`` CAS document.  ``client`` is only used for the remote backend
    (it must structurally satisfy the state-store protocol); when omitted a client is
    built.
    """
    if not isinstance(config, Config):
        raise ConfigError("open_ledger requires a validated Config", detail=type(config).__name__)
    if config.state_mode == "local":
        path = Path(state_path) if state_path is not None else default_local_state_path(config)
        return LocalLedger(path)
    store = client if client is not None else build_client()
    return RemoteLedger(store, config.repository)


def in_github_actions() -> bool:
    """Whether this process runs inside a GitHub Actions job."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


__all__ = [
    "LEDGER_FILE",
    "STATE_DIRECTORY",
    "build_client",
    "default_local_state_path",
    "in_github_actions",
    "open_ledger",
]

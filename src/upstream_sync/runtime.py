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

Dedicated state token
    The remote ledger needs ``contents: write`` for the ``upstream-state`` ref write
    step only (see ``docs/design.md``).  A GitHub Actions job cannot scope its
    ``GITHUB_TOKEN`` permissions to one step, so the workflow may pass a dedicated
    fine-grained PAT in ``UPSTREAM_SYNC_STATE_TOKEN``: when it is set and
    ``state_mode = "remote"``, the :class:`~upstream_sync.ledger.RemoteLedger` is built
    on its own :class:`~upstream_sync.github.api.GitHubClient` carrying that token,
    while every other GitHub call (repository/visibility reads, issue writes) keeps the
    normal client.  When it is unset, the ledger uses the normal client and a write
    fails closed with ``AuthError`` if that token lacks ``contents: write``.  The value
    is never logged, never placed in a URL and never echoed in a report or an exception.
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
#: Optional fine-grained PAT with contents read/write limited to the target repository;
#: used only for the ``upstream-state`` ledger writes (never for issue writes or reads).
STATE_TOKEN_ENV = "UPSTREAM_SYNC_STATE_TOKEN"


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
    *,
    read_only: bool = False,
) -> Ledger | None:
    """Open the durable state store selected by ``config.state_mode``.

    ``local`` opens (creating when absent) :class:`~upstream_sync.ledger.LocalLedger`
    at ``state_path`` or :func:`default_local_state_path`.  ``remote`` returns
    :class:`~upstream_sync.ledger.RemoteLedger` over ``config.repository``; opening it
    performs no write, but every cursor/intent read and write goes through the
    ``upstream-state`` CAS document.  ``client`` is only used for the remote backend
    (it must structurally satisfy the state-store protocol); when omitted a client is
    built.

    ``read_only=True`` is for a dry run: a local ledger is opened read-only
    (``file:…?mode=ro``, no directory/file/sidecar created, no writer lock) so the
    printed plan uses the recorded cursors, and ``None`` is returned when the file does
    not exist ("no state yet").  A remote ledger is read through the same GET-only
    backend either way; its document is only written by a mutating call, which never
    happens in a read-only scan.

    For ``state_mode = "remote"`` the optional :data:`STATE_TOKEN_ENV` token is used for
    the returned ledger's client only: the remote ledger gets its own
    :class:`~upstream_sync.github.api.GitHubClient` so the ``upstream-state`` writes are
    the only writes carrying that dedicated token.  Everything else keeps ``client``.
    The exceptions are the read-only requests
    :meth:`~upstream_sync.github.api.GitHubClient.read_state_ledger` issues while the
    ledger document does not exist yet: ``GET /repos/<target>`` (repository visible and
    non-empty) and ``GET /repos/<target>/contents`` (contents readable), which tell
    "no ledger" apart from "repository not visible" and from "token cannot read
    contents"; both are reads and use the dedicated client because they are part of the
    ledger's own read path.
    """
    if not isinstance(config, Config):
        raise ConfigError("open_ledger requires a validated Config", detail=type(config).__name__)
    if config.state_mode == "local":
        path = Path(state_path) if state_path is not None else default_local_state_path(config)
        if read_only:
            # "No local ledger yet" is simply no state; never create the file to read it.
            return LocalLedger(path, read_only=True) if path.is_file() else None
        return LocalLedger(path)
    normal_store = client if client is not None else build_client()
    state_token = _state_token()
    store = build_client(state_token) if state_token is not None else normal_store
    return RemoteLedger(store, config.repository)


def _state_token() -> str | None:
    """The optional dedicated ledger token from :data:`STATE_TOKEN_ENV`, if set."""
    value = os.environ.get(STATE_TOKEN_ENV)
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def in_github_actions() -> bool:
    """Whether this process runs inside a GitHub Actions job."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


__all__ = [
    "LEDGER_FILE",
    "STATE_DIRECTORY",
    "STATE_TOKEN_ENV",
    "build_client",
    "default_local_state_path",
    "in_github_actions",
    "open_ledger",
]

"""Error taxonomy and process exit codes.

Every failure surfaced by the CLI maps onto exactly one exit code so that
callers (cron jobs, GitHub Actions, local dispatchers) can branch on it
without parsing human readable text.

The numbers are part of the CLI contract and must not be renumbered:

===== ==========================================================
code  meaning
===== ==========================================================
0     success
2     usage / configuration problem (bad arguments, bad config)
3     contract violation (schema, envelope, hash, id derivation)
4     remote communication problem (network, HTTP 5xx, retries done)
5     authentication / authorization problem (401, 403, missing token)
6     state conflict (ledger CAS lost, lease held, revision mismatch)
7     policy refusal (safety boundary such as private->public leakage)
8     unexpected internal error
===== ==========================================================
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONTRACT = 3
EXIT_NETWORK = 4
EXIT_AUTH = 5
EXIT_STATE = 6
EXIT_POLICY = 7
EXIT_INTERNAL = 8


class UpstreamSyncError(Exception):
    """Base class for all expected, user-facing failures."""

    exit_code = EXIT_INTERNAL
    kind = "error"

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        payload = {"kind": self.kind, "message": self.message, "exit_code": str(self.exit_code)}
        if self.detail:
            payload["detail"] = self.detail
        return payload

    def __str__(self) -> str:  # pragma: no cover - trivial
        if self.detail:
            return f"{self.message}: {self.detail}"
        return self.message


class UsageError(UpstreamSyncError):
    """Bad command line usage."""

    exit_code = EXIT_USAGE
    kind = "usage"


class ConfigError(UsageError):
    """Configuration file is missing, malformed or references a bad target."""

    kind = "config"


class ContractError(UpstreamSyncError):
    """A payload violated the frozen issue-task contract."""

    exit_code = EXIT_CONTRACT
    kind = "contract"


class NetworkError(UpstreamSyncError):
    """Remote call failed after exhausting retries."""

    exit_code = EXIT_NETWORK
    kind = "network"


class AuthError(UpstreamSyncError):
    """Credentials missing, rejected or insufficiently scoped."""

    exit_code = EXIT_AUTH
    kind = "auth"


class StateError(UpstreamSyncError):
    """Ledger/progress state could not be advanced safely."""

    exit_code = EXIT_STATE
    kind = "state"


class PolicyError(UpstreamSyncError):
    """An operation was refused by a safety or authorization policy."""

    exit_code = EXIT_POLICY
    kind = "policy"

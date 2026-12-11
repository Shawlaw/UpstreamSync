"""UpstreamSync — deterministic upstream monitoring for GitHub repositories.

The tool watches user-configured upstream repositories, and turns newly
observed commits, releases and security advisories into *contract checked*
issue tasks. It deliberately contains no model calls, no merge logic and no
long running service.
"""

from __future__ import annotations

__all__ = ["__version__", "CONTRACT_VERSION"]

__version__ = "1.0.0rc2"

#: Version of the vendored public issue-task contract (``contracts/issue-task/v1``).
CONTRACT_VERSION = "1.0.0"

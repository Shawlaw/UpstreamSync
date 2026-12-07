"""Command line entry point.

The CLI is the only supported integration surface.  Every command returns an
integer exit code from :mod:`upstream_sync.errors`; failures never raise out of
``main`` (so shell callers get a stable code instead of a traceback) unless
``UPSTREAM_SYNC_DEBUG`` is set.

Command surface (see ``docs/architecture.md`` for the module contract):

* ``upstream-sync contract verify`` — verify the frozen contract bundle.
* ``upstream-sync init|validate|scan|status|export|reconcile`` — repo
  monitoring workflow (implemented by the configuration/CLI task).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import traceback
from collections.abc import Callable, Sequence

from . import CONTRACT_VERSION, __version__, contracts
from .errors import EXIT_INTERNAL, EXIT_OK, UpstreamSyncError

PROG = "upstream-sync"


class _ArgumentParser(argparse.ArgumentParser):
    """``argparse`` that reports usage errors through the error taxonomy."""

    def error(self, message: str):  # pragma: no cover - argparse plumbing
        self.print_usage(sys.stderr)
        from .errors import EXIT_USAGE

        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def _print_json(payload: object) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")


def _configure_output_streams() -> None:
    """Force UTF-8 on stdout/stderr before anything is written.

    Windows consoles, redirected pipes and CI runners may announce a legacy
    code page (``gbk``, ``cp1252``, ...). Writing a non-ASCII path, task title or
    error message then raises ``UnicodeEncodeError`` — which would turn a
    contract failure into an internal error and break the exit-code contract.
    Reconfiguring the streams keeps the emitted bytes valid UTF-8 regardless of
    what the console claims.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # pragma: no cover - exotic stream replacement
            continue
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (ValueError, OSError):  # pragma: no cover - closed/odd stream
            continue


def _emit(render: Callable[[], None]) -> None:
    """Run an output routine without letting an I/O failure change the exit code."""
    with contextlib.suppress(UnicodeEncodeError, OSError, ValueError):
        render()


# --------------------------------------------------------------------------
# contract commands
# --------------------------------------------------------------------------
def cmd_contract_verify(args: argparse.Namespace) -> int:
    hashes = contracts.verify(args.path)
    if args.json:
        _print_json(
            {
                "ok": True,
                "command": "contract verify",
                "contract_version": hashes.version,
                "contract_dir": str(hashes.root),
                "file_count": len(hashes.files),
                "sha256": dict(hashes.sums),
            }
        )
    else:
        print(f"contract OK  version={hashes.version}  files={len(hashes.files)}")
        print(f"directory    {hashes.root}")
        for name in sorted(hashes.sums):
            print(f"  {hashes.sums[name]}  {name}")
    return EXIT_OK


def cmd_contract_show(args: argparse.Namespace) -> int:
    hashes = contracts.verify(args.path)
    _print_json(
        {
            "contract_version": hashes.version,
            "contract_dir": str(hashes.root),
            "files": list(hashes.files),
            "sha256": dict(hashes.sums),
        }
    )
    return EXIT_OK


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog=PROG,
        description="Deterministic upstream monitoring for GitHub repositories.",
        epilog=(
            "Exit codes: 0 ok, 2 usage/config, 3 contract, 4 network, 5 auth, 6 state, 7 policy, 8 internal."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"{PROG} {__version__} (contract {CONTRACT_VERSION})"
    )
    parser.add_argument("--debug", action="store_true", help="print tracebacks for unexpected errors")

    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    contract_parser = sub.add_parser("contract", help="inspect the frozen issue-task contract")
    contract_sub = contract_parser.add_subparsers(
        dest="contract_command", metavar="<subcommand>", required=True
    )

    verify_parser = contract_sub.add_parser("verify", help="verify hashes, schemas, fixtures and task ids")
    verify_parser.add_argument(
        "--path", default=None, help="explicit contract directory (default: autodetect)"
    )
    verify_parser.add_argument("--json", action="store_true", help="machine readable output")
    verify_parser.set_defaults(func=cmd_contract_verify)

    show_parser = contract_sub.add_parser("show", help="print the contract manifest as JSON")
    show_parser.add_argument("--path", default=None, help="explicit contract directory (default: autodetect)")
    show_parser.set_defaults(func=cmd_contract_show, json=True)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_output_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    debug = bool(getattr(args, "debug", False)) or bool(os.environ.get("UPSTREAM_SYNC_DEBUG"))
    try:
        return int(args.func(args))
    except UpstreamSyncError as exc:
        error = exc

        def report_error() -> None:
            if getattr(args, "json", False):
                _print_json({"ok": False, **error.to_dict()})
            else:
                print(f"{PROG}: {error.kind}: {error.message}", file=sys.stderr)
                if error.detail:
                    print(f"  detail: {error.detail}", file=sys.stderr)

        _emit(report_error)
        return error.exit_code
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        _emit(lambda: print(f"{PROG}: interrupted", file=sys.stderr))
        return 130
    except Exception as exc:  # noqa: BLE001 - last resort guard
        failure = exc

        def report_internal() -> None:
            print(f"{PROG}: internal error: {failure}", file=sys.stderr)
            if debug:
                traceback.print_exc()

        _emit(report_internal)
        return EXIT_INTERNAL


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""Command line entry point.

The CLI is the only supported integration surface.  Every command returns an
integer exit code from :mod:`upstream_sync.errors`; failures never raise out of
``main`` (so shell callers get a stable code instead of a traceback) unless
``UPSTREAM_SYNC_DEBUG`` is set.

Command surface (see ``docs/architecture.md`` for the module contract):

* ``upstream-sync contract verify|show`` — inspect the frozen contract bundle.
* ``upstream-sync init`` — write a commented example configuration (never
  overwrites an existing file).
* ``upstream-sync validate`` — strictly load and validate a configuration and
  print its effective summary.
* ``upstream-sync scan`` — local preflight in this milestone.  ``--dry-run``
  performs no network calls and writes no files; ``--apply`` is deliberately
  refused with exit code 7 until the write path (GitHub reads, ledger, issue
  creation) lands in later milestones.
* ``upstream-sync status|export|reconcile`` — wired to the validated
  configuration.  The ledger does not exist yet in this milestone, so these
  commands honestly report an empty state (exit code 0) instead of inventing
  records.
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
from .config import Config, load_config, write_example_config
from .errors import EXIT_INTERNAL, EXIT_OK, PolicyError, UpstreamSyncError

PROG = "upstream-sync"

#: Shown wherever a command is wired but its data source is a later milestone.
_NOT_IN_THIS_MILESTONE = "not implemented in this milestone"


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


def _print_config_summary(config: Config) -> None:
    print(f"config OK  {config.config_path}")
    print(f"  repository            {config.repository}")
    print(f"  scan_owner            {config.scan_owner}")
    print(f"  execution_owner       {config.execution_owner}")
    print(f"  priority              {config.priority}")
    print(f"  state_mode            {config.state_mode}")
    print(f"  watch.interval_hours  {config.watch.interval_hours}")
    print(f"  upstreams             {len(config.upstreams)}")
    for upstream in config.upstreams:
        if upstream.ref == "default":
            ref = "default (default branch resolved at scan)"
        else:
            ref = f"{upstream.ref} ({upstream.ref_kind})"
        print(
            f"    {upstream.id}: {upstream.repository}  ref={ref}  "
            f"track={','.join(upstream.track)}  baseline={upstream.baseline}"
        )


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
# configuration commands
# --------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    destination = write_example_config(args.path, args.repo)
    if args.json:
        _print_json(
            {
                "ok": True,
                "command": "init",
                "path": str(destination),
                "repository": args.repo,
            }
        )
    else:
        print(f"wrote example configuration  {destination}")
        print(f"next: edit the upstream entries, then run `{PROG} validate --config {destination}`")
    return EXIT_OK


def cmd_validate(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if args.json:
        _print_json({"ok": True, "command": "validate", **config.as_dict()})
    else:
        _print_config_summary(config)
    return EXIT_OK


def cmd_scan(args: argparse.Namespace) -> int:
    # Validate the configuration first: a broken configuration is a usage/config
    # error (exit 2) and must not be masked by the "write path not built yet"
    # refusal below.  Loading is read-only, so this is safe before the refusal.
    config = load_config(args.config)
    if args.apply:
        raise PolicyError(
            "scan --apply is not available in this milestone",
            detail=(
                "the write path (GitHub reads, ledger, issue creation) lands in later tasks; "
                "run `scan --dry-run` for the local preflight"
            ),
        )
    if args.json:
        _print_json(
            {
                "ok": True,
                "command": "scan",
                "mode": "dry-run",
                "preflight_only": True,
                "recorded": 0,
                "ledger": _NOT_IN_THIS_MILESTONE,
                "config": config.as_dict(),
                "upstreams": [upstream.as_dict() for upstream in config.upstreams],
            }
        )
    else:
        print(
            "scan preflight (dry-run): local configuration only; "
            "no network or write path is implemented in this milestone"
        )
        _print_config_summary(config)
        for upstream in config.upstreams:
            print(f"  would scan {upstream.id}: {upstream.repository} at {upstream.ref}")
        print("scan preflight complete: nothing recorded")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    if args.json:
        _print_json(
            {
                "ok": True,
                "command": "status",
                "config": config.as_dict(),
                "ledger": {
                    "available": False,
                    "mode": config.state_mode,
                    "message": f"no local ledger yet: the ledger module is {_NOT_IN_THIS_MILESTONE}",
                },
                "task_count": 0,
                "tasks": [],
            }
        )
    else:
        print(f"status  {config.config_path}")
        print(f"  repository  {config.repository}")
        print(f"  state_mode  {config.state_mode}")
        print(f"  ledger      {_NOT_IN_THIS_MILESTONE}")
        print("  tasks       nothing recorded")
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    message = "no local ledger yet; nothing recorded"
    if args.json or args.format == "json":
        _print_json(
            {
                "ok": True,
                "command": "export",
                "config": config.as_dict(),
                "format": args.format,
                "ledger": _NOT_IN_THIS_MILESTONE,
                "message": message,
                "task_count": 0,
                "tasks": [],
            }
        )
    else:
        # An empty JSONL stream is the honest projection of an empty ledger:
        # no record is ever fabricated, and stdout stays pipeable.
        print(f"export: {message}", file=sys.stderr)
    return EXIT_OK


def cmd_reconcile(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    message = "no ledger or issue index yet; nothing to reconcile"
    if args.json:
        _print_json(
            {
                "ok": True,
                "command": "reconcile",
                "config": config.as_dict(),
                "ledger_available": False,
                "changes": [],
                "message": message,
            }
        )
    else:
        print(f"reconcile  {config.config_path}")
        print(f"  {message}")
    return EXIT_OK


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def _add_config_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        required=True,
        metavar="PATH",
        help="path to the UpstreamSync TOML configuration",
    )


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

    init_parser = sub.add_parser("init", help="write a commented example configuration (never overwrites)")
    init_parser.add_argument(
        "--repo", required=True, metavar="OWNER/REPO", help="target repository that receives issues"
    )
    init_parser.add_argument(
        "--path",
        default="upstream-sync.toml",
        metavar="PATH",
        help="destination file (default: upstream-sync.toml; must not already exist)",
    )
    init_parser.add_argument("--json", action="store_true", help="machine readable output")
    init_parser.set_defaults(func=cmd_init)

    validate_parser = sub.add_parser(
        "validate", help="strictly load a configuration file and print its effective summary"
    )
    _add_config_argument(validate_parser)
    validate_parser.add_argument("--json", action="store_true", help="machine readable output")
    validate_parser.set_defaults(func=cmd_validate)

    scan_parser = sub.add_parser(
        "scan",
        help=(
            "validate the configuration and report the scan plan; only --dry-run is available "
            "in this milestone (--apply is not yet available)"
        ),
    )
    _add_config_argument(scan_parser)
    scan_mode = scan_parser.add_mutually_exclusive_group(required=True)
    scan_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and report the plan with no network calls and no writes",
    )
    scan_mode.add_argument(
        "--apply",
        action="store_true",
        help="write issues and ledger state (not yet available in this milestone; exits 7)",
    )
    scan_parser.add_argument("--json", action="store_true", help="machine readable output")
    scan_parser.set_defaults(func=cmd_scan)

    status_parser = sub.add_parser(
        "status", help="report configured targets and recorded tasks (read-only; ledger not built yet)"
    )
    _add_config_argument(status_parser)
    status_parser.add_argument("--json", action="store_true", help="machine readable output")
    status_parser.set_defaults(func=cmd_status)

    export_parser = sub.add_parser(
        "export", help="emit recorded contract tasks for local consumers (read-only; none recorded yet)"
    )
    _add_config_argument(export_parser)
    export_parser.add_argument(
        "--format",
        choices=("jsonl", "json"),
        default="jsonl",
        help="output format (default: jsonl; an empty ledger produces zero JSONL lines)",
    )
    export_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a JSON result envelope (including an empty task list) instead of JSONL",
    )
    export_parser.set_defaults(func=cmd_export)

    reconcile_parser = sub.add_parser(
        "reconcile",
        help="compare recorded state with issues (read-only; ledger not built yet, nothing to reconcile)",
    )
    _add_config_argument(reconcile_parser)
    reconcile_parser.add_argument("--json", action="store_true", help="machine readable output")
    reconcile_parser.set_defaults(func=cmd_reconcile)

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

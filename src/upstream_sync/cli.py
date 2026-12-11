"""Command line entry point.

The CLI is the only supported integration surface.  Every command returns an
integer exit code from :mod:`upstream_sync.errors`; failures never raise out of
``main`` (so shell callers get a stable code instead of a traceback) unless
``UPSTREAM_SYNC_DEBUG`` is set.

Command surface (see ``docs/architecture.md`` for the module contract):

* ``upstream-sync contract verify|show`` — inspect the frozen contract bundle.
  ``contract verify --against DIR`` additionally proves that another vendored copy of the
  contract is byte-identical to this build's authoritative bundle (the consumer compatibility
  check).
* ``upstream-sync init`` — write a commented example configuration (never
  overwrites an existing file).
* ``upstream-sync validate`` — strictly load and validate a configuration and
  print its effective summary.
* ``upstream-sync scan`` — the scanner.  ``--dry-run`` performs the same real
  **read-only** API calls as ``--apply`` and reads an existing local ledger read-only
  (creating nothing), so the plan it prints is the plan ``--apply`` would execute.
  ``--apply`` creates issues and advances the ledger through the ordered
  ``intent -> create -> verify -> commit_cursor -> record`` protocol.  ``--baseline
  ID=SHA`` and ``--pin-head`` are the two explicit first-baseline/re-baseline
  decisions; ``--state PATH`` overrides the local ledger path (it is a usage error in
  ``state_mode = "remote"``).
* ``upstream-sync status|export|reconcile`` — the read-only local-consumer projections
  (``report.py``).  They never create an issue, a cursor, a state file or a lease: a local
  ledger is opened read-only and a missing file is "no state yet" (exit 0), while a remote
  ledger is read through ``GET`` requests only.  ``status``
  reports cursors, intents by state, records, blocked tasks and the ledger revision;
  ``export`` emits one validated contract task per line (``jsonl``) or a JSON envelope — from
  the local ledger's payload, or from the target repository issue a trusted remote record
  points at, after re-proving the whole chain (a failed check prints no task at all);
  ``reconcile`` compares the target repository's issues with the ledger and exits 6 when it
  finds drift, without ever repairing it.  ``--state PATH`` overrides the local ledger path
  for all three (it is a usage error in ``state_mode = "remote"``).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence

from . import CONTRACT_VERSION, __version__, contracts, report, runtime
from .config import Config, load_config, write_example_config
from .errors import (
    EXIT_INTERNAL,
    EXIT_OK,
    ConfigError,
    ContractError,
    UpstreamSyncError,
    UsageError,
)
from .ledger import Ledger, RemoteLedger
from .scan import ScanReport, run_scan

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
def _contract_differences(
    authoritative: contracts.ContractHashes, other: contracts.ContractHashes
) -> list[str]:
    """Describe every difference between two already-verified contract bundles.

    ``contracts.verify`` has proven that each bundle is internally consistent, so anything
    reported here is a real difference between the two trees: a file present in one but not
    the other, or the same file with different bytes.  The list is sorted and deterministic so
    the operator gets the same message for the same pair of trees.
    """
    differences: list[str] = []
    authoritative_files = set(authoritative.files)
    other_files = set(other.files)
    differences.extend(f"missing file: {name}" for name in sorted(authoritative_files - other_files))
    differences.extend(f"extra file: {name}" for name in sorted(other_files - authoritative_files))

    authoritative_sums = dict(authoritative.sums)
    other_sums = dict(other.sums)
    for name in sorted(set(authoritative_sums) | set(other_sums)):
        expected = authoritative_sums.get(name)
        actual = other_sums.get(name)
        if expected == actual:
            continue
        if expected is None:
            differences.append(f"extra manifest entry: {name}")
        elif actual is None:
            differences.append(f"missing manifest entry: {name}")
        else:
            differences.append(f"different content: {name}")
    # ``SHA256SUMS`` is not listed in itself, so the entry comparison above cannot see a
    # reordered or CRLF-rewritten manifest.  A vendored copy is byte-identical or it is not:
    # compare the manifest file itself as well.
    if (authoritative.root / contracts.SUMS_FILE).read_bytes() != (
        other.root / contracts.SUMS_FILE
    ).read_bytes():
        differences.append("different content: SHA256SUMS")
    return differences


def cmd_contract_verify(args: argparse.Namespace) -> int:
    hashes = contracts.verify(args.path)
    against = None
    if args.against is not None:
        against = contracts.verify(args.against)
        differences = _contract_differences(hashes, against)
        if differences:
            raise ContractError(
                "vendored contract is not identical to the authoritative bundle",
                detail=f"{against.root}: " + "; ".join(differences),
            )
    if args.json:
        payload = {
            "ok": True,
            "command": "contract verify",
            "contract_version": hashes.version,
            "contract_dir": str(hashes.root),
            "file_count": len(hashes.files),
            "sha256": dict(hashes.sums),
        }
        if against is not None:
            payload["against"] = {
                "contract_dir": str(against.root),
                "file_count": len(against.files),
                "identical": True,
            }
        _print_json(payload)
    else:
        print(f"contract OK  version={hashes.version}  files={len(hashes.files)}")
        print(f"directory    {hashes.root}")
        if against is not None:
            print(f"against OK   {against.root}  files={len(against.files)}")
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


def _parse_baselines(values: Sequence[str] | None) -> dict[str, str] | None:
    """Turn repeated ``--baseline ID=SHA`` values into a mapping (usage errors are exit 2)."""
    if not values:
        return None
    baselines: dict[str, str] = {}
    for value in values:
        identifier, separator, sha = value.partition("=")
        if not separator or not identifier or not sha:
            raise UsageError(
                "--baseline must be ID=SHA",
                detail=f"got {value!r}; expected --baseline example=0123456789abcdef0123456789abcdef01234567",
            )
        if identifier in baselines:
            raise UsageError(
                "--baseline was given more than once for the same upstream",
                detail=f"duplicate --baseline {identifier}=...",
            )
        baselines[identifier] = sha.strip()
    return baselines


def _cursor_text(cursor: Mapping[str, object] | None) -> str:
    if not cursor:
        return "-"
    sha = cursor.get("sha")
    event_id = cursor.get("event_id")
    position = cursor.get("position")
    if sha:
        return f"{sha} (position {position})"
    if event_id:
        return f"{event_id} (position {position})"
    return f"position {position}"


def _print_scan_report(report: ScanReport) -> None:
    mode = "apply" if report.apply else "dry-run"
    print(f"scan {mode}  {report.repository}  state={report.state_mode} ({report.state_source})")
    if report.state_source == "not-opened":
        print(
            "  ledger state  no local ledger exists yet: the dry run created nothing and every "
            "stream is planned as a first baseline (run --apply to establish cursors)"
        )
    for upstream in report.upstreams:
        head = upstream.head_sha or "-"
        print(f"  {upstream.upstream_id}  {upstream.repository}  ref={upstream.ref} ({upstream.ref_kind})")
        print(f"    head              {head}")
        for stream in upstream.streams:
            counts = (
                f"created={len(stream.created)} adopted={len(stream.adopted)} "
                f"skipped={len(stream.skipped)} blocked={len(stream.blocked)}"
            )
            before = stream.cursor_before.to_dict() if stream.cursor_before else None
            after = stream.cursor_after.to_dict() if stream.cursor_after else None
            print(
                f"    {stream.stream:<9} {stream.status:<14} anomaly={stream.anomaly or '-':<14} "
                f"{counts}  cursor={_cursor_text(before)} -> {_cursor_text(after)}"
            )
            for item in stream.blocked:
                reason = "blocked" if item.task_id is None else f"{item.task_id} ({item.reason})"
                print(f"      blocked: {reason}")
            if stream.detail:
                print(f"      {stream.detail}")
            if stream.next_action:
                print(f"      next: {stream.next_action}")
        if upstream.detail and not any(stream.detail == upstream.detail for stream in upstream.streams):
            print(f"    {upstream.detail}")
        if upstream.next_action and not any(stream.next_action for stream in upstream.streams):
            print(f"    next: {upstream.next_action}")
    summary = report.as_dict()["summary"]
    print(
        f"  result: {summary['planned']} planned, {summary['created']} created, "
        f"{summary['adopted']} adopted, {summary['blocked']} blocked, "
        f"{summary['refused']} refused  (exit {report.exit_code})"
    )


def cmd_scan(args: argparse.Namespace) -> int:
    # Validate the configuration first: a broken configuration is a usage/config
    # error (exit 2) and must be reported before any policy gate or network read.
    config = load_config(args.config)
    baselines = _parse_baselines(getattr(args, "baseline", None))
    report = run_scan(
        config,
        apply=args.apply,
        baselines=baselines,
        pin_head=args.pin_head,
        state_path=args.state,
    )
    if args.json:
        _print_json(report.as_dict())
    else:
        _print_scan_report(report)
    return report.exit_code


# --------------------------------------------------------------------------
# read-only consumer projections (status / export / reconcile)
# --------------------------------------------------------------------------
def _reject_state_option(config: Config, state_path: str | None) -> None:
    """``--state`` only names a local ledger; the remote document has a fixed location."""
    if state_path is not None and config.state_mode == "remote":
        raise UsageError(
            "--state is only valid with state_mode = 'local'",
            detail="the remote ledger lives on the upstream-state ref; its location is not configurable",
        )


def _open_read_state(config: Config, state_path: str | None, client: object | None = None) -> Ledger | None:
    """Open the configured ledger read-only; ``None`` means "no state yet"."""
    return runtime.open_ledger(config, state_path=state_path, client=client, read_only=True)


def _open_export_state(config: Config, state_path: str | None, client: object | None = None) -> Ledger | None:
    """Open the ledger ``export`` reads, without ever touching the state write token.

    ``export`` is a read-only projection and must not require (or even read) the dedicated
    ``UPSTREAM_SYNC_STATE_TOKEN``: that token exists for the ``upstream-state`` writes only
    (``runtime.open_ledger`` wires it for a mutating caller).  A remote export therefore builds
    the read-only backend on the ordinary client directly; both backends answer reads with
    ``GET`` requests only.
    """
    if config.state_mode == "remote":
        if client is None:
            raise ConfigError(
                "export from remote state requires a GitHub client",
                detail="the payload is recovered from the target repository's issues",
            )
        return RemoteLedger(client, config.repository)
    return _open_read_state(config, state_path)


def _close_ledger(ledger: Ledger | None) -> None:
    if ledger is not None:
        ledger.close()


def _short_sha(value: object) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= 12 else f"{text[:12]}…"


def _status_cursor_text(cursor: Mapping[str, object] | None, cursor_state: str) -> str:
    if cursor_state == report.CURSOR_NOT_OBSERVABLE:
        return "not observed (the default-branch ref is resolved by a scan)"
    if not cursor:
        return "none (no cursor recorded)"
    sha = cursor.get("sha")
    event_id = cursor.get("event_id")
    anchor = f"sha {_short_sha(sha)}" if sha else f"event {event_id or '-'}"
    return f"{anchor}  position {cursor.get('position')}  event {event_id or '-'}"


def _print_status(payload: Mapping[str, object]) -> None:
    print(f"status  {payload['config_path'] or '<programmatic config>'}")
    print(f"  repository        {payload['repository']}")
    print(f"  state_mode        {payload['state_mode']}")
    ledger = payload["ledger"]
    if ledger["available"]:
        print(f"  ledger            {ledger['backend']}  revision={ledger['revision']}")
    else:
        print(f"  ledger            no state yet  ({ledger['message']})")
    lease = payload["lease"]
    print(
        f"  lease             {lease['state']} (executor_mode={lease['executor_mode'] or '-'}, "
        f"execution_owner={lease['execution_owner']}, scan_owner={lease['scan_owner']})"
    )
    for upstream in payload["upstreams"]:
        print(f"  {upstream['id']}  {upstream['repository']}  ref={upstream['ref']} ({upstream['ref_kind']})")
        for stream in upstream["streams"]:
            counts = stream["intents"]
            cursor_text = _status_cursor_text(stream["cursor"], stream["cursor_state"])
            print(f"    {stream['stream']:<9} cursor {cursor_text}")
            print(
                f"      intents  pending {counts['pending']} creating {counts['creating']} "
                f"created {counts['created']} verified {counts['verified']} "
                f"abandoned {counts['abandoned']}  records {stream['records']}"
            )
            for item in stream["blocked"]:
                print(f"      blocked  {item['task_id']} ({item['reason']})")
                if item["detail"]:
                    print(f"               detail: {item['detail']}")
                print(f"               next:   {item['next_action']}")
            if stream["next_action"] and not stream["blocked"]:
                print(f"      next     {stream['next_action']}")
    for triple in payload["unconfigured_state"]:
        print(f"  unconfigured  {triple['repository']} {triple['ref']} {triple['stream']}")
    for note in payload["notes"]:
        print(f"  note  {note}")


def _print_reconcile(payload: Mapping[str, object]) -> None:
    print(f"reconcile  {payload['config_path'] or '<programmatic config>'}")
    print(f"  repository  {payload['repository']}  state_mode={payload['state_mode']}")
    checked = payload["checked"]
    print(
        f"  checked     issues={checked['issues']} task_issues={checked['task_issues']} "
        f"unparseable={checked['unparseable_issues']} records={checked['records']} "
        f"cursors={checked['cursors']}"
    )
    findings = payload["findings"]
    if not findings:
        print(f"  {payload['message']}")
        return
    print(f"  findings    {len(findings)}")
    for finding in findings:
        location = ""
        if finding["issue_number"] is not None:
            location = f" {payload['repository']}#{finding['issue_number']}"
        elif finding["task_id"]:
            location = f" {finding['task_id']}"
        print(f"    [{finding['severity']}] {finding['kind']}{location}")
        print(f"      {finding['message']}")
        print(f"      fix: {finding['suggested_action']}")
    print(f"  {payload['message']}")


def cmd_status(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _reject_state_option(config, args.state)
    ledger = _open_read_state(config, args.state)
    try:
        payload = report.status(config, ledger)
    finally:
        _close_ledger(ledger)
    if args.json:
        _print_json(payload)
    else:
        _print_status(payload)
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _reject_state_option(config, args.state)
    client = runtime.build_client() if config.state_mode == "remote" else None
    ledger = _open_export_state(config, args.state, client)
    try:
        result = report.export_tasks(config, ledger, client)
    finally:
        _close_ledger(ledger)
    if args.json or args.format == "json":
        payload = result.as_dict()
        payload["format"] = args.format
        payload["config_path"] = None if config.config_path is None else str(config.config_path)
        payload["state_mode"] = config.state_mode
        _print_json(payload)
    else:
        if result.ledger_state == report.LEDGER_NOT_INITIALISED:
            # An empty stream from a ledger that was never created is not a complete stream;
            # keep the compatible exit code (0) but say so on stderr, one line, unambiguously.
            print(
                "export: the ledger is not initialised — an empty stream here does NOT mean "
                "all tasks were processed",
                file=sys.stderr,
            )
        elif not result.tasks:
            # An empty JSONL stream is the honest projection of a recordless ledger:
            # no record is ever fabricated, and stdout stays pipeable.
            print("export: nothing recorded to export", file=sys.stderr)
        for line in result.lines():
            sys.stdout.write(line)
        if result.skipped:
            print(
                f"export: {len(result.skipped)} recorded task(s) were not exported "
                f"({', '.join(sorted({item['reason'] for item in result.skipped}))})",
                file=sys.stderr,
            )
    return EXIT_OK


def cmd_reconcile(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _reject_state_option(config, args.state)
    client = runtime.build_client() if config.state_mode == "remote" else None
    ledger = _open_read_state(config, args.state, client)
    try:
        if ledger is not None and client is None:
            client = runtime.build_client()
        payload = report.reconcile(config, ledger, client)
    finally:
        _close_ledger(ledger)
    if args.json:
        _print_json(payload)
    else:
        _print_reconcile(payload)
    return int(payload["exit_code"])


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
    verify_parser.add_argument(
        "--against",
        default=None,
        metavar="DIR",
        help=(
            "verify that another vendored copy of the contract is byte-identical to this "
            "build's authoritative bundle (same file set, same hashes); exits 3 and names "
            "every difference otherwise"
        ),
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
            "scan upstreams and turn new commits, releases and advisories into contract "
            "issues (--dry-run plans with read-only calls; --apply writes)"
        ),
    )
    _add_config_argument(scan_parser)
    scan_mode = scan_parser.add_mutually_exclusive_group(required=True)
    scan_mode.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "perform the real read-only API calls, read an existing local ledger read-only, "
            "and print the plan --apply would execute; writes no issue, cursor, state document "
            "or file"
        ),
    )
    scan_mode.add_argument(
        "--apply",
        action="store_true",
        help="create issues and advance the ledger through the ordered scan protocol",
    )
    scan_parser.add_argument("--json", action="store_true", help="machine readable output")
    scan_parser.add_argument(
        "--baseline",
        action="append",
        default=None,
        metavar="ID=SHA",
        help=(
            "explicit baseline for the upstream id (repeatable); on a stream that already has a "
            "cursor this is an explicit re-baseline and never creates tasks for the skipped "
            "history (an older sha re-plans history from it, because task ids bind the range "
            "boundaries)"
        ),
    )
    scan_parser.add_argument(
        "--pin-head",
        action="store_true",
        help=(
            "pin a stream that has no cursor (commits at head, releases at the newest release) or "
            "explicitly re-baseline an existing commits cursor after a rewrite; it never re-pins "
            "a recorded releases floor"
        ),
    )
    scan_parser.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="override the local ledger path (state_mode = local)",
    )
    scan_parser.set_defaults(func=cmd_scan)

    status_parser = sub.add_parser(
        "status",
        help=(
            "report cursors, intents, records, blocked tasks and the ledger revision "
            "(read-only; never writes, never fails on state)"
        ),
        description=(
            "Read-only projection of the scan state: per upstream/stream cursor (sha, position, "
            "event id), intents grouped by state (pending/creating/created/verified/abandoned), "
            "record count, every BLOCKED task with its reason and a suggested next action, the "
            "lease state and the ledger revision. A missing local ledger is reported as 'no state "
            "yet' (exit 0), never invented."
        ),
    )
    _add_config_argument(status_parser)
    status_parser.add_argument("--json", action="store_true", help="machine readable output")
    status_parser.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="override the local ledger path (state_mode = local only)",
    )
    status_parser.set_defaults(func=cmd_status)

    export_parser = sub.add_parser(
        "export",
        help=(
            "emit recorded contract tasks for a local consumer, one JSON object per line "
            "(read-only; only verified intents with a disposition record)"
        ),
        description=(
            "Read-only export of the recorded contract tasks of the target repository. Every "
            "line is a task payload re-validated against task.schema.json and re-identified with "
            "contracts.verify_task_identity; a payload that fails is an error (exit 3), never a "
            "silent skip. With state_mode = 'remote' the payload is recovered from the issue the "
            "verified remote record points at and the body digest, payload digest, identity and "
            "ledger revision are re-proven; any failure prints no task at all. Maintainer tasks "
            "and closed issues are skipped in this milestone and reported on stderr."
        ),
    )
    _add_config_argument(export_parser)
    export_parser.add_argument(
        "--format",
        choices=("jsonl", "json"),
        default="jsonl",
        help="output format (default: jsonl; one contract task per line, empty ledger => zero lines)",
    )
    export_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a JSON result envelope (including an empty task list) instead of JSONL",
    )
    export_parser.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="override the local ledger path (state_mode = local only)",
    )
    export_parser.set_defaults(func=cmd_export)

    reconcile_parser = sub.add_parser(
        "reconcile",
        help=(
            "compare recorded state with the target repository's issues and report drift "
            "(read-only; exits 6 on drift and never repairs it)"
        ),
        description=(
            "Read-only comparison of the ledger with every issue of the target repository (all "
            "states, complete pagination). Reports issues the ledger has no record for, records "
            "whose issue is missing or whose envelope no longer parses, records whose issue "
            "number disagrees with the issue carrying the task id, and cursors whose event has no "
            "disposition record. It never writes: drift is reported with a suggested action and "
            "the process exits 6."
        ),
    )
    _add_config_argument(reconcile_parser)
    reconcile_parser.add_argument("--json", action="store_true", help="machine readable output")
    reconcile_parser.add_argument(
        "--state",
        default=None,
        metavar="PATH",
        help="override the local ledger path (state_mode = local only)",
    )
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

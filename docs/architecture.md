# Internal architecture and module contract

This document is the **internal authority** for module boundaries. It exists so that
independent contributors can implement different slices in parallel without editing the
same file or inventing conflicting types. The *external* authority is
`contracts/issue-task/v1` (frozen, hash pinned); nothing here may contradict it.

## Layering

```
cli.py                      argument parsing, exit codes only
  └── config.py             strict TOML config → typed dataclasses
  └── github/               read/write adapter for the GitHub REST API
  └── history.py            commit graph reasoning, range fragmentation
  └── taskgen.py            contract payload construction + envelope rendering
  └── ledger/               durable progress state (SQLite and state-ref ledgers)
  └── issue_writer.py       the only module allowed to create issues
  └── report.py             status/export/JSONL projections
contracts.py                contract files, schemas, deterministic ids (authority)
errors.py                   error taxonomy and exit codes (authority)
```

Rules:

1. `contracts.py` and `errors.py` are frozen authorities. Extend them deliberately; never
   duplicate their logic elsewhere.
2. No module calls the network except `github/`. No module writes issues except
   `issue_writer.py`. No module mutates durable state except `ledger/`.
3. No module executes upstream code, shell, git hooks or arbitrary URLs.
4. Everything that can fail raises a subclass of `UpstreamSyncError`; nothing catches it
   except `cli.main`.

## Exit codes

See `errors.py`. `0` ok, `2` usage/config, `3` contract, `4` network, `5` auth, `6` state,
`7` policy, `8` internal.

## `config.py`

```toml
schema_version = "1.0.0"
repository     = "Owner/Target"       # owning/consuming repository (canonical full_name)
scan_owner     = "local"              # local | cloud | disabled
execution_owner= "disabled"           # local | cloud | disabled
priority       = "P2"                 # default priority hint
state_mode     = "local"              # local | remote
[watch]
interval_hours = 6
[[upstream]]
id         = "example"
repository = "Owner/Upstream"
ref        = "default"                # "default" or refs/heads/... or refs/tags/...
track      = ["commits", "releases", "security"]
baseline   = "explicit"               # explicit | head
```

* Unknown keys at any level, duplicate `upstream.id`, unknown `track` values, `scan_owner`
  and `execution_owner` both set to a concrete executor value, malformed repos, and refs
  that are not `default`/`refs/heads/*`/`refs/tags/*` are **rejected** (`ConfigError`).
* Dataclasses: `Config`, `WatchConfig`, `UpstreamConfig` (all frozen). `load_config(path)`
  returns `Config`; `config_path` is recorded on the object.
* `render_example_config()` produces the template used by `init`.

## `github/`

* `transport.py`: `Transport` protocol — `request(method, url, headers, body) -> Response`;
  `Response(status, headers, payload)`. The real transport is `urllib` based with retries,
  `Retry-After`, secondary-rate-limit backoff, and jitter. Tests inject a fake.
* `api.py`: `GitHubClient` with `get_repo`, `get_ref`, `get_commit`, `compare`,
  `iter_releases`, `iter_tags`, `iter_advisories`, `iter_issues`, `create_issue`,
  `ensure_labels`, `read_state_ledger`, `write_state_ledger` (CAS).
* Value objects are frozen dataclasses: `RepoInfo`, `RefInfo`, `CommitInfo`, `CompareResult`,
  `ReleaseInfo`, `TagInfo`, `AdvisoryInfo`, `IssueInfo`.
* Pagination is complete: follow `Link: rel="next"` until exhausted; never return a partial
  page silently. A truncated `compare` (fewer commits than `total_commits`) is reported as
  `truncated=True` so `history.py` can fall back to parent walking.
* Visibility is part of `RepoInfo`; `issue_writer` refuses private→public.

## `history.py`

* `is_ancestor(...)`, `plan_fragments(...) -> list[RangeFragment]` with every fragment
  `<= MAX_FRAGMENT` (250) commits and contiguous coverage; `detect_anomaly(...)` returning
  `Anomaly` with kind `force-push | history-reset | tag-move | ref-deleted | none`.
* Never advances a cursor past unverified history.

## `taskgen.py`

* `build_task(...)` → dict validated with `contracts.validate(..., "task")` and
  `contracts.verify_task_identity`.
* `event_id` shapes: `commit-range:<from>..<to>`, `release:<id>`, `security:<GHSA>@<updated_at>`,
  `history-reset:<sha>`.
* `render_issue_body(task)` → marker + fenced `json` + marker + human summary;
  `parse_issue_body(text)` reverses it with the 64 KiB / single-envelope / duplicate-key
  rules from `contracts.loads_strict`.

## `ledger/`

* `Ledger` protocol: cursor get/put, intent, record, find, list, writer lease.
* `LocalLedger` — SQLite (WAL) + transaction + OS level lock; safe for repeated runs and
  crash recovery.
* `RemoteLedger` — JSON document on the `upstream-state` ref, updated only through
  `write_state_ledger` CAS; conflicts re-read and retry a bounded number of times.
* Ordering invariant for a scan: `intent(pending)` → create issue → `verify` issue body contains
  the exact `task_id` → `commit_cursor`. A lost response leaves the intent pending; the next
  run must find the existing marker instead of re-creating.

## `issue_writer.py`

Only module that performs writes. It requires an explicit target equal to `config.repository`,
re-validates the payload against the contract, and derives labels from `task.type`.

## `report.py`

`status(config)` → dict for `--json`; `export_jsonl(config)` → iterable of contract tasks read
from the ledger/issue index. Read-only, no writes.

## Testing conventions

* `tests/` mirrors module names (`test_config.py`, `test_github_api.py`, ...).
* Network is never used in tests: `github/transport.py` fakes live in
  `tests/support/fake_github.py` and answer from an in-memory repository model.
* Every acceptance criterion in the task list maps to at least one test whose name starts
  with `test_<taskid>_` (for example `test_u03_force_push_detected`) so evidence is greppable.

## File ownership map

| Task | Owned paths |
|---|---|
| U00 | `contracts/`, `src/upstream_sync/{__init__,errors,contracts,cli,__main__}.py`, `.github/workflows/ci.yml`, `pyproject.toml`, `LICENSE`, `README.md`, `AGENTS.md`, `docs/architecture.md` |
| U01 | `src/upstream_sync/config.py`, `cli.py`, `tests/test_config.py`, `tests/test_cli.py`, `examples/` |
| U02 | `src/upstream_sync/github/`, `tests/support/fake_github.py`, `tests/test_github_*.py` |
| U03 | `src/upstream_sync/history.py`, `tests/test_history.py` |
| U04 | `src/upstream_sync/taskgen.py`, `tests/test_taskgen.py` |
| U05 | `src/upstream_sync/ledger/`, `tests/test_ledger_*.py` |
| U06 | `src/upstream_sync/issue_writer.py`, `tests/test_issue_writer.py` |
| U07 | `.github/workflows/watch.yml`, `.github/workflows/scheduler-example.yml`, `docs/workflow.md` |
| U08 | `src/upstream_sync/report.py`, `docs/local-consumer.md`, `examples/local-consumer/` |
| U09 | `docs/runbook.md`, `CHANGELOG.md`, packaging metadata, `tools/` |

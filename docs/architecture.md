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
  `<= MAX_FRAGMENT` (250) commits, contiguous coverage, oldest→newest, chained by `base_sha`.
  When the compare API is truncated the range is rebuilt by walking parents and then proved
  against `total_commits`; a walk bound fails closed instead of returning a short range.
* `detect_anomaly(...)` returns `Anomaly` with kind
  `none | first-baseline | fast-forward | force-push | history-reset | tag-move |
  ref-deleted | ref-missing | unreachable`. Undecidable ancestry is `unreachable` (blocking),
  never `fast-forward`; a 404 on a commit is never "end of history".
* `plan_fragments(baseline_sha=None)` returns `[]`: a first baseline is an explicit policy,
  never an implicit full-history scan.
* `classify_paths(...)` is a hint only — all six categories are always present so `unknown`
  cannot be implicit, and it returns no authorization verdict.

## `taskgen.py`

* `build_task(...)` → dict validated with `contracts.validate(..., "task")` and
  `contracts.verify_task_identity`. The id always comes from `contracts.compute_task_id`;
  never re-implement the hash.
* `event_id` shapes. The **canonical** key for a commit range is `commit-range:range`: that is
  what `contracts/issue-task/v1/fixtures/task.valid.json` pins and what PROTOCOL.md §幂等键
  describes (`event_key` such as `range`). The range is already bound by `from_sha` and
  `to_sha`, which are separate components of the identity hash, so putting it in the key would
  mint a second identity for the same range. Other kinds: `release:<id>`,
  `security:<GHSA>@<updated_at>`, `history-reset:<sha>`.
  `history.RangeFragment.event_id` carries a *descriptive* label
  (`commit-range:<from>..<to>`) for logs and the ledger; `taskgen.task_from_fragment`
  normalises it to the canonical key, and `build_task` rejects the descriptive spelling loudly
  instead of silently minting a second identity.
* `render_issue_body(task)` → marker + fenced `json` + marker + redacted human summary;
  `parse_issue_body(text)` reverses it with the 64 KiB / single-envelope / duplicate-key
  rules from `contracts.loads_strict`, and rejects a repository mismatch or unknown schema
  version. The body is hostile input: nothing in it may select a target, a permission or a
  command.
* `to_jsonl` / `parse_jsonl` handle the local-agent exchange format (one canonical object
  per line).
* **Point events use a synthetic anchor.** `task.schema.json` requires `upstream.to_sha` to be
  a 40-hex commit SHA, but a release, security advisory or history-reset event has no commit
  range. Such events therefore set `from_sha: null` and a **derived** `to_sha` —
  `point_event_anchor(event_kind, event_key) = sha256(canonical-json([kind, key]))[:40]` — so
  that identity depends only on the event, never on what a scan happened to observe. A
  caller-supplied or observed anchor is rejected. This is an implementation note, not a change
  to the contract: event identity is still bound by `event_kind` + `event_key`, and the
  synthetic value is never fetched, resolved or shown as a real commit.
* **A re-observed event with changed content stays the same identity.** If a release is edited
  so that its payload differs while `event_kind` + `event_key` are unchanged, the task id is
  unchanged too, and the ledger must report `BLOCKED` ("same id, different content" —
  PROTOCOL.md §幂等键). Do not invent a discriminator suffix such as `release:<id>@<instant>`:
  the frozen contract names the release ID as the key, and the other two projects consume it.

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
* Network is never used in tests: the transport fake lives in `tests/support/fake_github.py`
  and answers from an in-memory repository model; `tests/support/gitgraph.py` builds a
  synthetic commit DAG on top of it.
* Repository-wide hygiene is asserted by tests, not by convention alone:
  `tests/test_repo_hygiene.py` (contract files must have `git check-attr text = unset`, no
  private material tracked, `.agent-local/` ignored), `tests/test_workflows.py` (workflow YAML
  parses, jobs declare `runs-on`/`steps`, `permissions` explicit, actions pinned to full
  commit SHAs) and `tests/test_secrets_hygiene.py` (no credential-shaped string anywhere in
  the Python tree).
* Every acceptance criterion in the task list maps to at least one test whose name starts
  with `test_<taskid>_` (for example `test_u03_force_push_detected`) so evidence is greppable.

## File ownership map

| Task | Owned paths |
|---|---|
| U00 | `contracts/`, `src/upstream_sync/{__init__,errors,contracts,cli,__main__}.py`, `.github/workflows/ci.yml`, `pyproject.toml`, `LICENSE`, `README.md`, `AGENTS.md`, `docs/architecture.md`, `tests/test_repo_hygiene.py`, `tests/test_workflows.py` |
| U01 | `src/upstream_sync/config.py`, `cli.py`, `tests/test_config.py`, `tests/test_cli.py`, `examples/` |
| U02 | `src/upstream_sync/github/`, `tests/support/fake_github.py`, `tests/test_github_*.py`, `tests/test_secrets_hygiene.py` |
| U03 | `src/upstream_sync/history.py`, `tests/support/gitgraph.py`, `tests/test_history.py` |
| U04 | `src/upstream_sync/taskgen.py`, `tests/test_taskgen.py`, `tests/support/taskgen_fixtures.py` |
| U05 | `src/upstream_sync/ledger/`, `tests/test_ledger_*.py` |
| U06 | `src/upstream_sync/issue_writer.py`, `tests/test_issue_writer.py` |
| U07 | `.github/workflows/watch.yml`, `.github/workflows/scheduler-example.yml`, `docs/workflow.md`, `tests/test_workflow_contract.py` |
| U08 | `src/upstream_sync/report.py`, `docs/local-consumer.md`, `examples/local-consumer/`, `tests/test_report.py` |
| U09 | `docs/runbook.md`, `CHANGELOG.md`, packaging metadata, `tools/`, `examples/` (docs only) |

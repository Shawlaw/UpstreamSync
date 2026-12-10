# Internal architecture and module contract

This document is the **internal authority** for module boundaries. It exists so that
independent contributors can implement different slices in parallel without editing the
same file or inventing conflicting types. The *external* authority is
`contracts/issue-task/v1` (frozen, hash pinned); nothing here may contradict it.

## Layering

```
cli.py                      argument parsing, exit codes only
  └── config.py             strict TOML config → typed dataclasses
  └── runtime.py            builds the client + ledger a command needs (and nothing else)
  └── scan.py               scan orchestration: plan → write → verify → commit → record
  └── github/               read/write adapter for the GitHub REST API
  └── history.py            commit graph reasoning, range fragmentation
  └── taskgen.py            contract payload construction + envelope rendering
  └── ledger/               durable progress state (SQLite and state-ref ledgers)
  └── issue_writer.py       the only module allowed to create issues
  └── report.py             status/export/reconcile projections (read-only)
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
5. A read-only command never opens a ledger for writing: `runtime.open_ledger(..., read_only=True)`
   is the only way `status`/`export`/`reconcile` and `scan --dry-run` read durable state, and the
   read-only ledger refuses every mutating call (see `ledger/` below).

## Exit codes

See `errors.py`. `0` ok, `2` usage/config, `3` contract, `4` network, `5` auth, `6` state,
`7` policy, `8` internal.

## `config.py`

```toml
schema_version = "1.0.0"
repository     = "Owner/Target"       # owning/consuming repository (canonical full_name)
scan_owner     = "local"              # local | cloud | disabled -- who scans the upstreams
execution_owner= "local"              # local | cloud | disabled -- who may claim the queue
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

* `scan_owner` and `execution_owner` are **independent roles** (`local | cloud | disabled`
  each): the scanner of the upstreams and the consumer of the task queue. Every one of the nine
  combinations is a valid configuration — a cloud scanner with a local executor is a supported
  topology. The scan policy gate reads only `scan_owner`; the example consumer's claim
  authorization reads only `execution_owner`; the ledger's writer lock/lease keeps two
  uncoordinated scanners apart.
* Unknown keys at any level, duplicate `upstream.id`, unknown `track` values, malformed repos,
  and refs that are not `default`/`refs/heads/*`/`refs/tags/*` are **rejected**
  (`ConfigError`).
* Dataclasses: `Config`, `WatchConfig`, `UpstreamConfig` (all frozen). `load_config(path)`
  returns `Config`; `config_path` is recorded on the object.
* `render_example_config()` produces the template used by `init`.

## `runtime.py`

`runtime.py` is the composition root for the commands: it turns a validated `Config` into the
collaborators a command needs, so `cli.py` stays argument parsing and `scan.py` stays
orchestration.

* `build_client()` resolves credentials (`GITHUB_TOKEN`, then `GH_TOKEN`, then the GitHub CLI
  token) and constructs the one `GitHubClient`. Tests monkeypatch this single seam, which is why
  no command has its own transport construction.
* `open_ledger(config, state_path=None, client=None, read_only=False)` picks the backend from
  `config.state_mode`: the SQLite ledger for `local`, the `upstream-state` document ledger for
  `remote`. A read-only open of a missing local ledger returns `None` ("no state yet"); a
  mutating open creates it.
* `state_path(config)` is the only place the `<config dir>/.upstream-sync/ledger.sqlite`
  convention lives; `--state PATH` overrides it and is rejected in `state_mode = "remote"`.
* The remote-state token (`UPSTREAM_SYNC_STATE_TOKEN`, injected by the reusable workflow) is
  used for the ledger client only; repository reads and issue writes keep the normal client.

## `scan.py`

`scan.py` owns the ordered scan protocol; it is the only caller of the ledger driver and the
issue writer.

* `run_scan(config, apply, baselines, pin_head, state_path, client=None)` returns a `ScanReport`
  (frozen dataclasses, `as_dict()` for `--json`) and never raises for a per-stream block: a
  `BLOCKED` stream is data in the report plus exit code `6`.
* Order per stream: plan (read-only) → `intent(pending)` → create → verify the issue body carries
  the exact task id → commit cursor → record disposition. `--dry-run` performs the same reads
  (including a read-only ledger open) and reports the same plan, writing nothing.
* `--baseline ID=SHA` and `--pin-head` are the two explicit first-baseline / re-baseline
  decisions; an anomaly (`force-push`, `history-reset`, `tag-move`) becomes exactly one
  `history-reset` task and the cursor deliberately does not advance.
* Short machine reasons in the report: `repository-renamed`, `ref-missing`, `ref-unreadable`,
  `advisory-api-inaccessible`, `unreachable`, `ref-deleted`, `rebaseline-required`, plus the
  ledger block reasons (`content-changed`, `create-outcome-unknown`, `verify-failed`,
  `issue-not-visible`, ...). A reason is never silently dropped: a `BLOCKED` stream keeps the
  cursor where it was, so the next run replans the same event instead of skipping it.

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
  crash recovery. Its schema is versioned (`SCHEMA_VERSION = 5`); a store written by a newer
  build is refused and an older one is migrated forward inside one transaction.
* `RemoteLedger` — JSON document on the `upstream-state` ref, updated only through
  `write_state_ledger` CAS; conflicts re-read and retry a bounded number of times. Its document
  schema (`DOCUMENT_SCHEMA_VERSION = "4"`) is upgraded in memory on read and written back on
  the next mutation; unknown versions are refused instead of guessed.
* **Read-only mode.** `LocalLedger(path, read_only=True)` opens an existing store with SQLite's
  `mode=ro` (plus `immutable=1` only when no WAL sidecar exists), creates no directory, file or
  lock, runs no migration and claims no session, and refuses every mutating method with
  `StateError` (exit 6). A missing file is an error at this layer; `runtime.open_ledger`
  translates it to the "no state yet" semantics the read-only commands document. This is what
  lets `scan --dry-run`, `status`, `export` and `reconcile` share the writer's ledger without
  disturbing it.
* **`executor_mode` is the scanner/ledger fence.** The store records which *ledger writer kind*
  owns it (`local` for the SQLite store, `cloud` for the remote document) and refuses a re-open
  in the other mode, so two scanners cannot share one ledger unannounced. It is unrelated to the
  configured executor role (`execution_owner`) and to the consumer's claim leases, which live in
  a separate claim store owned by the executor.
* Ordering invariant for a scan: `intent(pending)` → create issue → `verify` issue body contains
  the exact `task_id` → `commit_cursor`. A lost response leaves the intent pending; the next
  run must find the existing marker instead of re-creating.
* `docs/upgrading.md` is the operator-facing companion: schema versions, what each migration
  added, and what is refused instead of migrated.

## `issue_writer.py`

The only module that performs writes. It requires an explicit target equal to
`config.repository`, re-validates the payload against the contract, derives labels from
`task.type`, searches for an existing marker before creating (closed issues and pagination
included), and reads the new issue back to prove the exact `task_id` is present. An ambiguous
create outcome is reported `BLOCKED` (`create-outcome-unknown`) instead of retried, because a
blind resend duplicates an issue.

## `report.py`

The read-only local-consumer projections.

* `status(config, ledger)` → dict (`status --json`): cursors, intents by state, records, every
  BLOCKED task with a reason and a suggested next action, the lease facts that are observable,
  the ledger revision and the configured-but-unobserved state.
* `export_tasks(config, ledger, client=None)` → recorded contract tasks (JSONL or JSON
  envelope). Only verified intents with a disposition record are exported; every payload is
  re-validated and its identity recomputed. A local ledger supplies the payload from the intent;
  a remote ledger supplies only digests, so the payload is recovered from the recorded issue and
  the whole chain (issue association, body digest, envelope, digest, identity, one ledger
  revision) is re-proven — any failure is fatal and prints no task stream. Maintainer tasks,
  foreign-repository payloads, unverified intents and closed issues are reported as skipped,
  never silently dropped.
* `reconcile(config, ledger, client)` → drift findings (`issue-without-record`,
  `record-issue-missing`, `record-envelope-invalid`, `record-without-issue-reference`,
  `record-issue-mismatch`, `task-id-duplicated`, `cursor-without-record`), each with a suggested
  action. It exits `6` on drift and never repairs it.

All three are read-only: they open the ledger through `runtime.open_ledger(..., read_only=True)`
(or, for a remote export, the same `RemoteLedger` on the ordinary read client so the state
**write** token is never touched), make no GitHub write, and never take a writer lease (a
projection must not make a concurrent `scan --apply` fail).

## Testing conventions

* `tests/` mirrors module names (`test_config.py`, `test_github_api.py`, ...).
* Network is never used in tests: the transport fake lives in `tests/support/fake_github.py`
  and answers from an in-memory repository model; `tests/support/gitgraph.py` builds a
  synthetic commit DAG on top of it.
* Repository-wide hygiene is asserted by tests, not by convention alone:
  `tests/test_repo_hygiene.py` (contract files must have `git check-attr text = unset`, no
  private scratch material tracked, the local scratch directory ignored),
  `tests/test_workflows.py` (workflow YAML parses, jobs declare `runs-on`/`steps`,
  `permissions` explicit, actions pinned to full commit SHAs) and
  `tests/test_secrets_hygiene.py` (no token-shaped string anywhere in the Python tree).
* `tests/test_public_docs.py` fails CI on internal material. Hard markers (private task files,
  agent names, model/route names, host paths and notes meant only for the operator) are checked
  in every scanned file — `docs/`, `examples/`, `src/`, `tests/`, the workflow files and the root
  documents — while internal task ids and review labels are forbidden only in the public-facing
  set (`README.md`, `CHANGELOG.md`, `AGENTS.md`, `docs/**`, `examples/**`,
  `.github/workflows/**`). Source and test modules keep their historical task-label comments;
  the marker list, the two hygiene guards and the CI audit step are exempt from the hard markers
  because their job is to name that material.
* Packaging is asserted by `tests/test_release_tools.py` (deterministic SBOM, clean-tree rule,
  pin block and lock validation); the fresh-install proof is `python tools/release.py verify
  --dir dist`, run by the `release` job in CI and documented in `docs/PINS.md`.
* Emphasis is on behaviour-level test names (`test_force_push_detected`,
  `test_scan_apply_records_before_cursor`), so the coverage of a rule is greppable from the test
  name alone; no private tracker is needed to read the suite.

## File ownership map

Every path below has exactly one owner, so a change can be reviewed against the module it
belongs to instead of against a person. "Owner" means the component that must be consulted, not
an access restriction.

| Component | Owned paths |
|---|---|
| Contract authority | `contracts/`, `src/upstream_sync/{errors,contracts}.py`, `tests/test_contracts.py` |
| Repository governance | `.github/workflows/ci.yml`, `pyproject.toml`, `uv.lock`, `LICENSE`, `AGENTS.md`, `docs/architecture.md`, `tests/test_repo_hygiene.py`, `tests/test_workflows.py` |
| Configuration and CLI | `src/upstream_sync/{__init__,__main__,cli,config}.py`, `tests/test_config.py`, `tests/test_cli.py`, `examples/upstream-sync.toml` |
| GitHub adapter | `src/upstream_sync/github/`, `tests/support/fake_github.py`, `tests/test_github_*.py`, `tests/test_secrets_hygiene.py` |
| History | `src/upstream_sync/history.py`, `tests/support/gitgraph.py`, `tests/test_history.py` |
| Task generation | `src/upstream_sync/taskgen.py`, `tests/test_taskgen.py`, `tests/support/taskgen_fixtures.py` |
| Ledger | `src/upstream_sync/ledger/`, `tests/test_ledger_local.py`, `tests/test_ledger_readonly.py`, `tests/test_ledger_recovery.py`, `tests/test_ledger_remote.py` |
| Issue writer | `src/upstream_sync/issue_writer.py`, `tests/test_issue_writer.py` |
| Scan pipeline and runtime | `src/upstream_sync/scan.py`, `src/upstream_sync/runtime.py`, `tests/test_scan.py`, `tests/test_runtime.py` |
| Workflow | `.github/workflows/watch.yml`, `.github/workflows/self-test.yml`, `examples/workflows/scheduler-caller.yml`, `examples/self-test.toml`, `docs/workflow.md`, `tests/test_workflow_contract.py` |
| Local consumer | `src/upstream_sync/report.py`, `docs/local-consumer.md`, `examples/local-consumer/`, `tests/test_report.py`, `tests/test_local_consumer.py` |
| Release readiness | `README.md`, `CHANGELOG.md`, `docs/{runbook,upgrading,error-handling,PINS,design,security}.md`, `examples/tools.lock.toml`, `tools/`, `tests/test_release_tools.py`, `tests/test_public_docs.py`, `tests/test_documented_commands.py`, the `version` field of `pyproject.toml`, the `release` job in `.github/workflows/ci.yml`, and `contract verify --against` in `cli.py` |

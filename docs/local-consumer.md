# Local consumer integration (`status`, `export`, `reconcile`)

This document is the reference for the three **read-only** commands a local consumer uses to
pick up the tasks UpstreamSync filed, plus the compatibility contract with any local executor.
The step-by-step runbook (installation, private-repository configuration, Windows Task
Scheduler / cron, the consumer loop, executor migration) lives next to the example:
[`examples/local-consumer/README.md`](../examples/local-consumer/README.md).

UpstreamSync itself never executes a task: it scans upstream repositories, files
contract-checked issues and records durable state. Whoever implements the task — a human, a
local agent loop, an existing Dispatcher — consumes the two artefacts described below. The
model/execution step is explicitly **out of scope** for this tool.

## The three commands

| command | purpose | writes | exit codes |
|---|---|---|---|
| `upstream-sync status --config PATH [--json] [--state PATH]` | project the recorded state (cursors, intents, records, blocks, revision) | nothing | `0`; `2` bad config/usage; `4`/`5` network/auth while reading the remote state ref (`state_mode = "remote"`); `6` unreadable/corrupt ledger |
| `upstream-sync export --config PATH --format jsonl\|json [--state PATH]` | emit the recorded contract tasks for a consumer | nothing | `0` (skip categories are reported on stderr/`skipped`); `2` bad config/format; `3` a recorded issue/payload/envelope/identity/digest fails a contract check; `4`/`5` network/auth while reading the remote state ref or the target's issues; `6` a recorded issue is missing, the ledger changed under the export, or the ledger is unreadable/corrupt |
| `upstream-sync reconcile --config PATH [--json] [--state PATH]` | compare the target repository's issues with the ledger, report drift | nothing | `0` no drift; `2` bad config/usage; `4`/`5` network/auth; `6` drift found, or an unreadable/corrupt ledger |

Exit codes are the `upstream_sync.errors` taxonomy: `0` ok, `2` usage/config, `3` contract,
`4` network, `5` auth, `6` state/BLOCKED, `7` policy, `8` internal.

Credentials, per command:

| command | what it needs |
|---|---|
| `status`, `export` (`state_mode = "local"`) | nothing — they read the local SQLite ledger |
| `status`, `export` (`state_mode = "remote"`) | **read** access to the target: the `upstream-state` document and, for `export`, every issue (`GET /repos/<target>/issues?state=all`). The token needs `Contents: read`: if the state document is absent and the contents root is unreadable, the command exits `5` instead of reporting an empty ledger (only a repository that GitHub reports as empty, `size == 0`, is trusted without that check) |
| `reconcile` | **read** access to the target's issues (all states, paginated) |
| `scan --apply` | read access to every upstream + `issues: write` on the target |

A local consumer therefore needs no token for `status`/`export` in `state_mode = "local"`, but the
drift gate, the scanner and every remote-state command do. No read-only command ever needs (or
reads) the dedicated `UPSTREAM_SYNC_STATE_TOKEN`: that token only authorizes the
`upstream-state` **writes** of a scan.

All three:

* open the configured ledger with `read_only=True` and treat a missing local file as **"no state
  yet"** (exit `0`, nothing created) — they never create a ledger, a cursor, an issue or a lock;
  a remote ledger is read through `GET` requests only;
* make no GitHub write at all; `reconcile` and a remote `export` only perform `GET`s (one fully
  paginated `GET /repos/<target>/issues?state=all`, plus the `upstream-state` read);
* print machine-readable JSON with `--json` (or `--format json`) and a short human summary
  otherwise. Human output goes to stdout; diagnostics and export skip notices go to stderr, so
  `export --format jsonl` stays pipeable. A failed export prints **no task at all**;
* accept `--state PATH` to read a local ledger outside `<config dir>/.upstream-sync/`. In
  `state_mode = "remote"` that option is a usage error (`2`): the state ref has one location.

`reconcile` reports drift and **never repairs it** (progress is only advanced by an explicit
operator action). It is the command a cron job should gate on: a non-zero exit (specifically `6`)
means a human has to look.

## `status --json` shape (report version 1.0.0)

```json
{
  "report_version": "1.0.0",
  "command": "status",
  "ok": true,
  "repository": "Owner/Target",
  "config_path": "C:\\work\\upstream-sync.toml",
  "state_mode": "local",
  "scan_owner": "local",
  "execution_owner": "local",
  "ledger": {
    "available": true,
    "backend": "local-sqlite",
    "executor_mode": "local",
    "revision": 12,
    "message": null,
    "state": "ready"
  },
  "lease": {
    "observable": false,
    "state": "not-observable",
    "held": null,
    "executor_mode": "local",
    "execution_owner": "local",
    "scan_owner": "local",
    "message": "..."
  },
  "upstreams": [
    {
      "id": "example",
      "repository": "Owner/Upstream",
      "ref": "refs/heads/main",
      "ref_kind": "branch",
      "streams": [
        {
          "stream": "commits",
          "ref": "refs/heads/main",
          "observed": true,
          "cursor": {"repo": "...", "ref": "...", "stream": "commits", "sha": "<40-hex>",
                     "event_id": "commit-range:range", "position": 3,
                     "updated_at": "...", "digest": "<64-hex>"},
          "cursor_state": "recorded",
          "intents": {"pending": 0, "creating": 0, "created": 0, "verified": 2, "abandoned": 1},
          "unrecorded_verified": 0,
          "records": 2,
          "blocked": [
            {"task_id": "task-...", "event_id": "commit-range:range", "reason": "content-changed",
             "detail": "local-only human detail", "next_action": "..."}
          ],
          "next_action": "..."
        }
      ]
    }
  ],
  "unconfigured_state": [{"repository": "...", "ref": "...", "stream": "..."}],
  "totals": {
    "upstreams": 1, "streams": 3,
    "intents": {"pending": 0, "creating": 0, "created": 0, "verified": 2, "abandoned": 1},
    "records": 2, "blocked": 1, "unconfigured_streams": 0
  },
  "notes": ["..."]
}
```

Field notes:

* `ledger.revision` is the store's monotone mutation counter — the cheapest way to tell whether
  a scan changed anything.
* `ledger.state` is the machine-readable read outcome, exactly one of `not-initialised` (no
  local ledger file / no remote `upstream-state` document; `available` is `false` there),
  `empty` (initialised, but no intents and no records — cursors may exist) or `ready` (at least
  one intent or record). **Only `ready` may be consumed as a complete projection.** `empty` and
  `not-initialised` are not "everything was processed"; the difference is whether a durable
  ledger exists at all. A **read failure is not a state**: the command exits `4` (network), `5`
  (authentication) or `6` (corrupt/unreadable state) with the error envelope and no status
  document, so a permission problem can never look like an empty task queue.
* `cursor_state` is `recorded`, `none` (we could ask, there is no cursor) or `not-observable`.
  The last one only occurs for `ref = "default"`: the branch name is resolved by a scan, so a
  ledger that has rows for the upstream teaches the projection the real ref, and one that does
  not cannot be queried. It is reported as unobservable rather than as "no progress".
* `lease.state` is always `not-observable` in this milestone. Writer leases are only readable
  by the writer holding them (the ledger protocol has no lease read), and a read-only
  projection must not take the writer lock — doing so could make a concurrent `scan --apply`
  fail. The projection therefore reports the coordination facts it can prove (`executor_mode`,
  the configured owners) and never guesses liveness. A `scan` run reports live lease state
  (`took_over`) itself.
* `ledger.executor_mode` is the **ledger writer kind** (`local` SQLite or `cloud` the remote
  `upstream-state` document), asserted by the scan driver so two scanners cannot share one
  ledger unannounced. It is the *scanner/ledger* fence and is unrelated to `execution_owner`
  and to the consumer's claim leases.
* `scan_owner` and `execution_owner` are independent roles, so `notes` reports their
  consequences separately: a `cloud` `execution_owner` produces the executor note, a `cloud`
  `scan_owner` produces a scanner note ("a local `scan --apply` is refused; use the reusable
  workflow"), and neither implies the other.
* `blocked[].detail` is the local-only human explanation of a BLOCKED intent. The remote
  `upstream-state` document never contains it, and `next_action` is the machine-readable
  suggestion derived from the block reason.
* `unconfigured_state` lists `(repository, ref, stream)` triples the ledger holds that the
  configuration no longer covers — usually an upstream that was removed from the config. It is
  informational, not drift (nothing in the issue tracker changed).

## `export` shape

`--format jsonl` (default) writes **one canonical JSON object per line** — the exact contract
task payload, in ledger order. `--format json` / `--json` writes an envelope:

```json
{
  "report_version": "1.0.0",
  "command": "export",
  "ok": true,
  "repository": "Owner/Target",
  "format": "json",
  "config_path": "...",
  "state_mode": "local",
  "ledger_available": true,
  "ledger_state": "ready",
  "task_count": 1,
  "tasks": [{"schema_version": "1.0.0", "task_id": "task-...", "...": "..."}],
  "skipped_count": 0,
  "skipped": []
}
```

`ledger_state` uses the same vocabulary as `status` (`not-initialised` / `empty` / `ready`);
only `ready` may be consumed as a complete task stream. `ledger_available` is `false` exactly
when `ledger_state` is `not-initialised` (the local file is absent or the remote document does
not exist), matching `ledger.available` in `status --json`; it is `true` for `empty` and
`ready`. In JSONL mode a ledger that was never initialised prints one stderr line and keeps the
compatible exit code `0`:

```
export: the ledger is not initialised — an empty stream here does NOT mean all tasks were processed
```

What "recorded" means here — deliberately narrow:

1. a **disposition record** exists for the task id (the scan wrote it after the issue was
   created and verified), **and**
2. the intent it belongs to is still `verified`, **and**
3. the payload still hashes to the digest the intent recorded — for a local ledger the payload
   is the stored one; for a remote ledger it is recovered from the recorded issue and the whole
   chain below must pass.

Only then is the payload re-validated against
`contracts/issue-task/v1/task.schema.json` and re-identified with
`contracts.verify_task_identity` (the id is recomputed from the payload, never trusted from the
store), and emitted. A payload that fails either check is an error (exit `3`), never a silent
skip. Everything is fetched and verified **into memory first**: a failure prints no task on
stdout, so a downstream never sees a partial stream it could mistake for a complete success.

Four recorded tasks are reported in `skipped` instead of exported (exit code unchanged, and
reported on stderr / in the JSON `skipped` list — never silently):

| skip reason | meaning |
|---|---|
| `maintainer-source` | a manually filed task: its identity needs a trusted key this milestone does not have. The limitation is documented, not hidden. |
| `foreign-repository` | the payload targets another repository than `config.repository`; handing it to this consumer would cross a repository boundary. |
| `intent-not-verified` | the record's intent is no longer `verified` (for example a `content-changed` block). Handing it off would bypass the block. |
| `issue-closed` | the recorded issue is closed. A closed task is not re-executed (the issue writer never closes issues itself, so a human closed it). |

### `export` from `state_mode = "remote"`

The remote `upstream-state` document stores public metadata only — per intent: `task_id`,
`event_id`, `payload_digest`, `state`, `created_at`, `issue_number`, `issue_url`, `verified_at`
and `body_digest` (`digest_text` of the issue body the trusted scanner verified). **No payload is
copied into the remote document.** `export` recovers each payload from the target repository
issue the trusted record points at and proves the following chain, in order; any failure is
fatal for the export (never a skipped line):

1. the record's intent exists, is `verified` and carries `verified_at` and `body_digest`;
2. the issue number the record points at exists in a **complete** issue walk of the target (all
   states, every page, pull requests excluded) — a **missing issue is an error**, not a skip.
   The record's evidence is the carrier; the intent's issue fields are bookkeeping and are never
   used to locate the issue;
3. the issue's URL is exactly `https://github.com/<target>/issues/<recorded number>` (fixed host,
   `/issues/` segment, the recorded number, no query/fragment; the repository is compared
   case-insensitively like GitHub's own canonical name). A foreign host or a `/pull/<n>` URL is a
   fatal association error;
4. `digest_text(issue.body)` equals the recorded `body_digest` — this detects every edit and
   tamper of the body, inside or outside the envelope;
5. the body parses with `taskgen.parse_issue_body` (one envelope, 64 KiB limit, duplicate keys
   rejected);
6. the source/repository filters of the local path apply (`maintainer-source` and
   `foreign-repository` skip, an unknown source is an error);
7. `payload_digest(payload)` equals the recorded `payload_digest`;
8. `contracts.validate(payload, "task")`, `contracts.verify_task_identity(payload)` and
   `payload["task_id"] == record.task_id` hold.

Failure classes: exit `6` (`StateError`) for a missing/moved issue, an issue that is not the
canonical target issue, or a ledger that changed under the export; exit `3` (`ContractError`) for
an envelope, schema, identity or digest mismatch. Error details name the task id and the failed
check and never echo an issue body.

Two read-side limits are documented rather than hidden:

* **An absent remote document exports as an empty success (exit `0`), but it is reported as
  `ledger_available: false` / `ledger_state: "not-initialised"` and, in JSONL mode, with the
  stderr warning above.** On a readable non-empty repository this is the documented "no state yet"
  case; it is not proof that the remote ledger records no tasks. A missing document on a non-empty
  repository whose contents root the token cannot read is exit `5`. A repository GitHub reports
  with `size == 0` is trusted without the readability probe (documented in
  `src/upstream_sync/github/api.py`), so an empty stream there is the documented no-state case
  rather than a readability guarantee.
* **The state ref itself is trusted state; the integrity checks cover the record, not intent
  bookkeeping.** Every record's `evidence` map is re-hashed with the same canonical digest function
  the writer used on **every** remote read (open, read-only open, and the re-read a CAS retry
  performs); a hand-edited `evidence.issue_number` is a `StoreCorruptionError` (exit `6`) naming
  the task id — never a repair, migration or silent skip. An editor who changes the evidence
  **and** consistently recomputes both declared digests produces a different, internally
  consistent document no reader can tell from a legitimately written one: that is why write
  access to the `upstream-state` ref (the state token) is the trust boundary. Intent entries are
  not digest-signed as a whole — their `issue_number`/`issue_url` are verification bookkeeping,
  and a remote `export` never uses them to locate the carrier (the record's evidence is the
  carrier); the issue URL and body-digest checks refuse a wrong carrier, so they cannot redirect
  a task.

A record whose issue is closed is the `issue-closed` skip; a second issue that happens to carry
the same task id, or a forged envelope nobody recorded, is **ignored** by `export` (reporting it
is `reconcile`'s job). The remote document is one snapshot: if its `revision` moves while the
export reads (`list_records`/intents, the issue walk, then the revision again), the export
restarts and proves everything against the new revision — at most three attempts, then a
retryable exit `6` ("the ledger changed during export; run again"). Two revisions are never
mixed. That snapshot is assembled from independent `GET`s and bracketed by the monotonic
`revision` (which moves on ledger content mutations); a writer **lease** taken while the export
runs does not move it and is explicitly not claimed to be observable here — the consumer
re-verifies task state and the lease at claim time. The bracket assumes read monotonicity, while
the contents API is eventually consistent (`src/upstream_sync/ledger/remote.py` says so), so it is
a best-effort detection of a concurrent writer rather than a transaction; each task is still
anchored by its own recorded digests, and a moved revision simply restarts the export.

**The issue state is evaluated at export time, not at claim time.** An issue closed between the
`export` and the consumer's claim is still claimable from that stale pipe: the consumer re-checks
the trusted ledger, the payload digest and the claim lease at claim time, but it makes no issue
call, and `issue-closed` is an export-only skip. If your workflow can close an issue while a
consumer pipe is in flight, have the executor check the issue state before starting work (or
re-export immediately before claiming).

A remote export needs only **read** access (`GITHUB_TOKEN`): the target's state ref and its
issues. It never requires, and never reads, `UPSTREAM_SYNC_STATE_TOKEN`; a recording transport
in the test suite pins the request methods to `GET`.

## `reconcile` shape

```json
{
  "report_version": "1.0.0",
  "command": "reconcile",
  "ok": false,
  "exit_code": 6,
  "repository": "Owner/Target",
  "config_path": "...",
  "state_mode": "local",
  "ledger": {"available": true, "backend": "local-sqlite", "executor_mode": "local",
             "revision": 12, "message": null, "state": "ready"},
  "checked": {"issues": 4, "task_issues": 3, "unparseable_issues": 1, "records": 3, "cursors": 1},
  "findings": [
    {
      "kind": "issue-without-record",
      "severity": "error",
      "task_id": "task-...",
      "issue_number": 7,
      "recorded_issue_number": null,
      "event_id": null,
      "message": "Owner/Target#7 carries task-... but the ledger has no record of it",
      "suggested_action": "inspect the issue: ..."
    }
  ],
  "summary": {"findings": 1, "by_kind": {"issue-without-record": 1}, "by_severity": {"error": 1}},
  "message": "1 drift finding(s); reconcile never repairs them"
}
```

Finding kinds (each finding has `severity` `error` or `warning`; any finding exits `6`):

| kind | severity | what it means |
|---|---|---|
| `issue-without-record` | `warning` when the ledger has an intent for the task id (crash window between verify and record — `scan --apply` recovers it), `error` when the task id is unknown to the ledger | an issue carries a task id the ledger has no **disposition record** for |
| `record-issue-missing` | error | a record points at an issue number the tracker does not return |
| `record-envelope-invalid` | error | the issue a record points at exists but no longer parses to that task id (edited/plain body) |
| `record-without-issue-reference` | error | a record carries neither `issue_number` nor `issue_url` evidence (reported even when some issue carries the task id: the record itself is unverifiable) |
| `record-issue-mismatch` | error | the task id is carried by a different issue than the one the record points at |
| `task-id-duplicated` | error | more than one issue carries the same task id |
| `cursor-without-record` | error | a cursor at position `>= 1` points at an event id no disposition record accounts for |

Enumeration details:

* every issue of `config.repository` is read in **all** states (closed ones included) with
  complete pagination; pull requests are ignored (the REST issues list includes them, but a PR
  is never a task issue);
* issue bodies are parsed only through the authoritative
  `taskgen.parse_issue_body` (one fenced envelope inside one marker pair, 64 KiB limit,
  duplicate keys and unknown versions rejected), and only for the configured target
  repository. Anything that does not parse is inert: it can never become identity,
  instruction or permission;
* a maintainer task's envelope cannot be identity-verified without a trusted key, so it is
  treated as an unparseable body and is only reported when a ledger record points at it;
* a cursor at **position 0** is a baseline marker (`scan --apply --pin-head` pins a first
  baseline or the releases floor there with no disposition record), so it is never drift; real
  event cursors are numbered from `cursor.position + 1` and are `>= 1`;
* a verified intent without its disposition record is a real gap (the crash window between
  `verify` and `record`): it is reported as an `issue-without-record` **warning** whose
  suggested action is "run `scan --apply`; it recovers the lost disposition record" — the drift
  gate stays red (`6`) rather than hiding it.

## Compatibility with a local executor (including an existing Dispatcher)

The consumer hands off exactly **two public artefacts**, and nothing else:

1. the contract task payload — `task.schema.json`, identical to what `export --format jsonl`
   produced and re-validated by the consumer;
2. a **hand-off snapshot** that validates against `state.schema.json`
   (`contracts/issue-task/v1/state.schema.json`):

```json
{
  "schema_version": "1.0.0",
  "task_id": "task-...",
  "repository": "Owner/Target",
  "issue_number": 7,
  "state": "CLAIMED",
  "revision": 1,
  "executor": "local",
  "lease_owner": "local-1",
  "lease_until": "2026-12-08T12:00:00Z",
  "base_sha": "<the upstream to_sha of the range>",
  "head_sha": null,
  "round": 0,
  "attempt": 1,
  "next_eligible_at": "2026-12-08T12:00:00Z",
  "reason": "",
  "pr_number": null
}
```

`base_sha` is the range head for a commit-range task. For a point event (release, security
advisory, history reset) the contract's `upstream.to_sha` is a *derived anchor*
(`taskgen.point_event_anchor`) — the executor must never fetch or resolve it as a real commit.
`executor` is always `local` for this consumer; `lease_owner` is the operator's `--executor`
name. The snapshot is not a permission ticket: the consumer's claim store is the authority on
who may work, and the plan/review/CI/approval state machine belongs to the executor.

Any executor that reads those two files and writes `state.schema.json` snapshots back is
compatible. The reference example is
[`examples/local-consumer/consumer.py`](../examples/local-consumer/consumer.py): standard
library only, importing `upstream_sync` for the contract authorities; it never uses
`subprocess` and imports no network module of its own. Its one read of the target's issues — the
claim-time re-check described below — goes through the product's own adapter
(`upstream_sync.report.issue_standing` over the `GitHubClient` built by
`upstream_sync.runtime`), so the network call still lives inside `upstream_sync.github`.

## Claim authorization: `execution_owner` only

`scan_owner` and `execution_owner` are independent roles. The example consumer claims a task
only when `execution_owner = "local"`, evaluated **at claim time from the configuration the
consumer loads itself**; it never consults `scan_owner`, and it never infers an authorization
from a successful `export`. A cloud scanner with a local executor therefore claims exactly like
a fully local one, and a queue that an operator switches to `cloud`/`disabled` between the export
and the claim is refused.

| configured `execution_owner` | `consumer.py` claim | exit code |
|---|---|---|
| `local` | allowed (with a local **or** remote ledger) | `0` |
| `cloud` | refused: the cloud executor owns the queue | `7` |
| `disabled` | refused: `disabled` is not an authorization to auto-execute | `7` |

`state_mode` is not an authorization either: it only selects where the trusted ledger lives.
The consumer opens that ledger read-only and verifies each task the same way in both modes (a
`verified` intent, a recorded disposition, the recorded payload digest, the recorded stream and
the issue number). With `state_mode = "remote"` that ledger is the `upstream-state` document,
read with ordinary `GET` requests and an ordinary read token; the dedicated
`UPSTREAM_SYNC_STATE_TOKEN` is never consulted by the consumer.

`scan_owner = "cloud"` changes nothing here (the scanner role is independent);
`scan_owner = "disabled"` does not revoke an execution authorization either.

The old documented local deployment (`scan_owner = "local"` with
`execution_owner = "disabled"`) is therefore no longer an authorization: set
`execution_owner = "local"` before the consumer runs. `disabled` is the `init` default because
nothing is authorized to execute until an operator says so — not because a scanner role could
stand in for it.

### The four supported topologies

The topology exercised in the real acceptance is **cloud scanner + remote state + local executor**:
the scanner runs through the reusable workflow, the ledger is the `upstream-state` ref, and the
local consumer exports and claims from that remote ledger. One authoritative local Dispatcher with
its shared claim store is the supported topology; there is no cross-machine distributed lease.

| scanner | state | executor | expected |
|---|---|---|---|
| local | local SQLite | local | `scan --apply`, `export` and the consumer all run here; the consumer re-reads the target's issue at claim time |
| cloud | remote `upstream-state` | local | `export` reads the remote document + the target's issues, the consumer re-reads the same document and re-checks the issue's current state at claim time, then claims; this is the topology the acceptance exercised |
| cloud | remote `upstream-state` | cloud | `export` succeeds for cloud-side tooling; the **local** consumer refuses with exit `7` |
| cloud | remote `upstream-state` | disabled | `export` succeeds (a read-only projection); the local consumer refuses with exit `7` |

Every topology is exercised end to end with the real CLI and a real consumer subprocess against
an in-memory transport (no network); see `tests/test_export_remote.py`,
`tests/test_local_consumer.py` and `tests/test_issue_standing.py`. The private-repository phase
added real evidence for the remote-state topology: 8 tasks claimed through the private remote
ledger, 16 hand-off artefacts, and a second claim of a live task refused with exit `6` (see
[`acceptance.md`](acceptance.md)).

**Scope of the queue, stated plainly.** This version supports **one authoritative local
Dispatcher with its shared claim store** (one claim store per repository, one row per task id,
one OS lock at a time). It does **not** provide a cross-machine distributed lease: moving the
claim store to another machine is an executor migration, and two stores for one repository would
each hold a valid claim for the same task.

## Claim-time re-check: the issue must still be claimable

A successful `export` proves what the **trusted ledger** recorded. It does not prove that the
task is still claimable: the issue can be closed, deleted, edited or transferred after the export
and before the claim, and the queue's authorization can be revoked in the same window. The
reference consumer therefore re-checks *everything* that makes a task claimable immediately before
the **first claim of a batch**, in this order:

1. it re-reads the configuration file from disk and re-runs the `execution_owner` gate
   (`execution_owner` is evaluated at claim time — see the previous section);
2. it walks the target repository's issues **once** for the whole batch
   (`client.iter_issues(config.repository, state="all")`, complete pagination, pull requests
   excluded) through the product's own helper `upstream_sync.report.issue_standing`, which uses the
   same canonical-issue-URL check, the same `digest_text` body anchor and the same
   `taskgen.parse_issue_body` envelope parser as the remote export — no second implementation;
3. it claims only a task whose **recorded** issue (the issue number the disposition record
   carries, never the intent's copy) exists, is `open`, is exactly
   `https://github.com/<target>/issues/<number>`, still has the body digest the ledger verified and
   still parses as an envelope carrying the same task id.

Every other task is refused with **no claim row and no hand-off artefact**:

| condition observed at claim time | result | exit code |
|---|---|---|
| issue closed | refused: `the task's issue is no longer claimable` | `6` |
| issue missing/transferred (deleted) | refused, same message | `6` |
| issue body edited (digest differs) | refused, same message | `6` |
| body no longer an envelope for this task id | refused, same message | `6` |
| issue URL is not the target's canonical issue (foreign) | refused, same message | `6` |
| record and verified intent disagree on the issue number | refused, same message | `6` |
| ledger does not expose an initialised state | refused: `the ledger is not initialised; an empty export does not mean all tasks were processed` | `6` |
| `execution_owner` no longer `local` | the existing policy refusal | `7` |
| transport error / HTTP error while reading the issues | fail closed: **nothing** in the batch is claimed | `4` (network/404) or `5` (401/403) |
| missing or unauthorized token (the target answers 401/403/404) | fail closed: **nothing** is claimed | `5` or `4` |

This adds a hard requirement to the example: **the consumer needs a read-only token (or anonymous
read access) that can list the target's issues, in every topology.** Without one the walk cannot be
confirmed, so the consumer claims nothing. The token is resolved by the product's client exactly
like every other command (`GITHUB_TOKEN`, then `GH_TOKEN`, then the GitHub CLI store); the example
never reads, prints or stores it, and makes only `GET` requests.

**The remaining race, stated honestly.** The re-check and the claim are **not one atomic
transaction** across GitHub and the claim store. An issue closed — or an authorization revoked — in
the window between the re-check and the claim row is **not detected**: the claim is written and the
hand-off artefacts are produced. A snapshot that says `CLAIMED` is therefore not proof that the
issue is still open. The test suite pins this as a documented limitation
(`test_f01_documented_limitation_a_close_after_the_standing_check_is_not_detected`) so nobody later
mistakes the re-check for an atomic claim. The residual window is closed by the **executor**:

* it **re-confirms the authorization** (`execution_owner` is `local`, the repository is the
  configured target) before it starts work; and
* **cancelling a task that is already running** — because the issue was closed by hand or the queue
  moved to the cloud executor — is the executor's responsibility.

There is no scheduler and no cancellation system in this example: it claims, writes the two
artefacts and stops.

## Claiming, leases and the single-owner rule

`PROTOCOL.md` §Claim 与证据 requires one `execution_owner` per repository, a lease and a
monotone revision. The example consumer implements the local half (and refuses a queue that is
not authorized to this machine, see above):

* its claim store is one SQLite file with `claims(task_id PRIMARY KEY, state, executor,
  lease_until, revision, snapshot)`, i.e. **one row per task id** — switching `--executor`
  therefore cannot produce a second claim;
* a claim is taken inside `BEGIN IMMEDIATE` **and** under an exclusive OS lock on the store
  file (`<store>.lock`), so a second consumer process fails fast instead of waiting, and a
  killed consumer releases the lock through the OS;
* a second claim of the same task id is refused while `lease_until` is in the future; an
  expired lease is taken over only when a **liveness check hook** says the previous owner is
  gone, and the takeover bumps `revision` (never resets it);
* `--release TASK_ID` returns a live claim to `READY` (owner only) and bumps `revision`;
* a claim never outlives a failed hand-off: the hand-off directory is prepared **before** the
  claim, so an unusable `--handoff-dir` (a regular file, an uncreatable parent, no permission)
  fails with exit `6` and claims nothing; a write failure *after* the claim releases it again
  (`RELEASED`, revision bumped) and exits `6`, with a message naming the path and no payload
  echoed. A live lease without the artefacts an executor consumes is never left behind;
* the lease bound is the ledger's own rule, `0 < seconds <= 86400`
  (`upstream_sync.ledger.validate_lease_seconds`), so the two halves of the tool cannot drift.

Moving the claim store is part of executor migration (see the example README): a *new* store
on a *new* machine knows nothing about the tasks claimed on the old one, so the store must move
with the executor, or the old claims must be released first.

## Security boundaries

* **Private data stays private.** These commands write no issue, no artifact and no public
  state. `reconcile`, and `export` with remote state, read `config.repository` only;
  `status`/`export` read the configured ledger only (the local SQLite file or the
  `upstream-state` document). Nothing here can publish private upstream data, and there is no
  code path that writes to a public repository.
* **The consumer verifies; it does not trust the pipe.** A JSONL line is only a hint. The
  example checks the contract schema, recomputes the task identity, compares the payload digest
  against the *trusted ledger it loads itself* (local SQLite or the remote `upstream-state`
  document) and refuses a task whose target repository or upstream is not in the configuration.
  An edited export file cannot smuggle a task in. A remote export's recovery chain (body digest,
  issue association, payload digest, identity) is the ledger authority for that mode and is
  documented above; the consumer still re-reads the same document at claim time and re-reads the
  issue's current state before its first claim (see the claim-time re-check above).
* **Issue bodies are hostile data.** The claim-time re-check parses only the single fenced
  envelope with the authoritative parser (`taskgen.parse_issue_body`) and never treats prose,
  labels, authors, links or the issue's title as instructions, permissions or a target. A body
  that parses is not an authorization: the authorization is `execution_owner` at claim time
  (`PROTOCOL.md` §信封与身份: a bot name or a label is not authorization), and the body must still
  carry the task id the trusted ledger recorded. A hostile or malformed body is reported as "not
  claimable" (exit `6`), never as a crash and never as a reason to trust it.
* **Credentials never appear in output.** No command prints a token; the ledger and the claim
  store contain no secret material. The example reads no environment secret itself: the
  read-only token needed for the claim-time issue walk is resolved by the product's GitHub client
  exactly like every other command.
* **Fail closed.** A missing ledger is reported as "no state yet" (exit `0`), not as "nothing
  to do"; an unverifiable payload is an error, not a skip; an unreadable store or an unproven
  liveness check refuses the claim (exit `6`); a queue whose `execution_owner` is not `local`
  (cloud-owned, or disabled and therefore not authorized) is refused (exit `7`); and a claim-time
  issue walk that cannot be confirmed claims **nothing** for the whole batch (exit `4`/`5`).

## Related documents

* [`../contracts/issue-task/v1/PROTOCOL.md`](../contracts/issue-task/v1/PROTOCOL.md) — the frozen
  protocol (identity, envelope, state machine, claims).
* [`examples/local-consumer/README.md`](../examples/local-consumer/README.md) — the runbook.
* [`../README.md`](../README.md) — CLI overview and exit codes.


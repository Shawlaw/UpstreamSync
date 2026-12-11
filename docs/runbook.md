# Operations runbook

This is the document to open when UpstreamSync runs against something real: first baseline,
reading a scan report, resolving a `BLOCKED` stream, acting on `reconcile` drift, backing up the
ledger, and scheduling scans. It assumes a working configuration (`examples/upstream-sync.toml`
is a complete example) and a token with the permissions the mode needs (see
[`workflow.md`](workflow.md#the-ledger-token-boundary) for the token split).

Nothing here creates tags, releases or pull requests: UpstreamSync files **issues** and keeps a
**ledger**. Whoever implements the ported change is a separate process.

## 1. First baseline

A first scan is an explicit policy decision, never an implicit "scan all history". The
configuration says which policy you chose:

```toml
[[upstream]]
id = "example"
repository = "Owner/Upstream"
ref = "default"            # resolved to the real default branch during the scan
track = ["commits", "releases", "security"]
baseline = "head"          # pin the current head as the first baseline
# baseline = "explicit"    # require --baseline ID=SHA on the first --apply
```

The safe order:

```console
$ upstream-sync validate --config upstream-sync.toml
config OK  /work/upstream-sync.toml
  …
$ upstream-sync scan --config upstream-sync.toml --dry-run
scan dry-run  Owner/Target  state=local (not-opened)
  example  Owner/Upstream  ref=refs/heads/main (branch)
    head              0123456789abcdef0123456789abcdef01234567
    commits   first-baseline anomaly=first-baseline  created=0 adopted=0 skipped=0 blocked=0  cursor=- -> -
    …
```

The dry run performs the real read-only calls (it resolves `ref = "default"`, reads the head SHA
and reads an existing local ledger read-only) and prints the plan `--apply` would execute. It
creates nothing: no issue, no cursor, no ledger file, no directory.

Then persist the baseline:

* `baseline = "head"`: `upstream-sync scan --config upstream-sync.toml --apply` pins the observed
  head. Releases are pinned at the newest release; security advisories have no baseline floor.
* `baseline = "explicit"`: an `--apply` without `--baseline` is refused (`7`). Use the head SHA
  printed by the dry run:

  ```console
  $ upstream-sync scan --config upstream-sync.toml --apply --baseline example=0123456789abcdef0123456789abcdef01234567
  ```

  On an upstream that was already scanned, an explicit `--baseline` re-baselines: it skips the
  history in between. An **older** SHA re-plans history from that SHA (task ids bind the range
  boundaries), so an older baseline never silently "loses" events, but it does reopen work.

After the first `--apply`, prove the state exists:

```console
$ upstream-sync status --config upstream-sync.toml --json
{ "ledger": {"available": true, "backend": "local-sqlite", "revision": 2, …}, … }
```

Keep the plan and the resulting `status` output with the change ticket. A first baseline that
was applied without checking the dry-run is the most common operational mistake: it either skips
history (a head baseline on a repository that already has a backlog) or opens a flood of tasks.

## 2. Reading a scan report

A human report is one block per upstream, one line per stream:

```
scan apply  Owner/Target  state=remote (upstream-state)
  example  Owner/Upstream  ref=refs/heads/main (branch)
    head              0123456789abcdef0123456789abcdef01234567
    commits   applied        anomaly=none            created=2 adopted=0 skipped=0 blocked=0  cursor=aaaa… (position 3) -> bbbb…
      next: no action
    releases  up-to-date     anomaly=none            created=0 adopted=0 skipped=0 blocked=0  cursor=123 (position 1) -> 123
    security  blocked        anomaly=none            created=0 adopted=0 skipped=0 blocked=1  cursor=1 (position 1) -> 1
      blocked: task-… (advisory-api-inaccessible)
      the security-advisory API refused this token (HTTP 403); this is not "no advisories"
      next: grant the advisory scope or drop `security` from track
  result: 2 planned, 2 created, 0 adopted, 1 blocked, 0 refused  (exit 6)
```

What to read, in order:

1. **The summary line and exit code.** `created`/`adopted` count issues; `blocked` counts events
   that could not be processed; `refused` counts policy refusals. Exit `0` means "everything
   planned was handled"; exit `6` means at least one stream is `BLOCKED` and needs a human.
2. **`cursor=<before> -> <after>`.** The cursor only moves past events whose issue was created
   and verified. If it did not move while `blocked` is non-zero, the event is still pending; it
   will be replanned, never skipped.
3. **`anomaly`.** `fast-forward` is normal. `force-push`, `history-reset` and `tag-move` produce
   exactly one `history-reset` task and stop the cursor (`rebaseline-required`) so you decide
   what history to account for.
4. **`blocked:` lines.** The task id and the short machine reason; the runbook section below maps
   each reason to an action.
5. **`next:`** is the tool's own suggestion for the stream; it is derived from the reason, not
   from the free-form detail.

`--json` emits the same data with stable keys (`status`, `anomaly`, `planned`, `created`,
`adopted`, `blocked[]`, `next_action`, per-stream and totals under `summary`, plus `message`). For a
non-ok scan, `message` is one safe sentence naming the blocked stream names and machine reasons and
pointing at `blocked[].next_action`; it names no upstream id, repository, ref or detail and is what
the reusable workflow's quiet summary prints. CI logs should use `--json` and print counts plus that
message only; issue bodies, upstream names and details are private data when the upstream is
private.

## 3. BLOCKED streams and what to do about them

A `BLOCKED` event is a durable decision the tool refuses to make for you. The scan exits `6`,
and `upstream-sync status` shows the task id, reason, local detail and a suggested action. There
is no `resolve` subcommand in `1.0.0rc2`; resolution goes through the audited ledger API, which
records the operator name, a note and (where relevant) the issue number. Run it with the same
configuration the scan uses, after **stopping every writer** (a local ledger takes an OS lock, so
a resolve invocation fails fast if a scan is running; a remote ledger CAS will reject a race).

```console
$ cd /work && python - <<'PY'
from upstream_sync.ledger import LocalLedger

ledger = LocalLedger("/work/.upstream-sync/ledger.sqlite")
try:
    task_id = "task-0000000000000000000000000000000000000000000000000000000000000000"
    ledger.resolve_block(
        task_id,
        operator="your-name",          # bound into the audit trail; not authenticated by the tool
        note="what I checked and why this is the right decision",
        evidence=42,                   # issue number, only when you know it
        # allow_retry=True,            # only when you proved no issue exists
        # accept_content=True,         # only for content-changed blocks
    )
    print(ledger.resolutions(task_id))
finally:
    ledger.close()
PY
```

For `state_mode = "remote"`, build the remote ledger with `upstream_sync.runtime.open_ledger`
instead (it needs a token); the remote document keeps the reason and the operator name but not
the human note.

### `create-outcome-unknown`: the operator action observed in the acceptance

This is the one procedure that needs a write to the ledger and cannot be done from the CLI:

1. **Verify the evidence read-only first.** Run `status --json`, `reconcile --json` and search the
   tracker for the task id in **all** states; do not write anything. The acceptance verified that
   no issue (open or closed) carried the task id before it retried.
2. **Resolve the block through the audited ledger API.** The reviewed operator workflow is
   [`../e2e/target/e2e-resolve-block.yml.tmpl`](../e2e/target/e2e-resolve-block.yml.tmpl)
   (rendered into the target repository by `e2e/e2e.py prepare` as
   `.github/workflows/e2e-resolve-block.yml`). It asks the operator for the task id, the action
   (`retry` or `evidence`), an optional issue number and an audit note; it validates the
   `task-<64 hex>` shape, keeps `STATE_TOKEN` in the one resolve step, never prints the token,
   and calls `Ledger.resolve_block(operator=..., note=..., evidence=..., allow_retry=...)` inside
   Actions. The acceptance used this procedure in run `48711892940`
   (`abandoned/create-outcome-unknown` → `pending`); that run's audit entry names the operator
   `e2e-acceptance-lead`, which the template also uses. For a local ledger, the Python snippet above
   performs the same audited call.
3. **Run an ordinary apply.** After the resolution, `scan --apply` creates the task if it does
   not exist, or adopts and records the issue if it does (the acceptance's apply run
   `48711995371` created exactly one issue and the next dry run was clean).

There is no CLI `resolve` command in `1.0.0rc2`; resolution is this documented operator action.

Every reason below is resolved through `Ledger.resolve_block(task_id, operator=..., note=...,
evidence=..., allow_retry=..., accept_content=...)`. For all **non-content** reasons the restored
state depends on what is known, not on which reason fired: `evidence=N` (the issue number you
verified by hand) restores `created`; with no number it restores `creating`, so the next scan does
a bounded marker search and blocks again if the marker never appears; `allow_retry=True` - an
explicit statement that no issue exists - restores `pending`, and even then the next scan searches
before it creates. `accept_content=True` is accepted only for `content-changed` and restores the
state the block came from; `verified` is never fabricated. The decision function is
`decide_block_resolution` in `src/upstream_sync/ledger/records.py`. The audit entry records the
operator, the note and the evidence number.

| Reason | What happened | What to do |
|---|---|---|
| `content-changed` | A later scan observed the **same event identity** with different content (an edited release, an advisory that was updated). Creating a second issue would duplicate the task, so the intent was retired instead. The issue (if any) is untouched. | Inspect the issue and the upstream change. If the new content is the one to act on, resolve with `accept_content=True`: the recorded digest stays, the observed digest is acknowledged, and the intent resumes its pre-block state. If the edit is really a new event (different `event_id`), it will appear as its own task — do not force it into the old one. Never re-create the issue by hand. |
| `create-outcome-unknown` | The create request may have reached GitHub (timeout, connection reset, 5xx after the POST). A blind resend could duplicate the issue, so the scan stopped. | Search the tracker for the task id in **all** states, for example `gh api --paginate "repos/OWNER/TARGET/issues?state=all" --jq '.[] | select(.body | contains("task-…")) | .number'`. If an issue exists, resolve with `evidence=<number>`; the next `--apply` reads it back, verifies the marker, commits the cursor and records the disposition. If and only if you have proved no issue exists, resolve with `allow_retry=True`; even then the next scan searches with its full retry budget before creating. |
| `verify-failed` | An issue exists but its body did not read back with the exact task id (edited marker, truncated body, a different issue number than the marker search returned). | Read the issue. A cosmetically edited body that still contains the canonical marker can be repaired by hand; then resolve with `evidence=<number>` so the next scan re-reads it. If the marker is gone or ambiguous, do **not** create a second issue: decide whether to reconstruct the envelope from the ledger's stored payload (local ledger) or to close the issue and record the disposition by hand. |
| `issue-not-visible` | The issue was created, but the bounded read-back/search never saw it (eventual consistency, token without read access to the issue, wrong repository). | Confirm the token and repository, wait a minute and check the issue exists. If it does, resolve with `evidence=<number>`. If it provably does not, resolve with `allow_retry=True` (the next scan searches again before creating). Repeated occurrences usually mean a permission problem, not an API lag. |
| `create-failed` | The create request itself failed (network/auth/5xx after its bounded attempts). No issue is known to exist, and the scan does not retry a write blindly. | Check the tracker and the token. If the issue does exist, resolve with `evidence=<number>`; only after proving it does not exist resolve with `allow_retry=True`. The next scan searches with its full retry budget before creating. |
| `create-body-mismatch` | An issue was created, but the body read back does not match the payload the writer sent (edited or truncated body, wrong display content). | Inspect the issue. If the machine envelope is intact, resolve with `evidence=<number>`; the next scan re-reads that issue and verifies the exact task id before committing. If the envelope is damaged, repair it by hand first or record the disposition deliberately - never create a second issue. |
| `issue-number-unknown` | The issue was created but its number could not be established (an ambiguous API response), so the intent cannot point at it. | Find the issue by its task id in all states and resolve with `evidence=<number>`; the next scan reads it back before advancing. If no issue exists, resolve with `allow_retry=True`. |
| `marker-number-mismatch` | The marker search found the task id on a different issue number than the one the intent records (two issues, or a moved/renumbered reference). | Inspect both issues, close the duplicate by hand, then resolve with the surviving number as `evidence`. The ledger will not merge two issues by itself, and `reconcile` will keep reporting the mismatch until they agree. |
| `claim-conflict` | This writer's create claim did not apply (another writer had already claimed the intent) and the bounded marker search found no issue, so it refused to create. A **stale lease fence is different**: the store raises `StaleFenceError`, books no block, leaves the ledger untouched, and the writer must simply re-run as the current owner (`src/upstream_sync/ledger/base.py`). | Treat the two-writer condition first: check the lease/single-writer setup and the ledger's `reason_detail`. If an issue exists, resolve with `evidence=<number>`; otherwise resolve with `allow_retry=True` only after checking. |
| `caller-blocked` | A caller-defined step reported a blocking condition; the reason is the generic carrier for a custom operation that must stop. | Read the local `detail`/`next_action`, fix the named condition, then resolve with `evidence=<number>` when an issue is known or `allow_retry=True` when it is proven absent. |
| `rebaseline-required` | A force-push, history rewrite or moved tag was detected, a single `history-reset` task was filed, and the cursor deliberately did not advance ("never fast-forward unknown history"). | Decide what the skipped history means. Review/close the `history-reset` task, then perform an explicit re-baseline locally — **never from the schedule**: `upstream-sync scan --config … --apply --baseline example=<new head sha>` (an older SHA replans history from it) or `--pin-head` (pins a stream with no cursor / re-baselines the commits cursor; it never re-pins a recorded releases floor). Do not use a re-baseline to "catch up" — that is what the normal continuous scan does. |
| `advisory-api-inaccessible` | The security-advisory API refused this token (typically 401/403: the token lacks the advisory scope, or the repository uses a plan/feature the API needs). The tool reports this instead of "no advisories". | Grant the token the security-advisory permission (a dedicated fine-grained token is the recommended pattern), or remove `security` from `[[upstream]].track` if you do not want that stream. Re-run `--apply`; the stream resumes from its unchanged cursor. Never accept "no advisories found" from a failing API. |
| `repository-renamed` | GitHub returned a canonical `full_name` different from the configured repository (an upstream or the target was renamed/transferred). | Update `repository` / `[[upstream]].repository` in the configuration to the canonical `Owner/Name`, re-run `validate` and then the scan. The ledger keys are repository-scoped, so until the configuration matches you get a refusal, not a silent write to a fork. |
| `ref-missing`, `ref-deleted`, `ref-unreadable` | The configured `ref` does not exist (yet), was deleted, or cannot be read with the current token. | Fix the `ref`/token, or wait for the upstream to restore the branch/tag. A deleted branch is not "no changes": the cursor stays and the stream keeps reporting the block until you re-baseline deliberately. |
| `unreachable` | Ancestry between the recorded cursor and the observed head could not be proved (missing commit, API truncation that even the parent walk could not resolve). | Treat it like a history anomaly: inspect the upstream, file/close the related `history-reset` task if one exists, then re-baseline explicitly. Never assume "fast-forward" from dates or from a tag. |

## 4. `reconcile` findings

`reconcile` compares the ledger with **every** issue of the target repository (all states,
complete pagination) and exits `6` when they disagree. It never repairs anything, so the exit
code is the gate: a cron job should alert on it.

```console
$ upstream-sync reconcile --config upstream-sync.toml --json
{
  "command": "reconcile", "exit_code": 6,
  "findings": [{"kind": "record-issue-missing", "severity": "error", …}],
  "message": "1 drift finding(s); reconcile never repairs them"
}
```

Each finding has a `severity`, a precise `message` and a `suggested_action`; the table below is
the same mapping in prose.

| Finding | Severity | Meaning | Action |
|---|---|---|---|
| `issue-without-record` | `warning` when the ledger has an intent for that task id, `error` otherwise | An issue carries a task id the ledger has no disposition record for. The warning variant is the crash window between verify and record. | Run `upstream-sync scan --apply`; it recovers the missing record (the warning says exactly that). For the error variant, inspect the issue: it may have been created by an older/foreign run, or carry a copied id. Never delete state to make the finding disappear. |
| `record-issue-missing` | error | A record points at an issue number the tracker does not return (deleted, transferred, or the wrong repository). | Restore/transfer the issue if it was moved by mistake. If it is genuinely gone, decide whether the event must be replanned (fresh baseline or a new disposition recorded through the ledger API) — the ledger alone cannot prove the work was handed off. |
| `record-envelope-invalid` | error | The recorded issue exists but its body no longer parses to that task id (edited body, plain-text body, duplicate marker). | Restore the canonical envelope from the ledger's stored payload (local ledger) or close the issue and record the disposition deliberately. A reconciled envelope must keep the exact task id; do not "fix" it by creating a second issue. |
| `record-without-issue-reference` | error | A record carries neither `issue_number` nor `issue_url`: the recorded hand-off is unverifiable even though an issue may exist. | Find the issue by task id and record the disposition again with evidence through the ledger API (the record itself is the evidence problem). |
| `record-issue-mismatch` | error | The task id is carried by a different issue than the record points at (issue numbers were changed or two issues exist). | Pick the surviving issue, close the duplicate manually, and record the disposition against the surviving number. UpstreamSync never closes or edits issues. |
| `task-id-duplicated` | error | More than one issue carries the same task id. | Keep one and close the others manually. The ledger will then agree with the tracker. |
| `cursor-without-record` | error | A cursor at position `>= 1` points at an event id with no disposition record — progress was committed without a recorded hand-off. | Run `upstream-sync scan --apply` (it recovers lost records) or record the disposition explicitly with the correct evidence. Positions `0` are baseline markers and are never drift. |

If `reconcile` cannot read the ledger or the tracker, it exits `6`/`4`/`5` respectively —
those are not "no drift". An empty ledger is "nothing to reconcile" (`0`).

## 5. Leases and the single-writer rule

Writes are serialised by the ledger itself, not by hope:

* A scan takes a **global** lease (`scan`) and a **per-repository** lease (`repo:Owner/Name`),
  with a default TTL of 900 seconds (`DEFAULT_LEASE_SECONDS` in
  `src/upstream_sync/ledger/records.py`; bounded to one day). Acquisition is fail-fast: a second
  writer gets exit `6` immediately instead of waiting and then acting on stale state.
* The local SQLite ledger also holds an exclusive OS lock (`ledger.sqlite.lock`) for as long as
  a writer is open. A process killed holding it releases the lock through the OS, and the next
  open reclaims leases from the dead session — you do not have to wait out the TTL.
* The remote ledger enforces the same rule with CAS on the `upstream-state` document: a lease
  acquisition is a compare-and-swap; a lost race is re-read and re-decided, never overwritten.
* A lease takeover requires a liveness answer, not just an expired clock: an expired lease is
  only reclaimed when the configured reclaimer proves the owner is gone (a reclaimer that raises
  counts as "alive": fail closed).
* `local` and `cloud` are mutually exclusive **ledger writer** modes for one store; opening a
  store with the other `executor_mode` is refused with exit `6`. Pick one writer per repository
  and enforce it with the concurrency group in
  [`workflow.md`](workflow.md#one-scan-at-a-time) or with your local scheduler.
* Two independent roles are configured separately and must not be confused with that ledger
  field: `scan_owner` decides who may scan (the policy gate reads only it) and `execution_owner`
  decides who may claim the queue (the consumer reads only it). A cloud scanner with a local
  executor is supported; `execution_owner = "disabled"` authorizes nothing to execute. The
  ledger's `executor_mode` is the scanner/ledger fence and is unrelated to the executor's claim
  leases (see [`design.md`](design.md#configuration-model)).
* A local consumer re-checks a task **before it claims it**: it re-reads its configuration file
  (`execution_owner` is evaluated at claim time), walks the target's issues once for the whole
  batch through the product's read-only adapter and refuses a task whose recorded issue is
  closed, missing, edited, moved to another repository or no longer an envelope for the task id
  (exit `6`), or whose queue authorization was revoked (exit `7`). A transport, HTTP or
  authentication failure while reading the issues claims **nothing** for the batch (exit `4`/`5`),
  so a consumer with no read access to the target's issues claims nothing at all.
* That re-check and the claim are **not** one atomic transaction across GitHub and the claim
  store: a close or a revocation in the window between them is not detected, and a snapshot that
  says `CLAIMED` is not proof that the issue is still open. The executor re-confirms the
  authorization before it starts and owns cancelling a task that is already running; there is no
  scheduler or cancellation system here.

`status` never takes a lease (a read-only projection must not make the writer fail), so it
reports lease state as `not-observable`. A live scan reports its own lease result
(`took_over`) in the scan report/summary.

### Procedures observed in the real acceptance

These are the operator procedures the real acceptance exercised, with the observed evidence:

* **Crash between issue creation and the disposition record.** The killed apply leaves an intent
  in `creating` with no issue number and the cursor unchanged. `reconcile` reports
  `issue-without-record` with severity `warning` and says "run `scan --apply`; it recovers the lost
  disposition record"; `export` excludes that unrecorded task (7 of 8 tasks in the observed run).
  Do not create the issue again. The immediate recovery is refused by the dead writer's lease
  (exit `6`); after the lease expires, `scan --apply` finds the issue by its task id, adopts it and
  writes the record (`planned=1 created=0 adopted=1`, then the cursor advances). Observed in runs
  `48692603465` (kill after 24.1 s), `48692805953` (immediate recovery refused) and `48697902378`
  (recovery after the 900 s lease).
* **A dead writer's lease.** A killed writer holds its 900 s lease; an immediate recovery apply
  exits `6` in a short job (observed: 17 s). Nothing is lost: wait for the lease window, then run
  the ordinary recovery apply. The hand evidence is in [`acceptance.md`](acceptance.md) rows
  H13-H15. Do not clear the lease by editing the local database or the remote document.
* **Controlled history rewrite → `history-reset` task → restore.** A force-push/amend is detected
  on the next dry run (`anomaly: force-push`, one planned `history-reset` task, cursor unchanged).
  An apply creates exactly one issue labelled `upstream.history-reset` and then ends with `scan
  exit code: 6` while the cursor remains at the old head. Restore the upstream to the recorded
  history (the acceptance used a backup ref and `--force-with-lease`), then a dry run is clean
  again (`planned=0`, `anomaly: none`). Only after that operator decision do you re-baseline
  explicitly with `--apply --baseline <upstream-id>=<sha>` or `--apply --pin-head`; never
  re-baseline from a schedule. Observed in runs `48699367985` / `48699525802` (detection),
  `48699697805` (one reset task, exit `6`) and `48700092219` (clean after restore).

## 6. Backing up and restoring the local ledger

The local ledger is the only durable memory of what was already processed. Back it up before
upgrading, before moving execution to another machine, and before any history re-baseline.

Stop writers first, then take a consistent copy. With SQLite's online backup API (safe even if
you forgot to stop, but still prefer a quiet window):

```console
$ python -c "import sqlite3; s=sqlite3.connect(r'.upstream-sync/ledger.sqlite'); d=sqlite3.connect(r'backup/ledger-2026-12-09.sqlite'); s.backup(d); d.close(); s.close()"
```

or copy the database together with its WAL sidecars while nothing is running:

```powershell
# Windows (PowerShell) — stop any scan first
Copy-Item .upstream-sync\ledger.sqlite* .\backup\ -Force   # .sqlite, .sqlite-wal, .sqlite-shm
```

```console
# POSIX
cp .upstream-sync/ledger.sqlite* backup/
```

What to keep:

* `ledger.sqlite` **and** any `-wal`/`-shm` files (a WAL can hold committed transactions that
  are not in the main file yet);
* the consumer claim store and hand-off directory if you use the local consumer
  ([`local-consumer.md`](local-consumer.md#claiming-leases-and-the-single-owner-rule));
* the configuration file and, for a remote ledger, the state-ref commit SHA you backed up from
  (`status --json` shows the ledger revision).

Do not copy `ledger.sqlite.lock`: it is an empty lock file and copying it does not transfer the
lock.

Restore with no writer running: replace the database (and sidecars), delete any stale `.lock`
file, then verify:

```console
$ upstream-sync status --config upstream-sync.toml --json
# ledger.revision and the cursors must match the backup
```

A restore is a state rollback: events processed after the backup will be replanned and
`reconcile` will report the drift (issues without records). That is expected; reconcile the
findings deliberately rather than deleting the ledger.

## 7. Scheduled scans

**GitHub Actions.** The reusable workflow, its inputs, the token boundary and the concurrency
rules are in [`workflow.md`](workflow.md). Operationally:

* schedule `mode: dry-run` on a fork or a public repository; use `mode: apply` only with the
  permissions the workflow documents (`issues: write`, and `state_token` for remote state);
* pin `tool_ref` and `uses: …@<sha>` to the commit you audited;
* re-baseline locally, never from the schedule — the workflow exposes no re-baseline input;
* remember that scheduled workflows are disabled after 60 days of repository inactivity and on
  forks until enabled; nothing is lost, because the cursor catches up in bounded ranges.

**Local scheduling (Windows Task Scheduler / cron).** The full procedure, including the consumer
loop and executor migration, is in [`local-consumer.md`](local-consumer.md) and
[`examples/local-consumer/README.md`](../examples/local-consumer/README.md). A minimal schedule:

```console
# cron: every six hours at minute 17, local ledger
17 */6 * * * cd /work && upstream-sync scan --config upstream-sync.toml --apply >> scan.log 2>&1
```

```powershell
# Windows Task Scheduler action (daily at 06:17, repeat every 6 hours)
upstream-sync.exe scan --config C:\work\upstream-sync.toml --apply
```

Gate the schedule on the exit code: `6` (BLOCKED or drift) and `7` (policy refusal) need a human;
`4`/`5` usually clear on their own but should alert after a few consecutive failures.

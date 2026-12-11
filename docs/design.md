# Design rules

This document is the public statement of how UpstreamSync is designed: the command surface, the
configuration model, how scanning and progress work, and how the tool integrates with GitHub and
GitHub Actions. It is a distillation of the rules the code and test suite enforce; where a rule is
subtle, the module that implements it is named so a reader can check it. The frozen wire format is
not described here — [`contracts/issue-task/v1/`](../contracts/issue-task/v1/) and the
[protocol](../contracts/issue-task/v1/PROTOCOL.md) are the authority for the task envelope,
identity and claim rules.

Related documents: [`security.md`](security.md) (trust boundaries and credentials),
[`architecture.md`](architecture.md) (module boundaries), [`workflow.md`](workflow.md) (the
reusable workflow), [`error-handling.md`](error-handling.md) (exit codes), [`runbook.md`](runbook.md)
(operations), [`upgrading.md`](upgrading.md) (state versions).

## Purpose and non-goals

UpstreamSync watches upstream GitHub repositories and turns newly observed commits, releases and
security advisories into **contract-checked issue tasks**. Progress is kept in a ledger, so a
re-scan cannot create duplicate tasks.

It is deliberately not a worker: it does not port code, merge, review or call a language model,
and it contains no long-running daemon or database service. Given the same inputs it produces the
same machine-readable output. The execution step — who picks up a task and how it is reviewed,
merged or deployed — is the consuming project's business.

There is no dependency on a private agent framework: a consumer can be a human, a local script or
a CI job, and the public contract is the only interface between the two sides.

## Command surface

The CLI (`upstream_sync.cli`) is the only supported integration surface:

| Command | Purpose |
|---|---|
| `init --repo OWNER/REPO [--path PATH]` | Write a commented example configuration. Never overwrites an existing file. |
| `validate --config PATH` | Strictly load the configuration and print its effective summary. |
| `scan --config PATH --dry-run` | Perform the real read-only API calls and print the plan `--apply` would execute. Writes nothing: no issue, cursor, ledger file or directory. |
| `scan --config PATH --apply` | Create issues and advance the ledger through the ordered scan protocol. |
| `status --config PATH` | Read-only projection of cursors, intents, records, blocked tasks and the ledger revision. |
| `export --config PATH --format jsonl\|json` | Read-only export of recorded contract tasks for a local consumer; from a local ledger's payload or from the target issue a trusted remote record points at (digest-checked chain, no partial stream). |
| `reconcile --config PATH` | Read-only comparison of the ledger with the target repository's issues; reports drift and exits non-zero, never repairs it. |
| `contract verify [--path DIR] [--against DIR]` | Verify the frozen contract bundle, and optionally prove a vendored copy is identical. |
| `contract show` | Print the contract manifest as JSON. |

Every command returns an exit code from the documented taxonomy; see
[`error-handling.md`](error-handling.md). There is no command that grants execution authority to an
automation agent, and no command calls a model.

## Configuration model

Configuration is strict TOML with `schema_version = "1.0.0"` (`upstream_sync.config`). Every key is
required, unknown keys are rejected at every level, and values are validated before any network
access:

* `repository` — the target repository that receives issues, as a canonical `Owner/Name`.
* `scan_owner`, `execution_owner` — each `local`, `cloud` or `disabled`, and **independent
  roles**: `scan_owner` is the scanner of the upstreams, `execution_owner` is the consumer of
  the task queue. All nine combinations are valid configurations:

  | `scan_owner` \ `execution_owner` | `local` | `cloud` | `disabled` |
  |---|---|---|---|
  | `local` | local scan + local execution (the documented example deployment) | local scan + cloud execution | local scan; nothing may claim |
  | `cloud` | cloud scan (reusable workflow) + local execution (the required topology) | cloud scan + cloud execution | cloud scan; nothing may claim |
  | `disabled` | no scan; the local executor may claim a queue filled earlier | no scan; the cloud executor may claim | neither role runs |

  Two invariants keep the roles from colliding, and each is enforced where it belongs:
  * **one scanner per repository** (rule 6): a configuration names one `scan_owner`, and a scan
    additionally takes the ledger's exclusive writer lock and scan lease (local SQLite) or
    compares-and-swaps the `upstream-state` document (remote), so two uncoordinated scanners
    cannot both advance progress; the deduplicating issue writer closes the remaining window.
  * **one executor per queue** (rule 7): a configuration names one `execution_owner`, the
    consumer claims only when it is `local`, and the claim store holds one row per task id
    under one OS lock — so local and cloud executors never consume one queue at the same time.
    The ledger's `executor_mode` field is the *scanner/ledger* fence (local SQLite vs remote
    document) and is unrelated to the executor's claim leases.

  `execution_owner = "disabled"` is the `init` default and authorizes nothing to execute: it
  is a policy refusal (exit `7`), never an implicit permission.
* `priority` — the default priority hint (`P0`–`P4`).
* `state_mode` — `local` (SQLite ledger) or `remote` (a dedicated state ref); the two are mutually
  exclusive for one repository.
* `[watch].interval_hours` — the intended schedule, `1`–`168` hours.
* `[[upstream]]` — one entry per monitored repository: unique `id`, `repository`, `ref`, `track`
  (`commits`, `releases`, `security`) and `baseline` (`explicit` or `head`).

`ref` is `"default"`, `refs/heads/<branch>` or `refs/tags/<tag>`. `"default"` is resolved to the
repository's **actual default branch** through the API during a scan; it is never guessed from a
local git checkout. Targets come only from this allowlist — a command line flag cannot name a
different repository.

## Refs, tracked events and security advisories

A scan follows the configured ref and turns newly observed events into tasks:

* **commits** — a contiguous commit range on a branch, planned in order;
* **releases** — each release is its own event, keyed by the release ID;
* **security advisories** — each advisory is its own event, keyed by its advisory ID and update
  instant; advisories are only requested when the upstream tracks `security`.

The three streams have independent cursors, so a blocked advisory API does not stop commit
scanning. Cross-type duplicates are allowed: the same upstream change can legitimately appear as
both a commit range and a release, and each is an independent event — the ledger keeps the
association rather than collapsing them into one identity. A path-based classification is a hint
for the human reader only: it never authorises execution and never causes an unknown path to be
ignored silently.

## First baseline and re-baselines

A first scan is an explicit policy decision, never an implicit full-history scan.

* `baseline = "head"` pins the observed head (and the newest release) as the baseline when the
  first `--apply` runs.
* `baseline = "explicit"` requires `--apply --baseline <upstream-id>=<sha>`; without it the scan
  refuses the stream (policy refusal, exit `7`) and writes nothing.
* `--pin-head` pins a stream that has no cursor, or re-baselines a commits cursor after a rewrite;
  it never re-pins a recorded releases floor.
* An older explicit baseline re-plans history from that SHA, because task identity binds the range
  boundaries; it never silently loses events.

The dry run prints the observed head and the plan first, so the operator can choose the baseline
knowing what it will skip. A re-baseline is an operator decision and is never performed by a
scheduled workflow.

## Commit-range planning

Range planning (`upstream_sync.history`) has to be complete and ordered, not merely "recent":

* ranges are planned in **topological/ancestor order**, not by commit date; dates are not a
  reliable ordering signal;
* a range is fragmented into continuous pieces of **at most 250 commits** each
  (`MAX_FRAGMENT = 250`), oldest to newest, chained by their boundary SHAs, so a long catch-up is
  a series of bounded, individually verifiable tasks rather than one truncated task;
* pagination is complete: every page is followed until exhausted, and a `compare` response that
  reports more commits than it returned is treated as truncated, so the range is rebuilt by
  walking parents and proved against the reported total. A walk that cannot be completed fails
  closed instead of returning a short range.

The rule is "no missed commits": a missing commit is never "end of history", and a bounded scan
that cannot prove coverage is blocked rather than reported as complete.

## History anomalies and blocked history

Force-pushes, history rewrites, moved tags, deleted refs, renamed repositories and undecidable
ancestry are anomalies, not excuses to fast-forward. Depending on the case the scan either files
exactly one `history-reset` task or reports a blocked stream, and it **does not advance the
cursor** past history it could not account for. The operator then decides whether to re-baseline
(see the runbook). An anomaly is reported with a short machine reason, so a caller can branch on
it without parsing prose.

## State and idempotency

Progress lives in a ledger you control; there is no database service and no daemon
(`upstream_sync.ledger`). Two backends implement the same protocol:

* **local** — one SQLite database, WAL journal, explicit transactions and an exclusive OS-level
  lock; safe for repeated runs and crash recovery. The file is created by a mutating command and
  opened read-only by the read-only commands.
* **remote** — one canonical JSON document on a dedicated `upstream-state` ref, updated only
  through compare-and-swap on the GitHub contents API.

The ordering invariant for a scan is:

1. write an **intent** in `pending` (with the payload digest and position);
2. mark it `creating` **before** the create request, so "died before the POST" and "died after the
   POST" are distinguishable;
3. create the issue;
4. read the issue back and prove its body contains the **exact task id**, then mark it `verified`;
5. commit the cursor;
6. write the disposition record.

Consequences that the tests pin:

* a re-observed event is deduplicated by searching for the exact marker **before** creating, with
  closed issues and complete pagination included; read-after-write and search are treated as
  eventually consistent and are retried a bounded number of times;
* a create call is never retried blindly. If the outcome is ambiguous, the intent is left durable
  and the stream is `BLOCKED` (`create-outcome-unknown`) until a human resolves it by reading the
  tracker;
* the cursor only advances past an event whose issue was verified; progress and the port tracker
  are separate records;
* an exception is never reported as "no updates"; an unverifiable state is never reported as safe;
* when an upstream has no new events, no issue and no meaningless state commit is produced.

The ledger records full SHAs, issue identifiers/URLs and disposition evidence; every stored
digest is recomputed on read, so a hand-edited store is refused rather than trusted. For a
disposition record that means the `evidence` map is re-derived with the same canonical digest
function the writer used and compared with its recorded `evidence_digest` on **every** read of
either backend; a mismatch is corruption (exit `6`) naming the task id, never a repair. The
read-only projections classify the ledger as `not-initialised`, `empty` or `ready`; only `ready`
is a complete projection, and a read failure is a failed command rather than a state.

### Event identity and changed content

Event identity is the contract's deterministic hash of the event's components. The same event
re-observed with different content keeps the same identity, so creating a second issue would
duplicate the task; the ledger therefore reports `BLOCKED` (`content-changed`) instead of
silently skipping it or minting a new id. Resolving such a block is an explicit operator decision
that acknowledges the observed content; the originally recorded digest is never overwritten.
Editing a verified event (for example a release that was edited) also revokes the previous
approval: the body digest must be re-verified before the state can advance again.

## The remote state ref

`state_mode = "remote"` exists so a stateless GitHub Actions runner can keep durable state. The
document is committed to a dedicated `upstream-state` ref, never to the default branch, with:

* compare-and-swap semantics: the blob SHA read must match the SHA sent, otherwise the mutation is
  re-read and re-applied against fresh state a bounded number of times (never last-write-wins);
* deterministic bytes (sorted, compact JSON with a trailing newline) so a state diff is reviewable;
* public metadata only: cursors, intent bookkeeping and disposition records, with task payloads
  reduced to digests. Private content must not enter the document. Because the payload is not
  stored, an `export` from remote state recovers it from the target issue the trusted record
  points at and re-proves the association, the body digest, the payload digest and the identity
  before emitting anything; that read is `GET`-only and needs no state write token;
* per-record evidence integrity: a record's `evidence` map is re-hashed with the same canonical
  digest function the writer used on every read, so an edited `evidence.issue_number` that leaves
  the declared digests in place is corruption (exit `6`) naming the task id. Intent
  `issue_number`/`issue_url` are not digest-signed (they are verification bookkeeping, and an
  export follows the record's evidence instead); the state ref itself is trusted state — write
  access to it is the state token, so a writer that recomputes every digest is indistinguishable
  from a legitimate one;
* a document schema version that older builds can read and upgrade in memory, and unknown
  versions are refused rather than guessed.

A remote `export` reads that document through independent `GET`s, so its snapshot is bracketed by
the monotonic `revision` — which moves on every ledger content mutation — rather than by a
transaction; a writer that committed in between is detected and the export restarts. The other
read-only projections (`status`, `reconcile`) do **not** re-read the revision: they are recent
views of the document, not atomic snapshots. A writer **lease** taken while a read-only projection
runs does not move the revision and is therefore not claimed to be observable: the consumer
re-verifies task state, the claim store and the lease at claim time.

Writing that ref needs `contents: write` for the ledger write only. A GitHub Actions job cannot
scope its job token to a single step, so the workflow does not grant it; the caller supplies a
dedicated fine-grained token (see [`workflow.md`](workflow.md)).

## Single writer, leases and recovery

One repository has one **scanner** writer. A scan takes a global scan lease and a per-repository
lease before any write; a second writer fails fast with a state-conflict exit code instead of
waiting and then acting on stale state. Leases have an expiry (the code default is 900 seconds,
`DEFAULT_LEASE_SECONDS` in `upstream_sync.ledger.records`; callers may set any value from one
second up to one day). A takeover is not justified by the clock alone: it requires a liveness
answer for the previous owner, and a liveness check that raises is treated as "still alive"
(fail closed). The local backend additionally holds an OS file lock, so a killed process is
detected and its leases are reclaimed on the next open instead of waiting out the expiry.

These leases fence the **ledger**, not the execution queue. The executor role
(`execution_owner`) has its own coordination: the reference consumer keeps a separate claim
store with one row per task id under its own OS lock and its own leases, so a claim never waits
on a scan lease and a scan never waits on a claim (the two are proved independent by the test
suite). `execution_owner = "disabled"` authorizes no claims at all.

A claim is a decision about two sources, so the consumer re-reads both immediately before its
first claim of a batch: the configuration file (an `execution_owner` change is honoured at claim
time) and the target's current issues (one complete issue walk through the product's read-only
adapter). A task whose recorded issue is closed, missing, edited, foreign or no longer carries the
task id is refused, and any failure to confirm that state claims nothing for the batch. This is
deliberately **not** one atomic transaction with GitHub: a close or a revocation in the window
between the re-check and the claim row is not detected, and a `CLAIMED` snapshot is not proof that
the issue is still open. The executor re-confirms the authorization before it starts and owns
cancelling a running task.

Read-only projections never take a lease: a `status`, `export`, `reconcile` or dry run must not
make a concurrent `--apply` fail.

## GitHub integration

`upstream_sync.github` is the only module that talks to the network:

* the host is fixed to `https://api.github.com`; redirects off that host are refused, and a URL
  that carries userinfo is rejected;
* the REST API version is pinned per request, and a successful response must confirm the selected
  version; a missing confirmation is treated as "response shapes cannot be trusted" (fail
  closed);
* pagination is complete (follow `Link: rel="next"`), never a silent partial page;
* retries are bounded, jittered and only for idempotent requests; rate limits and 5xx are retried,
  `Retry-After` is honoured; a non-idempotent write is never retried;
* repository visibility is part of every repository read, and the issue writer refuses a
  private→public write.

## GitHub Actions integration

The reusable workflow (`.github/workflows/watch.yml`) is the scheduled entry point. Its design
rules are:

* a caller supplies `config_path`, `mode` (`dry-run` or `apply`) and an explicit `tool_ref` — a
  full 40-character commit SHA of this repository; a branch, tag or short SHA is rejected before
  checkout or install;
* the caller's repository (and its commit) is checked out; the tool repository is fetched at the
  pinned `tool_ref` and never checked out in the caller's place;
* every third-party action is pinned to a full commit SHA, and permissions are declared
  explicitly: `contents: read` at workflow level, `issues: write` only in the separate apply job;
* `mode: apply` with remote state requires the dedicated `state_token` secret; without it the
  preflight fails closed (step exit `1`) before the scan runs, so no issue or ledger write can
  happen;
* dry-run and apply are separate jobs so the write permission exists only where the write exists;
* the workflow never interpolates untrusted expressions into a `run:` block; inputs reach the
  shell through environment variables only.

## Scheduling and catch-up

* The example schedule runs every six hours at minute 17 (`17 */6 * * *`) plus a manual dispatch,
  and forks must enable Actions by hand before a schedule runs.
* GitHub disables scheduled workflows after 60 days without repository activity; re-enable them
  from the Actions tab. Nothing is lost: the ledger cursor records the last processed commit and
  the next run plans every commit since then as bounded contiguous ranges.
* A delayed run does more work; it never skips history and never duplicates a task, because
  identity is the task id rather than the run.
* Callers and the reusable workflow use distinct concurrency groups, so two runs for one
  repository serialise instead of cancelling each other; the ledger's single-writer lease is the
  real guard even if the groups are bypassed.
* The schedule exposes no re-baseline input: a re-baseline is an operator decision, performed
  locally.

## Contract authority and consumer pinning

`contracts/issue-task/v1` is the single authoritative definition of the task envelope and is
frozen and hash-pinned. A consumer pins a full commit SHA (never `main`, a tag or `latest`) and
can prove its vendored copy byte-identical with `upstream-sync contract verify --against`. Changing
a contract file requires a protocol revision published as a new directory (`v2/`) and review by the
contract owner — never an edit in place. [`PINS.md`](PINS.md) describes the pin block.

## Failure handling

Rules for failures are stated once, in [`error-handling.md`](error-handling.md): exit codes, the
bounded retry/backoff behaviour, the fail-closed rules and what `BLOCKED` means operationally.
The design rule is short: a failure is always reported as a failure, with the code that lets a
caller branch on it; nothing is turned into "no updates", and nothing is repaired implicitly.

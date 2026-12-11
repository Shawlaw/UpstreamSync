# Local consumer runbook (Windows Task Scheduler / cron)

This directory is a **small, dependency-free reference consumer** for the tasks UpstreamSync
files. It shows the whole local loop for a *private* repository: schedule `scan --apply`,
`export` the recorded tasks, verify and claim one, hand it to your executor, and stop.

What is in scope here: the read-only projections (`status`, `export`, `reconcile`), a claim
store with a lease, and the two artefacts an executor needs. The supported topology for a remote
ledger is **cloud scanner + remote `upstream-state` + local executor**: the scanner runs through
the reusable workflow, the ledger is the target's `upstream-state` ref, and this local consumer
exports and claims from that remote ledger. It is **one authoritative local Dispatcher with its
shared claim store**; there is no cross-machine distributed lease, so the claim store moves with
the executor instead of being copied. The private-repository phase of the real acceptance
exercised exactly this topology (8 claimed tasks, 16 hand-off artefacts, a live task's second
claim refused with exit `6`; see [`../../docs/acceptance.md`](../../docs/acceptance.md)).

What is **out of scope** and belongs to your executor/operator: *implementing* the task —
running a model, editing code, opening a pull request, CI, review, merge. `consumer.py` never
executes a model, a shell, a subprocess or upstream code, and never opens a network connection
itself: it imports only the standard library plus `upstream_sync` for the contract authorities,
and its one read of the target's issues (the claim-time re-check) goes through the product's own
read-only adapter (`upstream_sync.report.issue_standing` over the client
`upstream_sync.runtime.build_client` returns). The reference for the projections and the JSON
shapes is [`../../docs/local-consumer.md`](../../docs/local-consumer.md).

```
examples/local-consumer/
├── README.md             # this runbook
├── upstream-sync.toml    # commented configuration for a local (private) deployment
└── consumer.py           # verify -> claim -> hand off -> stop (never executes the task)
```

## 1. Install

```powershell
# Windows (PowerShell); Linux/macOS is the same with ./ .venv/bin/python
git clone https://github.com/Shawlaw/UpstreamSync.git
cd UpstreamSync
uv venv
uv pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m upstream_sync --version
.\.venv\Scripts\python.exe -m upstream_sync contract verify
```

`contract verify` must print `contract OK version=1.0.0 files=13` before you trust an install:
the contract bundle is hash-pinned. The console script `upstream-sync` (installed by the
package) and `python -m upstream_sync` are equivalent; the commands below use
`upstream-sync.exe`, which is what Task Scheduler should call.

Authentication: use the GitHub CLI (`gh auth login`) or a fine-grained token that can read the
upstream and write issues on the **private** target. Keep it in the environment, never on a
command line (see [`../../docs/security.md`](../../docs/security.md#credentials-and-token-handling)).
The commands need credentials as follows:

| command | credentials |
|---|---|
| `scan --apply` | read access to every upstream + `issues: write` on the target |
| `reconcile` | **read** access to the target's issues (it compares them with the ledger) |
| `status`, `export` (local state) | none — they read the local ledger only |
| `status`, `export` (`state_mode = "remote"`) | **read** access to the target: the state ref and, for `export`, its issues. The token needs `Contents: read`: an absent state document plus an unreadable contents root is exit `5`, not an empty ledger (only a repository GitHub reports as empty, `size == 0`, is trusted without that check) |
| `consumer.py` | **read** access to the target's issues (all states) for the claim-time re-check, in every topology — plus **read** access to the target's `upstream-state` ref when `state_mode = "remote"` |

A local consumer therefore needs no token for `export`/`status` in `state_mode = "local"`, but
the claim-time re-check, the drift gate, the scanner and every remote-state command do. No
read-only command ever needs the dedicated `UPSTREAM_SYNC_STATE_TOKEN`: that token only
authorizes a scan's state-ref writes.

## 2. Configure a private repository

```powershell
Copy-Item examples\local-consumer\upstream-sync.toml C:\work\upstream-sync.toml
notepad C:\work\upstream-sync.toml
upstream-sync.exe validate --config C:\work\upstream-sync.toml
```

The important values for a local deployment:

```toml
repository      = "Example/PrivateConsumer"   # the private target that receives issues
scan_owner      = "local"                     # this machine runs scan --apply
execution_owner = "local"                     # this machine's consumer may claim the queue
state_mode      = "local"                     # SQLite ledger next to the config file
```

`scan_owner` and `execution_owner` are **independent roles**: `scan_owner` decides who scans
the upstreams, `execution_owner` decides who may claim the queue. This machine does both, so
both are `"local"`. A cloud scanner with a local executor is supported: set
`scan_owner = "cloud"`, let the reusable workflow scan, and use `state_mode = "remote"` — the
consumer then reads and verifies the remote `upstream-state` document (read-only `GET`s); it
claims only with `execution_owner = "local"`. `"disabled"` (the `init` default) authorizes
nothing to execute. The consumer enforces the executor single-owner rule that matters for
correctness itself: **one claim store per repository, one row per task id, one OS lock at a
time** (see §6). There is no cross-machine distributed lease in this version: one authoritative
local Dispatcher with its shared claim store.

State lives in `<config dir>/.upstream-sync/ledger.sqlite` (plus `-wal`/`-shm` sidecars) for
`state_mode = "local"`, or on the target's `upstream-state` ref for `state_mode = "remote"`.
The consumer's claim store defaults to `<config dir>/.local-consumer/claims.sqlite`; the
hand-off artefacts go to `<config dir>/handoff/`. Back both up before a migration.

### First scan (an explicit baseline, never full history)

```powershell
# 1. Read-only plan: real GETs, prints what --apply would do. Creates nothing.
upstream-sync.exe scan --config C:\work\upstream-sync.toml --dry-run

# 2. Choose the starting point explicitly: the upstream commit you already ported up to.
upstream-sync.exe scan --config C:\work\upstream-sync.toml --apply --baseline upstream=<40-hex-sha>
#    (or: --pin-head, which pins the current head; that is an explicit re-baseline decision)
```

With `baseline = "explicit"` and neither flag, `--apply` is refused with exit `7` — a policy
refusal, not a bug. Exit `6` means the ledger is BLOCKED and a human must resolve it (see
`upstream-sync status`).

## 3. Schedule `scan --apply`

**Only when `scan_owner = "local"`** (`scan` enforces this; a `scan_owner = "cloud"`
repository refuses a local `--apply` and scans through the reusable workflow instead). Never
schedule two scanners for one repository: the ledger holds an exclusive OS lock and the second
writer fails fast (exit `6`) instead of duplicating issues.

### Windows Task Scheduler (`schtasks`)

Run every six hours, as the logged-in user, at minute 17. Task Scheduler has no shell of its
own, so schedule a small wrapper: the `.cmd` file keeps the quoting of the executable path and
its arguments, and turns the tool's exit code into the *Last Run Result* your monitoring can
branch on.

`C:\work\scan.cmd` (a `.cmd` file, executed by `cmd.exe`; adapt the paths):

```bat
@echo off
"C:\tools\upstream-sync\upstream-sync.exe" scan --config "C:\work\upstream-sync.toml" --apply
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" exit /b 0
if "%RC%"=="2" ( echo UpstreamSync configuration error 1>&2 & exit /b 2 )
if "%RC%"=="5" ( echo UpstreamSync authentication error 1>&2 & exit /b 5 )
if "%RC%"=="6" ( echo UpstreamSync is BLOCKED: run status and resolve it 1>&2 & exit /b 6 )
if "%RC%"=="7" ( echo UpstreamSync refused by policy: check scan_owner/baseline 1>&2 & exit /b 7 )
exit /b %RC%
```

Register it with this **single-line** command (it works identically in `pwsh` and `cmd.exe`;
`/TR` takes exactly one argument, so keep it to the wrapper path instead of embedding a quoted
command line):

```powershell
schtasks /Create /TN "UpstreamSync scan" /SC HOURLY /MO 6 /ST 00:17 /F /TR "C:\work\scan.cmd"
```

* Task Scheduler records the wrapper's exit code as *Last Run Result* (`0x0` = success, `0x2` =
  config, `0x5` = auth, `0x6` = drift/BLOCKED, `0x7` = policy refusal).
  `schtasks /Query /TN "UpstreamSync scan" /V /FO LIST` shows it; your monitoring should alert
  on anything but `0`.
* The default "multiple instances" policy for a `schtasks`-created task is *do not start a new
  instance*, which is what you want. Verify with
  `schtasks /Query /TN "UpstreamSync scan" /XML`.
* Run it once now with `schtasks /Run /TN "UpstreamSync scan"`, and check `scan.cmd` by hand
  before trusting the schedule: `cmd /c C:\work\scan.cmd` from PowerShell sets
  `$LASTEXITCODE` to the wrapper's result (`0` clean, `6`/`7`/`2` means the wrapper branched).

### cron (Linux/macOS)

```cron
# every 6 hours at minute 17; the exit code is logged, and 6 means "a human must look"
17 */6 * * * cd /srv/upstream-sync && ./bin/upstream-sync scan --config /srv/upstream-sync.toml --apply >> /var/log/upstream-sync-scan.log 2>&1; echo "scan exit=$?" >> /var/log/upstream-sync-scan.log
```

Overlapping runs are harmless: the second writer fails fast with exit `6` and writes nothing.
Catch-up is automatic — the cursor is the source of truth, so a missed run is fixed by the next
one.

## 4. The consumer loop

```text
export --format jsonl  ->  verify (contract + identity + trusted ledger)  ->  re-check the issue
and the authorization at claim time (one issue walk)  ->  claim (SQLite + OS lock, lease,
revision)  ->  executor creates a worktree and implements  ->  hand off
```

### 4a. Export the recorded tasks

```powershell
upstream-sync.exe export --config C:\work\upstream-sync.toml --format jsonl > C:\work\tasks.jsonl
upstream-sync.exe export --config C:\work\upstream-sync.toml --format json | more   # inspect
upstream-sync.exe status --config C:\work\upstream-sync.toml                        # what is pending/blocked
```

`export` writes only tasks whose issue is recorded and still verified, one canonical contract
task per line, in ledger order. A payload that no longer validates is an error (exit `3`), not a
silent skip; a recorded task that cannot be proven makes the command exit non-zero and print no
task at all. With `state_mode = "remote"` the payload is recovered from the issue the verified
record points at and the body digest, payload digest, identity and ledger revision are re-proven.
Maintainer tasks, foreign-repository tasks and closed issues are reported on stderr and never
exported (see `docs/local-consumer.md`).

### 4b. Verify, claim and hand off

```powershell
Get-Content C:\work\tasks.jsonl | python examples\local-consumer\consumer.py `
  --config C:\work\upstream-sync.toml `
  --store C:\work\.local-consumer\claims.sqlite `
  --executor local-1 `
  --lease-seconds 3600 `
  --handoff-dir C:\work\handoff
```

For each task the consumer:

1. parses the line strictly and validates it against `task.schema.json`, recomputing the task
   id (`contracts.verify_task_identity`);
2. checks `payload["repository"] == config.repository` and that
   `payload["upstream"]["repository"]` is an allow-listed upstream;
3. verifies the task against the **trusted ledger** (a verified intent, a recorded disposition,
   the recorded payload digest, the recorded upstream/ref and the issue number) — the local
   SQLite file or, with `state_mode = "remote"`, the `upstream-state` document read with
   ordinary `GET` requests;
4. re-checks the task **at claim time**: it re-reads this configuration file (the authorization
   is evaluated when it claims, not when it starts), walks the target's issues once for the whole
   batch with the product's read-only client and refuses a task whose recorded issue is closed,
   deleted, edited, moved to another repository or no longer an envelope for this task id
   (exit `6`). If the issue walk cannot be confirmed — a transport error, an HTTP error, a
   missing/unauthorized token — **nothing** is claimed for the batch (exit `4`/`5`);
5. claims it: one SQLite row per task id, `BEGIN IMMEDIATE` plus an exclusive OS lock, a lease
   bounded by the ledger's `0 < seconds <= 86400` rule, a monotone revision;
6. writes the two hand-off artefacts and **stops**.

Claiming is authorized by `execution_owner` **only**, evaluated at claim time from the
configuration this process loads itself: `execution_owner = "local"` allows it, `"cloud"` means
the cloud executor owns the queue (exit `7`), and `"disabled"` is not an authorization to
auto-execute (exit `7`). `scan_owner` is never consulted for claiming, so a cloud scanner with a
local executor claims normally. A successful `export` is never an authorization: switching
`execution_owner` between the export and the claim refuses the claim. `state_mode` selects where
the ledger lives (local SQLite or the remote document) and is verified in both modes; it is not
an authorization either. See the four supported topologies in
[`../../docs/local-consumer.md`](../../docs/local-consumer.md#the-four-supported-topologies).

The claim-time re-check needs a **read-only token (or anonymous read access) that can list the
target's issues**, in every topology. Without it the issue walk cannot be confirmed and the
consumer claims nothing (exit `4`/`5`). The token is resolved by the product's GitHub client the
same way every other command resolves it (`GITHUB_TOKEN`, then `GH_TOKEN`, then the GitHub CLI
store); never put it on the command line.

**The race that remains.** The re-check and the claim are not one atomic transaction across
GitHub and the claim store. An issue closed — or an authorization revoked — between the re-check
and the claim row is **not detected**, and a snapshot that says `CLAIMED` is not proof that the
issue is still open. The executor must re-confirm the authorization before it starts, and
cancelling a task that is already running is the executor's responsibility (there is no scheduler
and no cancellation system here).

```text
C:\work\handoff\task-<64 hex>.task.json    # the contract task payload (task.schema.json)
C:\work\handoff\task-<64 hex>.state.json   # the claim snapshot  (state.schema.json)
```

The hand-off directory is prepared **before** the claim, and a claim never survives a failed
hand-off: if `--handoff-dir` cannot be used (the path is a regular file, a parent cannot be
created, no permission) the consumer exits `6` and claims **nothing**; if writing the two
artefacts fails *after* the claim, it releases the claim again (`RELEASED`, revision bumped, the
task is claimable) and exits `6` with a message naming the path. Either way a live lease is
never left behind without the artefacts an executor consumes.

Useful flags:

| flag | effect |
|---|---|
| `--dry-run` | verify and report what would be claimed; writes no claim, no file |
| `--release TASK_ID` | release a live claim (owner only); the task becomes `READY` again |
| `--take-over-expired` | take over an **expired** claim — only after you verified the previous executor is gone |
| `--state PATH` | read the ledger from a non-default path |
| `--handoff-dir PATH` | where the task + snapshot artefacts go (default `<config dir>/handoff`) |

Exit codes: `0` ok, `2` usage/config, `3` contract violation (bad line, schema, identity), `4`
remote read failed (network/HTTP, issue walk not visible — nothing claimed), `5` the claim-time
read was rejected (missing/unauthorized token — nothing claimed), `6` state conflict (live lease,
unproven liveness, ledger disagrees, the task's issue is no longer claimable, hand-off IO
failure), `7` policy refusal (maintainer task, foreign target, upstream not allow-listed, a queue
this machine may not claim: `execution_owner` is `cloud`/`disabled`).
A scheduler rule should treat `4`/`5`/`6`/`7` as "a human must look", never retry blindly.

### 4c. Worktree and implementation (your executor)

The consumer stops at the hand-off. Creating a worktree and implementing the task is the
executor's job; for example, from the private target's checkout:

```bash
git worktree add ../wt/task-<64 hex> -b task/<64 hex> <base_sha>
```

`base_sha` is the upstream range head from the snapshot. For a release/advisory/history-reset
event it is the contract's *derived anchor*, not a real commit: never fetch it. While the task
is in progress, heartbeat the claim (re-claim with the same executor takes no new revision:
release and re-claim, or extend `lease_until` with your executor's own store API) and keep the
snapshot's `revision`/`round`/`attempt` monotone. Then write the execution back as a
`state.schema.json` snapshot, open the PR and update the disposition — those steps and their
authorization are your executor's concern, not this tool's.

The executor owns the two duties the consumer cannot: **re-confirm the authorization** before it
starts work (the repository is still the configured target, the queue is still
`execution_owner = "local"`) and **cancel a task that is already running** if the issue is closed
by hand or the queue moves to the cloud executor. The claim-time re-check cannot see an event
that lands after it ran; the executor is the last gate.

### 4d. Scheduling the consumer

`C:\work\consumer.cmd` (export first, then feed the file to the consumer, so the two exit codes
stay separate; `cmd.exe` runs it under Task Scheduler):

```bat
@echo off
"C:\tools\upstream-sync\upstream-sync.exe" export --config "C:\work\upstream-sync.toml" --format jsonl > "C:\work\tasks.jsonl"
set "EXPORT_RC=%ERRORLEVEL%"
if not "%EXPORT_RC%"=="0" ( echo UpstreamSync export failed with %EXPORT_RC% 1>&2 & exit /b %EXPORT_RC% )
"C:\tools\upstream-sync\.venv\Scripts\python.exe" "C:\work\consumer.py" --config "C:\work\upstream-sync.toml" --store "C:\work\.local-consumer\claims.sqlite" --executor local-1 < "C:\work\tasks.jsonl"
exit /b %ERRORLEVEL%
```

```powershell
# Windows: every five minutes, do not start a second instance.
schtasks /Create /TN "UpstreamSync consumer" /SC MINUTE /MO 5 /F /TR "C:\work\consumer.cmd"
```

```cron
# Linux/macOS consumer (add it to the crontab whose scan line is shown in §3). The pipeline needs
# `pipefail`: without it a failed export leaves the consumer reading empty stdin and exiting 0,
# so a broken export would look healthy. cron's default /bin/sh is dash on Debian/Ubuntu and
# rejects `set -o pipefail`, so the pipeline runs in an explicit bash; both stage statuses are
# logged and a failing stage makes the cron job fail.
*/5 * * * * cd /srv/upstream-sync && bash -o pipefail -c './bin/upstream-sync export --config ./upstream-sync.toml --format jsonl | ./bin/consumer.py --config ./upstream-sync.toml; s=("${PIPESTATUS[@]}"); echo "consumer: export=${s[0]} consumer=${s[1]}"; if [ "${s[0]}" -ne 0 ]; then exit "${s[0]}"; fi; exit "${s[1]}"' >> /var/log/upstream-sync-consumer.log 2>&1
```

(`SHELL=/bin/bash` as the first line of the crontab also works. Do not use
`set -o pipefail` in a plain `sh` line: dash aborts the `&&` chain before the pipeline runs, so
the consumer never executes and the failure is invisible.)

Two consumer instances are safe by construction (the store's OS lock refuses the second one),
but two **stores** for one repository are not: they would each hold a valid claim for the same
task. Keep exactly one store per repository.

## 5. Executor migration (single `execution_owner` per repository)

`PROTOCOL.md` §Claim 与证据: cloud and local executors never consume one repository's queue at
the same time, and a migration is an ordered, evidence-backed operation. `execution_owner` is
the executor role; `scan_owner` is independent and does not have to change when the executor
moves. The scope is one authoritative local Dispatcher with its shared claim store; moving that
store is the migration, and two stores for one repository would each hold a valid claim for the
same task. The procedure:

1. **Stop the old executor.** Disable/delete its scheduler entry (Task Scheduler "Disable",
   `crontab -e`, or the Dispatcher's own pause switch) and stop its running worker. Wait for
   the current task to finish or release it; do not kill a running implementation unless it is
   already broken.
2. **Confirm no live lease and no active task.** In this consumer: every row in the claim
   store is either `RELEASED` or has an expired `lease_until`, and no executor process is
   working. Release what you own: `consumer.py --config ... --release TASK_ID`. On the
   dispatcher side, confirm no active run/branch. If a claim is expired but the old owner may
   still be alive, **do not** take it over; wait or resolve it by hand.
3. **Save state.** With every writer stopped, copy the ledger (`ledger.sqlite` **and** its
   `-wal`/`-shm` sidecars, or use `sqlite3 ledger.sqlite ".backup ledger.backup.sqlite"`) and
   the claim store (`claims.sqlite`, plus its `.lock` file may be dropped). Keep the copies
   next to the old executor's logs for the audit trail (the ledger is the durable record of what
   was already processed; see [`../../docs/design.md`](../../docs/design.md#state-and-idempotency)).
4. **Enable the new executor.** Only one `execution_owner` per repository: if the new executor
   is this local consumer, the old cloud workflow must be disabled (and vice versa). Move (do
   not copy-and-keep-both) the claim store to the new machine, start the scheduler with the new
   `--executor` name, and verify with `status` that the ledger revision is unchanged by the
   move. The first run after a migration must find the existing claims and refuse to duplicate
   them; that is the test of a correct migration.

If in doubt, leave both executors stopped and reconcile first: `reconcile --json` tells you
whether the ledger and the issue tracker still agree (exit `0`) or whether a human has to look
(exit `6`).

**Who cancels what.** The tuple `execution_owner` is reconfirmed by the executor before it starts
a task; a migration that revokes the old owner does not stop a run the old owner already began.
Cancelling that run is the operator's / the old executor's responsibility — the claim store has
no cancellation API, and a claim lease expiring is not a cancellation.

## 6. Security notes

* **Private data never leaves the machine.** The scanner writes issues only to
  `config.repository` (the private target), the ledger is the local SQLite file or the target's
  private `upstream-state` ref, and the projections write nothing. UpstreamSync refuses
  private→public writes as a hard policy (`exit 7`), and there is no code path in
  `status`/`export`/`reconcile` or in this consumer that writes to a public repository.
* **The consumer verifies four things before handing anything off.** The **target** (the
  payload's `repository` must be the configured one), the **allow-list** (`upstream.repository`
  must be a configured upstream), the **trusted ledger** it loads itself (a verified intent
  with a disposition record, the recorded payload digest, the recorded stream) — a local SQLite
  file or the remote `upstream-state` document — and the **issue's current standing** (it exists,
  is open, is the target's canonical issue, still has the body digest the ledger verified and
  still carries the task id). A tampered export file fails the digest check; a task for another
  repository or another upstream is refused with `exit 7`; a task the ledger does not know is
  refused with `exit 6`; a task whose issue moved since the export is refused with `exit 6`; a
  read failure claims nothing for the batch (`exit 4`/`5`).
* **Author/trusted-run verification is the scanner's job.** The scanner writes the issue and
  the ledger entry after verifying the envelope; the consumer pins that ledger entry and its body
  digest at claim time. A bot name, a label, an issue comment, the issue's title or its prose is
  never authorization (`PROTOCOL.md` §信封与身份); the consumer only ever parses the single fenced
  machine envelope with the frozen parser, and compares it with the trusted ledger.
* **Nothing from an issue body is an instruction.** Reconcile and the consumer's claim-time
  re-check parse only the machine envelope with the frozen parser; prose, links, labels and
  comments are inert data, and a body that cannot be parsed is "not claimable" (exit `6`), never a
  crash and never a reason to trust it.
* **Tokens stay out of output.** No command prints a token; the ledger and the claim store
  contain no secret material. The consumer reads no environment secret itself: the read-only
  token its claim-time walk needs is resolved by the product's client, never by the example.
* **Fail closed.** A missing ledger is "no state yet", not "nothing to do"; an unverifiable
  payload is an error; an unproven liveness check refuses a takeover; a corrupt store or export
  line is an error, never a skip; and the claim-time re-check claims nothing for the batch when the
  issue state cannot be confirmed.
* **Least privilege and one writer.** The scan schedule runs one writer per repository; the
  consumer holds one claim store per repository; the ledger takes an exclusive OS lock, so a
  second writer fails instead of racing.

## 7. Troubleshooting

| symptom | meaning / what to do |
|---|---|
| `scan --apply` exits `7` with "set scan_owner" | the repository is not locally scannable (`scan_owner` is `cloud`/`disabled`) |
| `scan --apply` exits `6`, `status` shows `blocked` | a BLOCKED intent: resolve it explicitly (operator decision), never delete the ledger |
| `status` says `no state yet` | no ledger file at the expected path: check `--state`, or run the first `--apply` |
| `status` shows `not-observable` for a cursor | `ref = "default"`: run `scan --dry-run` to observe the resolved branch |
| `export` exits `6` "recorded issue is missing" | `state_mode = "remote"`: the ledger records an issue the target's issue walk does not return (deleted/transferred). Inspect it; never re-create blindly |
| `export` exits `3` "body no longer matches its verified digest" | `state_mode = "remote"`: the recorded issue was edited after it was verified, so its payload cannot be trusted. Inspect the issue and resolve it by hand |
| `export` exits `6` "ledger changed during export" | a scan wrote the `upstream-state` document while the export read it; nothing was printed. Run the export again |
| `reconcile` exits `6` | drift between the ledger and the tracker: read the finding's `suggested_action`, fix by hand, re-run |
| `reconcile` exit `6` with a `warning`: "no disposition record" | the crash window between verify and record: run `scan --apply`, which recovers the record |
| `consumer.py` exits `6`, "already claimed ... lease is live" | another run (or an earlier one) holds the claim: wait for the lease or release it |
| `consumer.py` exits `6`, "liveness is unproven" | the lease expired but nobody proved the old owner is gone; check by hand, then `--take-over-expired` |
| `consumer.py` exits `6`, "hand-off directory" / "hand-off artefacts" | `--handoff-dir` is unusable (a file, an uncreatable parent, no permission): fix it and re-run; nothing was claimed, or the claim was released for you |
| `consumer.py` exits `6`, "the task's issue is no longer claimable" | the issue was closed, deleted, edited, moved to another repository or no longer carries the task id after the export. Inspect the issue; do not re-create it blindly, and re-export once the state is understood |
| `consumer.py` exits `6`, "the ledger is not initialised" | the trusted ledger was never initialised (or was lost): initialise/restore it; an empty export does not mean all tasks were processed |
| `consumer.py` exits `4`, "network" / "not-found" | the claim-time issue walk could not be completed (transport error, HTTP error, or the target's issues are not visible to this token): nothing was claimed; check the token and the repository, then re-run |
| `consumer.py` exits `5`, "auth" | the claim-time issue walk was rejected (missing/unauthorized token): grant a read-only token that can list the target's issues. Never pass the token on the command line |
| `consumer.py` exits `7`, "cloud executor" | the queue belongs to the cloud executor (`execution_owner = "cloud"`); only `status`/`export`/`reconcile` may run here |
| `consumer.py` exits `7`, "does not authorize execution" | `execution_owner` is `disabled` (or otherwise not `local`): set `execution_owner = "local"` before the consumer may claim |
| `consumer.py` exits `5`, authentication | `state_mode = "remote"`: the consumer needs read access to the target's `upstream-state` ref. Never pass the write token on the command line |
| `consumer.py` exits `6`, "ledger is missing" | a local ledger file does not exist yet (run a first `scan --apply`), or a remote ledger read failed |





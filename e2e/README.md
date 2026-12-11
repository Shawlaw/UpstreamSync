# Real end-to-end acceptance runbook

This directory is the **repeatable** version of the real acceptance that was first performed by
hand against two dedicated GitHub repositories. It contains the orchestrator
[`e2e.py`](e2e.py), the templates the target repository is rendered from, the marker file that
identifies a dedicated test repository, and offline tests in
[`tests/test_e2e_tools.py`](../tests/test_e2e_tools.py).

The entry point for readers is [`docs/e2e.md`](../docs/e2e.md).

## The two repositories, and the hard safety rules

| repository | role |
|---|---|
| `Shawlaw/UpstreamSync-E2E-Upstream` | test data: README, `app.txt`, ordinary commits, annotated tags |
| `Shawlaw/UpstreamSync-E2E-Target` | the scanner's target: `upstream-sync.toml`, the manual caller workflow, issues, the remote `upstream-state` ledger |

These two are the **only** repositories the tooling may create, push to, open or close issues in,
tag, or rewrite history in. `ALLOWED_REPOSITORIES` in `e2e/e2e.py` is an exact allowlist; every
mutating function calls `require_allowed` before it starts a subprocess and exits non-zero with
`refusing to ...` for anything else - including `Shawlaw/UpstreamSync`, `Shawlaw/CamDeck`,
`Shawlaw/AgentLoop`, another owner and look-alike names. The tooling never deletes a repository and
never changes a repository's visibility.

Visibility changes are a manual operator step, never a script: `prepare` creates a new repository as
public and does **not** change the visibility of an existing one, and no code path flips
public/private. An existing repository is adopted when it carries the marker file, whatever its
visibility is (the scripts never inspect it). To repeat the acceptance against a private target,
change the visibility in the repository's settings by hand, re-run the phases and switch it back; the
runbook's issues and the `upstream-state` ref stay in the repository across such a change. If the
private phase needs a different token scope, that is the operator's decision and is outside these
scripts.

Secrets: the tooling never reads, prints, logs or stores a token value. The only secret-related
command it runs is `gh secret list` (names only), every `gh` invocation pins `GH_HOST=github.com`
(an inherited `GH_HOST`/`GH_REPO` cannot redirect it), and the remote ledger write uses the dedicated
`STATE_TOKEN` Actions secret inside the workflow - never the `gh` CLI login. Local CLI steps use
the documented CLI token source (`GITHUB_TOKEN` in the environment or the GitHub CLI auth store);
`e2e.py` only invokes the CLI and never inspects the environment for credentials.

## Prerequisites

* `git` and the GitHub CLI `gh`, authenticated as the owner of both repositories:
  `gh auth status` must succeed and `gh auth setup-git` (or an equivalent SSH key) must let git
  push over SSH. Pushes deliberately use SSH remotes (`git@github.com:...`): `github.com` over
  HTTPS was unreachable from the operator network during the first run while SSH and
  `api.github.com` worked.
* A Python 3.12+ environment with the project installed (`uv venv`, `uv pip install -e ".[dev]"`).
* The tool commit SHA the acceptance runs against: a full 40-character lowercase commit SHA of
  `Shawlaw/UpstreamSync`. Branches, tags and `latest` are refused.
* The secret from [The secret-configuration step](#the-secret-configuration-step) for the apply
  phases.
* Network operations are retried with bounded backoff. A run may take 30-45 minutes; the
  orchestrator polls the Actions run and fails closed on timeout.

## Adopting an existing hand-made test repository

The two dedicated repositories can exist before this tooling does. They were in fact created by hand
first, and the operator then committed the marker file into each of them by hand (upstream head
`74de58e`, target head `a8d5848` at the time of writing). `prepare` **adopts** such a repository: it
reads the existing upstream history and never rewrites it, and it replaces only the marker plus the
files it renders from `e2e/target/*.tmpl` (README, `upstream-sync.toml`, the four workflow files),
with a normal commit and push only when those bytes differ.

For a repository that does not carry the marker yet, do this once by hand (exactly the step the
operator performed):

```console
$ git clone git@github.com:Shawlaw/UpstreamSync-E2E-Upstream.git
$ cp path/to/UpstreamSync/e2e/marker/UPSTREAMSYNC-E2E-MARKER .
$ git add UPSTREAMSYNC-E2E-MARKER
$ git commit -m "e2e: mark this repository as dedicated UpstreamSync end-to-end test data"
$ git push origin main
```

and the same for `Shawlaw/UpstreamSync-E2E-Target`. The marker is the only thing that makes
`prepare` willing to reuse a non-empty repository; without it the repository is refused, never
overwritten.

`prepare` is then idempotent and non-destructive on the current real state:

* an upstream that already has commits is **not** re-seeded: `seed_upstream` reads the head and tags,
  returns `seeded=false`, and makes no commit, tag or push at all (the only history change is the
  explicit `advance-upstream` phase);
* `prepare` never force-pushes and has no delete path;
* the target files are rendered from `e2e/target/*.tmpl` and committed plus pushed **only when the
  bytes differ** from what the repository already contains; a matching checkout reports
  `changed=false` and pushes nothing. The templates are `README.md.tmpl`, `upstream-sync.toml.tmpl`,
  `e2e-scan.yml.tmpl`, `e2e-scan-b.yml.tmpl` (the second caller), `e2e-interrupt.yml.tmpl` (the
  interruption harness) and `e2e-resolve-block.yml.tmpl` (the audited operator action for a
  `create-outcome-unknown` block).

## The exact order of phases

Run every command from the repository root with the project's Python. The work directory defaults
to `out/e2e` (ignored by git); logs and evidence land there.

| # | command | what it proves |
|---|---|---|
| 1 | `python e2e/e2e.py prepare --tool-sha <SHA>` | creates-or-reuses both repositories (idempotent; a hand-made one is adopted once the marker is committed, and a non-empty repository without the marker is refused), seeds only an empty upstream (commits + `v0.1.0` + `v0.2.0`), renders and pushes the target files from `e2e/target/*.tmpl` only when they differ |
| 2 | `python e2e/e2e.py dry-run --tool-sha <SHA>` | first-baseline dry run: real read-only API calls, `contract OK`, the pinned install line, `planned=0, created=0` |
| 3 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 0` | the first apply pins the remote ledger (a `baseline = "head"` first scan plans nothing) |
| 4 | `python e2e/e2e.py advance-upstream --commits 1 --tag v0.3.0` | adds real upstream history, creates the annotated tag **and publishes the GitHub Release for it** (a bare tag is not a release event for the product's `release:<id>` stream) |
| 5 | `python e2e/e2e.py dry-run --tool-sha <SHA>` | the plan is no longer empty: `planned>0, created=0` |
| 6 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 2` | **real issue creation** plus the remote ledger CAS: the new commit range and the published release produce two tasks when both streams are tracked |
| 7 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 0` | duplicate suppression: the same range creates no second issue |
| 8 | after `python e2e/e2e.py advance-upstream --commits 1`: `python e2e/e2e.py concurrency --tool-sha <SHA> --expect-created 1` | the manual interruption harness (`e2e-interrupt.yml`, outside the called workflow's watch group) and an ordinary apply are dispatched together: exactly one scan creates the task and the other is refused by the ledger writer lease with exit `6`, with no duplicate task id. `--callers` first adds a unit of upstream work of its own (the lease race consumed the previous one), then records the separate two-caller serialisation observation |
| 9 | `python e2e/e2e.py interrupt --tool-sha <SHA> --kill-after-ms 25000`, then after the observation `python e2e/e2e.py recover --tool-sha <SHA> --lease-wait-seconds 900` | a real `scan --apply` killed by `timeout -s KILL` (a `25000` timer lands after the issue is created but before the record on the current state); `interrupt` records the crash window (an intent without a record or a record without an issue). `recover` polls the ordinary recovery apply until the dead writer's 900 s lease expires: recovery exits `0` with `created=0`, no duplicate task id, and `reconcile` has a record for every task issue |
| 10 | `python e2e/e2e.py local-flow --state out/e2e/local/ledger.sqlite` | the local topology: validate (`0`), explicit-baseline dry run (`0`), `scan --apply` (`0`, one issue in the target, adopted on a re-run), `status` (`0`), `export` (`0`), `reconcile` (`0` or `6`, drift reported and never repaired) and the example consumer claim (`0`) with hand-off artefacts. **Run this phase after every remote-ledger phase and before the private phase**: it leaves one issue the remote ledger does not know, so remote `reconcile` then reports exactly one expected `issue-without-record` finding |
| 11 | `python e2e/e2e.py remote-export` | `export` from the **remote** ledger (`0` with at least one recovered task), `reconcile` (`0` or `6` drift; any other code is a failure) and the example consumer claim (`0` with hand-off artefacts). `--config` is optional: the default is the path `prepare` recorded in `prepare.json`. A non-zero export is a failure, never a blocked row |
| 12 | `python e2e/e2e.py negative --rewrite-upstream` | the safe negative scenarios on the test repositories, each recorded and restored; the rewrite must show the observed product behaviour (dry run exit `0` with `planned=1` and `anomaly: force-push`; apply creates one `upstream.history-reset` issue and the stream blocks with exit `6`, cursor unchanged) and then be restored cleanly (`planned=0`, `anomaly: none`). `--config` is optional and, like every other subcommand, defaults under the session's `--out` |
| 13 | `python e2e/e2e.py collect --out out/e2e` | writes the JSON and Markdown evidence under `out/e2e/`: runs, issue numbers/URLs, the `upstream-state` ref revision and one evidence class per acceptance row. Every run-backed row is derived from this session's phase artefact and re-verified through the API; an older run is never accepted |
| P | **private phase (manual, last)** | flip both dedicated repositories to private by hand, run the read-only projections, the remote-ledger consumer claims, the private→public refusal and the private security stream check, then flip both back to public. This phase has no automation path: the tooling never changes repository visibility |

Every phase re-checks the allowlist. `prepare` additionally refuses unless `gh api user` reports the
owner of the two repositories, and refuses a non-empty repository that does not carry
`UPSTREAMSYNC-E2E-MARKER`. `apply`, `concurrency`, `interrupt` and `recover` refuse unless
`gh secret list --repo Shawlaw/UpstreamSync-E2E-Target` names `STATE_TOKEN`; if it does not, configure
the secret and re-run. `dry-run`/`apply` fail with a non-zero exit code unless the run succeeded
**and** its log shows exactly one `contract OK`, exactly one pinned install line naming the exact
SHA, `scan exit code: 0`, the expected `scan mode:` (the line is required), the target repository and
`state_mode: remote`; `apply` additionally fails unless `created` equals `--expect-created`. Phase
artefacts are bound to the `prepare` session and record the dispatch instant and run id; `collect`
re-reads each recorded run and its log from the API and rejects a run created before that dispatch.

**Final evidence for `1.0.0rc2`.** The committed evidence under
[`evidence/1.0.0rc2/`](evidence/1.0.0rc2/evidence.md) was generated at `2026-12-11T06:04:12Z` from
the session's phase artefacts. It lists 49 Actions runs and 22 issues and certifies 14 `REAL` rows,
3 `MOCK` rows and 3 `NOT TESTED` rows (`remote-ledger-ref`, `interrupt`, `interrupt-recovery`). The
operator's hand evidence (23 `REAL (hand)` rows) and the "not real" table are merged, without
collapsing the two `REAL` kinds, into [`docs/acceptance.md`](../docs/acceptance.md).

**Expected created counts.** `advance-upstream --commits 1 --tag vX.Y.Z` followed by an apply expects
**2** created tasks (one commit-range task plus one release task); `advance-upstream --commits 1`
without `--tag` expects **1** (the commit range only). A bare tag is not a release event.

`negative` requires a task issue from phase 6. It runs the safe mutations and records what the
product actually did on the real repositories:

| scenario | mutation | observed `export` | observed `reconcile` |
|---|---|---|---|
| outside-envelope | prose prepended before the machine envelope | exit `3` (the whole-body digest check fails closed) | exit `0` |
| inside-envelope | one hex character of the task id changed inside the envelope | exit `3` | exit `6` (drift) |
| closed-issue | the recorded issue is closed | exit `0` with an `issue-closed` skip | exit `0` |
| forged-envelope | a **byte-identical** copy of the recorded issue body in a new issue (`gh issue create --body-file`, LF) | exit `0`; the forged carrier is ignored and the same task count is returned | exit `6` with finding `task-id-duplicated` (the suggested action asks the operator to close the duplicate by hand) |
| history-rewrite | only with `--rewrite-upstream`: one amended head commit force-pushed (same tree, same parent), then restored | dry run exit `0` with `planned=1`; in the verbose report the commits stream shows `anomaly: "force-push"` and the cursor stays at the old SHA. An apply creates exactly one issue labelled `upstream.history-reset` (title "Re-baseline … after an upstream history rewrite") and the stream then blocks with scan exit `6` while the commits cursor remains unchanged | after the restore the dry run is clean again: exit `0`, `planned=0`, `anomaly: "none"`, "no new commits since <old sha>" |

The forged scenario follows the by-hand sequence exactly: read the recorded issue's body, create a
new issue with a byte-identical copy, verify the copy byte-for-byte, export (exit `0`, task count
unchanged), reconcile (exit `6` with `task-id-duplicated`), then close the forged issue and clear its
body and reconcile again (`0`). Nothing is cleared before the reconcile observation. Only when
`--rewrite-upstream` is passed does `negative` amend one upstream head commit and force-push it with a
lease. **The rewrite is reversible by construction**: before amending, the old head is pushed to
`refs/heads/e2e-backup-before-rewrite`; the clone must contain the old commit (`git cat-file -e`);
the restore force-pushes `refs/heads/e2e-backup-before-rewrite:refs/heads/main` with
`--force-with-lease=main:<after>` and deletes the backup ref only after `main` verifiably points at
the old SHA. If the automatic restore fails, the backup ref is kept and the artefact records the
`before`/`after` SHAs plus the exact manual commands - a rewritten repository is never left without a
recorded artefact. Without the flag that row is reported `BLOCKED` and the operator action is named.

`concurrency` races the **manual interruption harness** (`e2e-interrupt.yml`, a workflow that does not
call the reusable workflow and therefore is not in its concurrency group) against an ordinary
`e2e-scan.yml` apply, dispatched in the same second. Either side may win the ledger writer lease
(observed both ways: an apply `planned=1 created=1` against a harness exit `6`, and a harness that
created the task against an apply that failed with `scan exit code: 6`). The row is `REAL` only when
exactly one scan creates `--expect-created` tasks and exits `0`, the other refuses with exit `6`,
and no duplicate task id remains. The old two-caller check is **not** a lease test: two callers of
the reusable workflow are serialised by the called workflow's own group
`upstream-sync-watch-<owner/repo>`, so both succeed and exactly one creates; pass `--callers` to
record that observation as the separate `callers-serialised` row.

`interrupt` kills a real `scan --apply` with the harness timer (the working form converts milliseconds
to seconds; the runner reports exit `124` or `137` when its timer kills the process). It is `REAL`
only when the kill lands in the crash window: the ledger then shows an intent without a record (or a
record without an issue) - for the current one-commit state a `25000` ms timer lands after the issue
is created but before the record. A kill after the lease was taken leaves that lease held for its
900 s lifetime, so an immediate recovery apply is refused with exit `6` (correct fail-closed
behaviour). Run `recover --lease-wait-seconds 900` as a **separate** phase: it polls the ordinary
apply until the lease expires, and the `interrupt-recovery` row is `REAL` only when an apply exits
`0` with `created=0`, every task issue has a record and there is no duplicate task id. If the bound is
hit the row stays `NOT TESTED` and the operator re-runs `recover` after the lease expires.

**Cross-runner evidence (observed).** Two applies of the same configuration on different runners
(runs [48687952097](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48687952097) and
[48687830285](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48687830285)) both
reported `planned=0, created=0`: the second runner read the pinned baseline from the remote
`upstream-state` document instead of planning the same range again. That is the cloud-scanner
topology working as designed — the ledger, not the runner's disk, is the source of truth.

## The secret-configuration step

This step is manual. Do it once for the target repository; the tooling only checks that the secret
**name** exists.

1. GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** →
   Generate new token.
2. Token name `upstreamsync-e2e-state-token`; resource owner `Shawlaw`; expiration 7 days;
   **Repository access: Only select repositories → `UpstreamSync-E2E-Target`**; **Repository
   permissions: Contents → Read and write** (Metadata: Read-only is added automatically). No other
   permission. Nothing is granted for issues — issues are created with the workflow's own
   `GITHUB_TOKEN`.
3. `Shawlaw/UpstreamSync-E2E-Target` → Settings → Secrets and variables → Actions → New repository
   secret → name `STATE_TOKEN` → paste the token.
4. Never paste the token into a chat, a file, a log or a command line; do not use the `gh` CLI
   login as a substitute.

The workflow passes the secret to the two ledger steps only (`state_token:
${{ secrets.STATE_TOKEN }}`); the scan steps use the workflow's job token for issue writes.

## Evidence classes

Every acceptance row in the runbook and in the generated evidence file is labelled with exactly one
of these classes, with a one-line justification:

| class | meaning |
|---|---|
| `REAL` | executed against real GitHub in this acceptance (run URL / issue URL / CLI exit code) |
| `REAL (hand)` | executed by the operator by hand against the same two dedicated test repositories; used only in the public acceptance matrix, never emitted by `collect` |
| `MOCK` | covered by an automated test with in-memory fakes |
| `BLOCKED` | cannot run until an operator action (named in the justification) |
| `NOT TESTED` | neither, and the reason is named |

The classes are derived by `e2e.classify()` from what was actually observed, not asserted by the
caller:

* a `dry-run` can never satisfy an `apply` row (the scan mode in the log must be `apply`);
* `planned=0, created=0` is never real issue creation;
* a `created` count that differs from `--expect-created` is not accepted;
* a local SQLite ledger is never presented as the remote ledger;
* a `remote-export` row is only `REAL` when the remote export exited `0` with at least one recovered
  task **and** the consumer wrote the hand-off artefacts; a non-zero export is `NOT TESTED`, never
  `BLOCKED` (the digest-only limitation is gone, so no row may be blocked for it);
* `MOCK` requires the offline test that covers the row to be named;
* `BLOCKED` requires the operator action to be named;
* a negative scenario is only `REAL` when the phase artefact says `ok=true`, the post-mutation
  reconcile exited the *expected* code recorded by the scenario, and the post-restore reconcile
  returned `0`; a failed scenario artefact can never be `REAL`;
* the history-rewrite row additionally requires the **observed** product behaviour: dry run exit
  `0` with `planned=1` and the `force-push` anomaly, an apply that creates exactly one
  `upstream.history-reset` issue and blocks with exit `6` while the commits cursor stays put, the
  restore, and a clean post-restore dry run (`planned=0`, `anomaly: none`); a restore alone is
  `NOT TESTED`;
* `concurrency` is only `REAL` when the manual interruption harness and an ordinary apply were
  dispatched together, exactly one scan created the expected count and exited `0`, the other exited
  `6`, and no duplicate task id exists;
* `callers-serialised` is only `REAL` when two callers of the called workflow both succeeded and
  exactly one created the expected count (the called workflow's own group serialises them; not a
  lease test);
* `interrupt` is only `REAL` when the kill landed in the crash window: the ledger shows an intent
  without a record or a record without an issue after the interrupted scan;
* `interrupt-recovery` is only `REAL` when a later apply exited `0` with `created=0`, no duplicate
  task id exists and `reconcile` proves a record for every task issue; a lease-bound refusal is
  `NOT TESTED`.

## Acceptance rows

The evidence file has one row per property. A row is only `REAL` when this acceptance run actually
demonstrated it, from its own phase artefact.

| row | demonstrated by |
|---|---|
| `guard-allowlist` | the offline allowlist tests (`MOCK`) |
| `target-templates` | phase 1: the target files match `e2e/target/*.tmpl` for the pinned SHA |
| `prepare-idempotent` | the offline adoption/marker tests (`MOCK`) |
| `secret-state-token` | `gh secret list` names `STATE_TOKEN` (names only) |
| `dry-run` | a real Actions dry run with `contract OK`, the pinned install and `scan mode: dry-run` |
| `apply-create` | a real Actions apply with `created` equal to the `--expect-created` that phase recorded, and the issue list containing those task issues after the baseline pin |
| `apply-repeat` | a later verified apply phase with `planned=0, created=0` and `scan mode: apply` |
| `remote-ledger-ref` | the `upstream-state` ref re-read through the API equals the revision the newest verified apply recorded |
| `local-flow` | phase 10: `validate`, `dry-run`, `apply`, `status`, `export` and `consumer` exited `0`; `reconcile` exited `0` or `6` (drift reported, never repaired). Run after every remote-ledger phase: it leaves one expected `issue-without-record` finding on the shared target |
| `remote-export` | phase 11: `export` exited `0` with at least one recovered task, `reconcile` exited `0` or `6`, and the consumer claimed the task (hand-off artefacts exist) |
| `negative-*` | phase 12: each scenario was detected with its expected exit code and the state was restored |
| `negative-rewrite` | phase 12: the observed force-push anomaly (`planned=1`), one history-reset issue created with the cursor unchanged, then the clean post-restore state |
| `concurrency` | phase 8: the manual harness and an apply raced; one created, one refused with exit `6`, no duplicate task id |
| `callers-serialised` | phase 8 with `--callers`: the tooling first adds one ordinary commit so the observation has its own unit of work, then both callers succeed and exactly one creates (the called workflow's group serialised them) |
| `interrupt` | phase 9: the kill landed in the crash window (intent without a record or record without an issue) |
| `interrupt-recovery` | phase 9: a later apply exited `0` with `created=0`, no duplicate task id, a record per task issue |
| `fault-injection` | the offline network/ledger fault-injection suites (`MOCK`) |

The **private phase** has no generated row: it is a manual visibility flip after the public phases
and before `collect`, so its evidence is the operator's `REAL (hand)` rows in
[`docs/acceptance.md`](../docs/acceptance.md#acceptance-matrix). The committed evidence file in
[`evidence/1.0.0rc2/`](evidence/1.0.0rc2/evidence.md) is byte-stable output of `collect`; do not
hand-edit it.

## Known limits

* **Remote export verifies the whole chain and needs read access only.** With
  `state_mode = "remote"` the export recovers each recorded payload from the target issue the trusted
  record points at and re-proves the ledger digest, the issue association, the body digest, the
  schema and the identity. Any mismatch is fatal (`6` for a missing/moved issue or a moved ledger,
  `3` for an envelope/schema/identity/digest mismatch) and it prints no task at all; it issues
  `GET` requests only and never needs the dedicated state write token. Phase 11 is therefore a real
  acceptance row: `export` must exit `0` with at least one task and the consumer must claim it. If
  the target repository's history has no recorded task yet, the export legitimately emits nothing —
  that is `NOT TESTED`, and phases 1-7 must run first.
* **A killed apply keeps its 900 s lease.** The interruption harness kills a real `scan --apply` at
  an arbitrary point. If that kill happens after the ledger writer lease was taken, the lease is held
  for its full 900 s lifetime (fail closed by design), so an immediate recovery apply legitimately
  exits `6` until it expires. `interrupt` records the crash window as its own row; run
  `python e2e/e2e.py recover --tool-sha <SHA> --lease-wait-seconds 900` later to poll for the clean
  recovery (`created=0`, a record per task issue, no duplicates). If the bound is hit, the
  `interrupt-recovery` row stays `NOT TESTED` and the operator re-runs `recover` after the lease
  expires.
* **Two callers of the reusable workflow are serialised, not raced.** The called workflow's own group
  `upstream-sync-watch-<owner/repo>` serialises its callers, so they cannot provoke the ledger writer
  lease: both succeed and exactly one creates. The lease race in the same `concurrency --callers`
  invocation consumes the pending upstream work, so the tooling adds one ordinary commit first; the
  observation is recorded as `callers-serialised` and is explicitly not a lease test. The real lease
  race is the manual interruption harness (outside that group) against an ordinary apply, which
  `concurrency` dispatches together.
* **The local topology must run last among the public phases, before the private phase.** Its local
  SQLite ledger creates an issue the remote ledger never recorded. Against the remote ledger that is
  exactly one `issue-without-record` finding (severity `error`, "inspect the issue: the ledger that
  filed it is missing, or it came from another state directory"), and it remains after the issue is
  closed. Run phase 10 after the remote-ledger phases; if it ran earlier, that one finding is
  expected and `collect` tolerates exactly it for later rows (the local-topology `reconcile` itself
  already accepts `0` or `6`). Any other finding is never tolerated. The manual private phase runs
  after the local topology and before `collect`; it never changes this artefact, and it restores both
  repositories to public.
* **A failed automatic rewrite restore keeps its backup ref.** `negative --rewrite-upstream` first
  pushes the old head to `refs/heads/e2e-backup-before-rewrite` and restores from it with
  `--force-with-lease=main:<after>`; the ref is deleted only after `main` verifiably points at the old
  SHA. If the restore fails, the artefact (`negative.json`) records `before`/`after` and the exact
  manual commands, and the backup ref still exists on the upstream - use those commands, never a
  plain force push.
* **A bare git tag is not a release event.** The product's release stream reads GitHub **Release**
  objects (`release:<id>`); a tag without a release is correctly ignored. `advance-upstream --tag`
  therefore pushes the annotated tag **and** publishes the GitHub Release
  (`gh release create <tag> --title <tag> --notes "E2E test release"`), guarded by the allowlist and
  never overwriting an existing release (an existing one is reused). Phase 6 expects **two** created
  tasks when the advance added one commit and one release; a run that sees only one task means the
  release was not published (or the release stream was not tracked).
* **A dry run writes no state.** Every Actions dry run before the first apply shows the
  first-baseline plan (`planned=0, created=0`); that is expected and is never counted as creation.
  A later apply on a different runner also reports `planned=0, created=0` because it reads the pinned
  baseline from the remote ledger (observed in real runs 48687952097 and 48687830285).
* **Commit SHAs are recorded, not fixed.** The seeded upstream's SHAs depend on the commit
  timestamps, so every phase prints and stores them in `out/e2e/prepare.json`. The hand-performed
  first run's SHAs (`1fb0393...` and `9b7e01c...`) and the hand-created repository heads
  (`74de58e` upstream, `a8d5848` target) are historical evidence, not reproducible bytes; on the
  current real state `prepare` adopts those heads and reports `seeded=false, changed=false` unless a
  template or the pinned SHA actually changed.
* **macOS is untested** for this tooling (it uses only the standard library and `pathlib`).
* The `gh` CLI must support `gh run list --json`, `gh issue list --json` and
  `gh api repos/<owner>/<repo>`; these are the stable integration points of this runbook.

## Troubleshooting

| symptom | meaning / what to do |
|---|---|
| `refusing prepare: the authenticated GitHub user is ...` | `gh auth login` as the owner of the two repositories |
| `refusing to adopt non-empty repository ... does not carry UPSTREAMSYNC-E2E-MARKER` | the repository exists but is not dedicated test data: choose another dedicated repository name or clean it up by hand; the tooling never overwrites it |
| `refusing to use a throw-away ledger outside the e2e work directory` | pass `--state out/e2e/...` (or a temporary path); the local flow deletes that file |
| `refusing apply: ... does not list a STATE_TOKEN repository secret` | configure the secret from [the secret-configuration step](#the-secret-configuration-step) |
| `the ... workflow run did not succeed` | open the run URL printed in the error; the job result is the CLI exit code |
| `the log does not prove the tool was installed from <SHA>` | the reusable workflow was not pinned to that SHA, or the install step did not run |
| `created=N but the acceptance expected M` | either the upstream has changed since the baseline (advance it and use the new count) or the run did not create what the row expects; read the log |
| `the workflow ran mode='dry-run' but this acceptance row is 'apply'` | the acceptance row and the dispatch disagree; re-run the phase |
| `negative ... no task issue exists` | run phases 1-6 first; the negative scenarios edit the issue an apply created |
| `negative ... unexpected exit codes` | inspect `out/e2e/negative.json`; restore the repository by hand before continuing |
| `forged-envelope ... not a byte-identical copy` | GitHub returned a different body than the one copied; inspect the printed byte lengths and re-run `negative`; nothing is left behind (the forged issue is closed and cleared) |
| `gh release view <tag> failed` | `gh auth status` must allow Releases on the upstream test repository; a release that already exists is reused, never overwritten |
| `history-rewrite FAILED ... manual recovery` | the automatic restore failed; the backup ref `e2e-backup-before-rewrite` is kept. Run the printed manual commands (clone, fetch the backup ref, `git push --force-with-lease=main:<after>`, then delete the backup ref) and verify `main` is the recorded `before` SHA |
| `local-flow ... issue-without-record` | expected when phase 10 ran before a remote-ledger phase: the local ledger's issue is unknown to the remote ledger. The row tolerates exactly that one finding; any other finding is a failure |
| `the remote upstream-state ref does not exist yet` | the apply phases did not run with the `STATE_TOKEN` secret |
| `collect ... no apply.json phase artefact for this acceptance session` | run the apply phases after the last `prepare`; `collect` only accepts this session's phase artefacts |
| `collect ... created before this acceptance dispatched it` | a recorded run id now resolves to an older run; re-run the phase, never edit the artefact |
| `concurrency ... did not produce exactly one creating scan` | read the two run URLs printed; both scans succeeding is a serialisation/queue (or the harness timer won), not a lease refusal; re-run after the queue drains or raise `--kill-after-ms` |
| `interrupt ... did not land in the crash window` | the timer fired at the wrong point; a `25000` ms timer lands in the real crash window on the current one-commit state. Adjust `--kill-after-ms` within the observed window and re-run |
| `recover ... lease is still held` | the 900 s lease from the killed apply has not expired; the `interrupt-recovery` row is `NOT TESTED`; re-run `recover --lease-wait-seconds 900` later |
| rerunning `prepare` | idempotent: an existing dedicated upstream is reused and its history is never rewritten |

## Teardown, and what is left behind

The acceptance writes only to the two dedicated repositories; nothing in this project, in
`Shawlaw/UpstreamSync`, or in any other repository is touched.

What remains and why:

* both dedicated repositories stay public, with the marker file, the seeded upstream history and the
  rendered target files. They are small and they are what makes the next acceptance run idempotent;
  deleting them is a manual operator decision, never a script.
* the target repository keeps the issues the apply phases created (one per real scan) and the remote
  `upstream-state` ref. The `negative` phase clears the forged envelope it creates but leaves that
  issue closed (GitHub has no issue deletion): a closed issue titled `E2E forged envelope (test
  artifact; removed after the scenario)` may exist, and it carries no task identity any more.
* `out/e2e/` (ignored by git) holds the rendered configuration, run logs, `prepare.json`,
  `dry-run.json`/`apply.json` (this session's phase artefact lists), `local-flow.json`,
  `remote-export.json`, `negative.json`, `concurrency.json`, `concurrency-callers.json` (with
  `--callers`), `interrupt.json`, `recovery.json` and the JSON plus Markdown evidence files. Keep it
  for the report; delete it to start from a clean work directory.
* the workflow runs stay in the target repository's Actions history; they are the run URLs cited by
  the evidence file.
* the acceptance `STATE_TOKEN` is a **manual operator credential**: a fine-grained PAT with
  `Contents: read and write` on the test target and a 7-day expiry, stored as an Actions secret
  (only its name is ever read by the tooling). The acceptance does not revoke or rotate it. When the
  acceptance is finished, the operator must **revoke it, or rotate it before the next acceptance and
  confirm the replacement**; automation may not rotate credentials itself. See the release
  checklist in [`docs/acceptance.md`](../docs/acceptance.md).

To start over from scratch, delete the Issues and the `upstream-state` ref in the target repository
and the tags/commits in the upstream repository by hand (or delete and re-create both dedicated
repositories), then run phase 1 again. The scripts have no delete path by design.

## Offline checks (no network, no token)

```console
$ python -m pytest tests/test_e2e_tools.py -q
$ python e2e/e2e.py guard
$ python e2e/e2e.py prepare --help
```

`guard` prints the allowlist and the operations it permits; it never contacts GitHub. The test
module replaces the single `run_command` function with an in-memory fake, so the allowlist,
templates, log parsers, marker rule and evidence classifier are all exercised offline.

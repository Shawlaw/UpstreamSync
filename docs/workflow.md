# Running UpstreamSync from GitHub Actions

`.github/workflows/watch.yml` is the reusable workflow (the scan entry point for GitHub);
`.github/workflows/self-test.yml` is the manual sandbox check in this repository;
`examples/workflows/scheduler-caller.yml` is a copyable caller for other repositories.
`examples/self-test.toml` is the configuration the sandbox run uses.

Nothing here replaces the CLI contract (`docs/architecture.md`, `README.md`): the workflow
only installs the tool, runs `contract verify`, validates the configuration, enforces the
token boundary and then calls `upstream-sync scan`. Every decision the scan makes is the
CLI's, and its exit code is the workflow's result.

## Calling it

```yaml
jobs:
  upstream-sync:
    permissions:
      contents: read      # configuration checkout + ledger read
      issues: write       # only needed for mode: apply
    uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@<FULL_COMMIT_SHA>
    with:
      tool_ref: <FULL_COMMIT_SHA>        # required, 40 lowercase hex characters
      config_path: upstream-sync.toml
      mode: dry-run
    secrets:
      state_token: ${{ secrets.state_token }}   # only for state_mode: remote + apply
```

The same workflow can be started by hand (`workflow_dispatch`) with the same inputs — that is
how the sandbox self-test runs it.

## Inputs

| Input | Type | Default | Meaning |
|---|---|---|---|
| `config_path` | string | `upstream-sync.toml` | Path of the configuration **inside the caller's repository**. The caller's commit is checked out; the tool repository is never checked out in its place. |
| `mode` | `dry-run` \| `apply` | `dry-run` | `dry-run` performs the real read-only API calls and writes nothing. `apply` creates issues and advances the ledger. |
| `tool_ref` | string, **required** | — | Full 40-character lowercase commit SHA of `Shawlaw/UpstreamSync`. A branch, a tag or `latest` is rejected by the first step of the job, before checkout or install. |
| `python_version` | string | `3.12` | CPython used by `actions/setup-python`. |
| `verbose` | boolean | `false` | Print the full JSON report. Without it, only the summary counts and the exit code are printed. |

Secret: `state_token` (optional) — the dedicated ledger token described below.

`tool_ref` and `mode` are the two inputs that select behaviour. A first job
(`validate-inputs`, `permissions: {}`) rejects a malformed `tool_ref` and any `mode` that is
not exactly `dry-run` or `apply`, and both scan jobs `needs:` it — so a typo in `mode` fails
the run instead of skipping both scan jobs and leaving a green no-op. `tool_ref` must match
`^[0-9a-f]{40}$` against the **whole** value (`[[ "$TOOL_REF" =~ … ]]`, so a multi-line value
cannot smuggle a branch name); `mode` is re-validated in the scan job as well. No
`${{ ... }}` expression is ever interpolated into a `run:` block; inputs reach the shell
through `env:` only.

## Permissions model

* Workflow level: `permissions: contents: read`. Nothing else, ever.
* `permissions` are declared explicitly at both workflow and job level so a change in the
  repository default cannot widen them.
* The `validate-inputs` job needs nothing: it declares `permissions: {}`.
* The dry-run job keeps `contents: read`.
* The apply job is the only one that adds `issues: write`, because it is the only one that can
  create an issue. It is a separate job for exactly that reason: a job-level `GITHUB_TOKEN`
  cannot be scoped to a single step, so "the permission exists only where the write exists" is
  expressed as a job split, not a step condition.
* The workflow never requests `pull-requests`, `actions`, `id-token`, `checks`, `packages`,
  `security-events`, `attestations`, `deployments`, `statuses`, `pages` or `discussions`, and
  never uses `write-all`/`read-all`.
* Every third-party action is pinned to a full 40-character commit SHA with a version
  comment (`actions/checkout@11bd719… # v4.2.2`, `actions/setup-python@4237552… # v5.4.0`).
* `actions/checkout` runs with `persist-credentials: false`, so the job token is not left in
  `.git/config` for later steps.

## How the CLI gets its token

The CLI never reads `secrets.*` (that only exists inside expressions); it resolves its token
from `GITHUB_TOKEN`, then `GH_TOKEN`, then `gh auth token`
(`src/upstream_sync/github/api.py`). GitHub Actions does **not** export `secrets.GITHUB_TOKEN`
as an environment variable — an action may use it implicitly (`actions/checkout` does), but a
plain `run:` step sees nothing. The scan step therefore hands it over explicitly:

```yaml
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```

Only the two scan steps receive it; the job-level permissions are still the upper bound
(`contents: read`, plus `issues: write` for apply), so the token cannot do more than the job
was granted. Without it every scan is anonymous: a `state_mode = "remote"` dry run stops with
exit 5 ("a GitHub token is required to read the state ledger"), `apply` cannot create issues,
and private repositories are unreadable.


## The ledger token boundary

`state_mode = "remote"` keeps the ledger on a dedicated `upstream-state` ref of the target
repository (see [`design.md`](design.md#state-and-idempotency) and `PROTOCOL.md` §Claim 与证据).
Writing that ref needs
`contents: write` **for the ledger write only** — and a GitHub Actions job cannot scope its
`GITHUB_TOKEN` to one step: granting `contents: write` at job level would also give the
checkout, the Python setup and `pip install` a write-capable token. That is why the workflow
does *not* grant it.

Instead the caller supplies a dedicated fine-grained personal access token as the optional
secret `state_token`. The workflow hands it to exactly two steps — the fail-closed preflight
and the scan — as the environment variable `UPSTREAM_SYNC_STATE_TOKEN`. The CLI uses that
token for the ledger client alone (`src/upstream_sync/runtime.py`): repository/visibility
reads and issue writes use the normal client, which carries the job token handed to the scan
step as `GITHUB_TOKEN` (see "How the CLI gets its token"). The value is never printed, never
placed in a URL, never written to an artifact.

(A shell step cannot observe a secret it is not given, so the preflight needs the token as
well; it only tests whether the variable is empty — after stripping whitespace, like the CLI
does, so a blank secret fails closed before the scan instead of during it. A job-level `env:`
would have exposed the PAT to `actions/checkout`, `actions/setup-python` and `pip install`,
which is worse.)

Create the token like this:

1. GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens**
   → Generate new token.
2. **Repository access**: only the target repository (the one that receives the issues).
3. **Permissions**: `Contents: Read and write` (the `upstream-state` ledger ref). Nothing
   else — no Issues permission (the issue write uses the job's `GITHUB_TOKEN`), no Actions,
   no Administration.
4. Store it in the caller repository as the secret `state_token`
   (Settings → Secrets and variables → Actions → New repository secret). The secret name is
   your choice; the key passed to the reusable workflow must be `state_token`.
5. Pass it from the caller job, mapped to the key the reusable workflow expects:
   `secrets: { state_token: ${{ secrets.state_token }} }`. If your repository secret has a
   different name, map that name instead — the mapping key must stay `state_token`.

The fail-closed rule ([`security.md`](security.md#permission-separation-and-the-ledger-token):
if the permissions cannot be isolated, disable automatic apply):

* `mode: apply` + configuration `state_mode = "remote"` + no `state_token` → the job stops in
  the preflight step with exit code 1 and an explanatory `::error::`, **before** the scan runs,
  so no issue, cursor or state document is written.
* `mode: apply` + configuration `state_mode = "local"` → no token is required and none is
  read. The SQLite ledger is created on the runner and dies with it: the run cannot
  de-duplicate against an earlier run, so local state inside Actions is only suitable for a
  one-shot dry run or the sandbox self-test, never for a periodic apply.
* `mode: dry-run` → no ledger write at all, so no state token is needed in either mode. An
  existing local ledger (if the caller commits one) is opened read-only; a remote ledger is
  read with the job token the scan step receives as `GITHUB_TOKEN`.

## One scan at a time

Two distinct concurrency groups, and they must never be the same name:

```yaml
# the reusable workflow (.github/workflows/watch.yml) owns this one
concurrency:
  group: "upstream-sync-watch-${{ github.repository }}"
  cancel-in-progress: false

# every caller serialises itself with this one
concurrency:
  group: "upstream-sync-${{ github.repository }}"
  cancel-in-progress: false
```

Rendered for `octo-org/octo-repo`, the called workflow runs in
`upstream-sync-watch-octo-org/octo-repo` and the caller in `upstream-sync-octo-org/octo-repo`.

**Why they must differ.** When a run holds a concurrency group at workflow level and then
calls a reusable workflow that declares the same group, GitHub Actions cancels the run with
"Canceling since a deadlock was detected for concurrency group … between a top level workflow
and a called workflow" — and it does so *before any job record is created*, so the run fails
with nothing to inspect. That silent cancellation is why the reusable workflow hard-bakes its
own group and why a caller must never reuse `upstream-sync-watch-<owner/repo>`. Do not build a
group from `${{ github.workflow }}` inside the reusable workflow: there it resolves to the
*caller's* workflow name and would recreate the collision.

The split is deadlock-free: a second run's *called* job only ever waits for the same named
watch group (held by another run's called job, which is not waiting on this run), while the
caller groups only serialise callers. A second run for the same repository therefore waits
instead of cancelling the first — cancelling an apply mid-flight could leave an issue whose
creation was never confirmed (the ledger intent stays `pending` and the next run adopts the
existing marker, but not being interrupted is cheaper and safer).

Correctness does not depend on the group. The group only avoids wasted work: the ledger's
single-writer lease is the real guard, and a scan that finds the lease held fails fast with
exit code 6 instead of writing twice. The real acceptance observed both facts:

* two callers of the reusable workflow dispatched together are **serialised by the called
  workflow's own group**: both succeeded and exactly one created the task (`created=1` and
  `created=0`), with no duplicate;
* two scanners that are *not* in that group - the manual interruption harness and an ordinary
  apply - race for the ledger writer lease: exactly one creates the task and the other is refused
  with exit `6`, with no duplicate task id;
* an overlapping scanner that loses the lease never writes; the report explains the refusal and
  the summary line below carries the reason.

## Scheduling and catch-up

`examples/workflows/scheduler-caller.yml` uses `17 */6 * * *` (every six hours at minute 17)
plus `workflow_dispatch`.

* **Forks**: scheduled workflows are disabled on a fork until the owner enables Actions by
  hand and runs the workflow once; schedules only use the default branch, so the pinned SHAs
  and the configuration must be there.
* **60-day inactivity**: GitHub deactivates a scheduled workflow after 60 days without
  repository activity. Re-enable it from the Actions tab. Nothing is lost: the ledger cursor
  records the last processed commit, and the next run plans every commit since then as
  contiguous ranges of at most 250 commits. A delayed run does more work; it never skips
  history and never duplicates a task (identity is the task id, not the run).
* Never "catch up" by moving `baseline`: an explicit baseline or `--pin-head` is a
  re-baseline decision that deliberately skips the history in between.

## Dry run and apply

| | `mode: dry-run` | `mode: apply` |
|---|---|---|
| API calls | the same real read-only calls | the same calls |
| Issues | none | created (contract-checked, de-duplicated) |
| Ledger | read only (local file opened read-only; nothing created) | intent → create → verify → cursor → record |
| Permissions needed | `contents: read` | `contents: read`, `issues: write`, `state_token` for remote state |
| Exit code | 0 ok, 2 usage/config, 3 contract, 4 network, 5 auth, 6 stream BLOCKED, 7 policy refusal | 0, 2, 3, 4, 5, 6, 7 |
| Job token | handed to the scan as `GITHUB_TOKEN` | handed to the scan as `GITHUB_TOKEN` |

A dry run is read-only, not exempt from the policy gates: `assert_safe_target` raises
`PolicyError` (exit 7) for a private→public or unverifiable-visibility target before any
write, and an unreadable configuration is exit 2 — so a dry run can fail the job with 2 or 7
just like an apply. That is intentional: seeing the refusal in a dry run is the point.

Run `dry-run` first: it prints the same plan `apply` would execute (`planned`, `created`,
`skipped`, `blocked`, per-stream `next_action`), so a policy refusal or a `BLOCKED` stream is
visible before anything is written.

## Exit codes and job status

The workflow captures the tool's exit code in the scan step, prints it with its meaning in
the summary step, and then exits with it — so the job fails exactly when the tool fails:

| Code | Meaning | Job |
|---|---|---|
| 0 | success: nothing to do, a plan was printed, or the planned writes were applied | success |
| 2 | usage / configuration problem (missing or invalid configuration, `--baseline` misuse) | failure |
| 3 | contract violation (embedded contract, payload, envelope) | failure |
| 4 | network problem after bounded retries (5xx, rate limit) | failure |
| 5 | authentication / authorization problem (missing or insufficient token) | failure |
| 6 | state conflict: at least one stream is `BLOCKED` (rewritten history, missing ref, unreadable advisory API, BLOCKED ledger intent) | failure, needs a human |
| 7 | policy refusal (private upstream → public target, `scan_owner`/`--apply` gate) | failure, needs a human |
| 8 | unexpected internal error | failure |

Steps that run *before* the scan (contract verify, validate, token preflight) fail the job
directly; the summary step still runs (`if: always()`) and says the scan never started.

## Reading a BLOCKED report

Without `verbose` the log shows only the counts, e.g.
`summary: upstreams=1, streams=1, planned=0, created=0, adopted=0, skipped=0, blocked=1, refused=0`,
`scan exit code: 6 (...)` and, for a non-ok report, one safe sentence:
`scan stopped: ... the scan is BLOCKED: security (advisory-api-inaccessible); read blocked[].next_action`.
That sentence is the report's top-level `message`: it names stream names and machine reasons only,
never an upstream id, repository, ref or detail, because the quiet summary is a public log even when
an upstream is private. To see why, re-run the same workflow with `verbose: true` (or run the CLI
locally with the same configuration): the full report names each upstream and stream, with

* `status: blocked` at upstream and stream level,
* `blocked[]` entries with a short `reason` (`rebaseline-required`, `ref-missing`,
  `ref-unreadable`, `advisory-api-inaccessible`, `repository-renamed`, `unreachable`,
  `ref-deleted`, or a ledger `reason` for a stopped intent) and a `detail` string,
* `next_action`, which names the flag to run next.

Typical follow-ups:

* `rebaseline-required` / a `force-push`, `history-reset` or `tag-move` anomaly: one
  `history-reset` task was created (or already existed) and the cursor deliberately stays on
  the last processed commit (the cursor never advances past history it cannot account for).
  Resolve that task, then re-baseline
  explicitly with `--apply --baseline <upstream-id>=<new head sha>` or `--apply --pin-head`.
  The workflow exposes no re-baseline input: a re-baseline is an operator decision, so run it
  locally with the same configuration and a local or remote ledger, never from a schedule.
* `ref-missing` / `ref-deleted` / `ref-unreadable`: fix `[[upstream]].ref` in the
  configuration, or wait for the upstream to restore the ref.
* `advisory-api-inaccessible`: the token cannot read the security-advisory API (GHAS) —
  grant it, or drop `security` from `[[upstream]].track`. It is never reported as "no
  advisories".
* A BLOCKED ledger intent: resolve it explicitly; a dry run already reports it read-only, and
  `--apply` refuses that stream until it is resolved.
* `repository-renamed`: update `repository` (target) or `[[upstream]].repository` to the
  API's canonical `full_name`.

## Sandbox self-test

`.github/workflows/self-test.yml` (manual `workflow_dispatch`) calls `./.github/workflows/watch.yml`
with `config_path: examples/self-test.toml` and the caller's permissions. Run it from the
Actions tab with a real merged commit SHA as `tool_ref`; a `dry-run` proves:

* the tool installs from the pinned `tool_ref` and `contract verify` passes on the installed
  package (embedded contract hashes match),
* `examples/self-test.toml` validates (the summary is written to a file, not echoed: the log
  names no upstream unless `verbose: true`),
* the state-token preflight runs (local state → no token needed),
* the scan step receives the job token as `GITHUB_TOKEN`, so the API calls are authenticated
  (a remote-state dry run would otherwise stop with exit 5) and no longer depend on the
  anonymous rate limit of a shared runner IP,
* real read-only GitHub calls work (the target is `Shawlaw/UpstreamSync`, the upstream is the
  public `AlexxIT/go2rtc`, `baseline = "head"`, so the plan is a first baseline with
  `planned=0` and nothing to write),
* the summary step prints the counts and the job result is the tool's exit code,
* `concurrency` and the pinned-action policy hold in a real run.

Limits — what it does **not** prove, and what needs an isolated target repository:

* `examples/self-test.toml` uses `state_mode = "local"` with `scan_owner = "cloud"`, so
  `mode: apply` is refused by the CLI policy gate with exit code 2 ("a cloud scanner needs
  shared remote state") before any read or write. That refusal is the fail-closed proof; it is
  not an issue-writing test.
* No issue is created and no remote ledger is written, so issue creation, ledger CAS,
  duplicate suppression on a second run (a repeat run must never create a second task) and the
  `state_token`
  boundary with a real PAT are only exercised by an **isolated target repository** with
  `state_mode = "remote"`, `scan_owner = "cloud"`, a fine-grained `state_token` scoped to it,
  and a configuration whose upstream is a repository you are allowed to scan.
* A private upstream cannot be tested here: the self-test repository is public
  ([`security.md`](security.md#private-to-public-data-flow): private upstream data must not reach
  a public repository, its logs or its artifacts). The workflow prints only counts unless
  `verbose: true`, but `verbose` on a public repository is still public — do not enable it with
  private upstreams.
* GitHub-hosted runners are ephemeral, so a local `state_mode` never survives between runs;
  the self-test cannot show cross-run cursor behaviour.

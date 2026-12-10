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

Visibility changes are a manual operator step, never a script: the tooling only creates public
repositories (`prepare` refuses to adopt anything else) and has no code path that flips
public/private. To repeat the acceptance against a private target, change the visibility in the
repository's settings by hand, re-run the phases and switch it back; the runbook's issues and the
`upstream-state` ref stay in the repository across such a change. If the private phase needs a
different token scope, that is the operator's decision and is outside these scripts.

Secrets: the tooling never reads, prints, logs or stores a token value. The only secret-related
command it runs is `gh secret list` (names only), and the remote ledger write uses the dedicated
`STATE_TOKEN` Actions secret inside the workflow - never the `gh` CLI login. Local CLI steps use
the documented CLI token source (`GITHUB_TOKEN` in the environment or the GitHub CLI auth store);
`e2e.py` only invokes the CLI and never inspects the environment.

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
`74de58e`, target head `a8d5848` at the time of writing). `prepare` **adopts** such a repository; it
never rewrites it.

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
  `changed=false` and pushes nothing.

## The exact order of phases

Run every command from the repository root with the project's Python. The work directory defaults
to `out/e2e` (ignored by git); logs and evidence land there.

| # | command | what it proves |
|---|---|---|
| 1 | `python e2e/e2e.py prepare --tool-sha <SHA>` | creates-or-reuses both repositories (idempotent; a hand-made one is adopted once the marker is committed, and a non-empty repository without the marker is refused), seeds only an empty upstream (commits + `v0.1.0` + `v0.2.0`), renders and pushes the target files from `e2e/target/*.tmpl` only when they differ |
| 2 | `python e2e/e2e.py dry-run --tool-sha <SHA>` | first-baseline dry run: real read-only API calls, `contract OK`, the pinned install line, `planned=0, created=0` |
| 3 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 0` | the first apply pins the remote ledger (a `baseline = "head"` first scan plans nothing) |
| 4 | `python e2e/e2e.py advance-upstream --commits 1 --tag v0.3.0` | adds real upstream history (and a tag) after the pinned baseline |
| 5 | `python e2e/e2e.py dry-run --tool-sha <SHA>` | the plan is no longer empty: `planned>0, created=0` |
| 6 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 1` | **real issue creation** plus the remote ledger CAS |
| 7 | `python e2e/e2e.py apply --tool-sha <SHA> --expect-created 0` | duplicate suppression: the same range creates no second issue |
| 8 | `python e2e/e2e.py local-flow --state out/e2e/local/ledger.sqlite` | the local topology: validate, explicit-baseline dry run, `scan --apply` (one issue in the target, adopted on a re-run), `status`, `export`, `reconcile` and the example consumer claim (throw-away local ledger). `reconcile` may legitimately exit `6`: it reports the target's cloud-ledger issues as drift and never repairs them |
| 9 | `python e2e/e2e.py remote-export --config out/e2e/target/upstream-sync.toml` | `export` from the **remote** ledger, `reconcile`, and the example consumer claim: export must exit `0` with at least one recovered task and the consumer must write the hand-off artefacts. A non-zero export is a failure, never a blocked row |
| 10 | `python e2e/e2e.py negative --rewrite-upstream` | the safe negative scenarios on the test repositories, each recorded and restored |
| 11 | `python e2e/e2e.py collect --out out/e2e` | writes the JSON and Markdown evidence under `out/e2e/`: runs, issue numbers/URLs, the `upstream-state` ref revision and one evidence class per acceptance row |

Every phase re-checks the allowlist. `prepare` additionally refuses unless `gh api user` reports the
owner of the two repositories, and refuses a non-empty repository that does not carry
`UPSTREAMSYNC-E2E-MARKER`. `apply` refuses unless `gh secret list --repo
Shawlaw/UpstreamSync-E2E-Target` names `STATE_TOKEN`; if it does not, configure the secret and
re-run. `dry-run`/`apply` fail with a non-zero exit code unless the run succeeded **and** its log
shows `contract OK`, the pinned install line naming the exact SHA, `scan exit code: 0`, the expected
`scan mode:`, the target repository and `state_mode: remote`; `apply` additionally fails unless
`created` equals `--expect-created`.

`negative` requires a task issue from phase 6. It edits an issue body outside the machine envelope
(inert prose) and inside it (a corrupted task id, which must be reported as drift), closes and
reopens the issue, creates and removes a forged copied envelope, and - only when
`--rewrite-upstream` is passed - amends one upstream head commit and force-pushes it with a lease,
then restores the recorded old SHA. Without the flag that row is reported `BLOCKED` and the operator
action is named.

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
* a negative scenario is only `REAL` when the repository was verifiably restored afterwards.

## Acceptance rows

The evidence file has one row per property. A row is only `REAL` when this acceptance run actually
demonstrated it.

| row | demonstrated by |
|---|---|
| `guard-allowlist` | the offline allowlist tests (`MOCK`) |
| `target-templates` | phase 1: rendered from `e2e/target/*.tmpl` with the pinned SHA and pushed |
| `prepare-idempotent` | the offline adoption/marker tests (`MOCK`) |
| `secret-state-token` | `gh secret list` names `STATE_TOKEN` (names only) |
| `dry-run` | a real Actions dry run with `contract OK` and the pinned install |
| `apply-create` | a real Actions apply with `created >= 1` and the expected count |
| `apply-repeat` | a later apply run with `planned=0, created=0` |
| `remote-ledger-ref` | `gh api repos/<target>/git/ref/heads/upstream-state` |
| `local-flow` | phase 8: all local CLI exit codes are `0` and the consumer claimed the task |
| `remote-export` | phase 9: `export` exited `0` with at least one recovered task, `reconcile`'s real exit code is recorded, and the consumer claimed the task (hand-off artefacts exist) |
| `negative-*` | phase 10: each scenario detected the change and restored the state |
| `fault-injection` | the offline network/ledger fault-injection suites (`MOCK`) |

## Known limits

* **Remote export verifies the whole chain and needs read access only.** With
  `state_mode = "remote"` the export recovers each recorded payload from the target issue the trusted
  record points at and re-proves the ledger digest, the issue association, the body digest, the
  schema and the identity. Any mismatch is fatal (`6` for a missing/moved issue or a moved ledger,
  `3` for an envelope/schema/identity/digest mismatch) and it prints no task at all; it issues
  `GET` requests only and never needs the dedicated state write token. Phase 9 is therefore a real
  acceptance row: `export` must exit `0` with at least one task and the consumer must claim it. If
  the target repository's history has no recorded task yet, the export legitimately emits nothing —
  that is `NOT TESTED`, and phases 1-7 must run first.
* **A dry run writes no state.** Every Actions dry run before the first apply shows the
  first-baseline plan (`planned=0, created=0`); that is expected and is never counted as creation.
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
| `the remote upstream-state ref does not exist yet` | the apply phases did not run with the `STATE_TOKEN` secret |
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
  `local-flow.json`, `remote-export.json`, `negative.json` and the JSON plus Markdown evidence
  files. Keep it for the report; delete it to start from a clean work directory.
* the workflow runs stay in the target repository's Actions history; they are the run URLs cited by
  the evidence file.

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

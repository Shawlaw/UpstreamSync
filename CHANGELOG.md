# Changelog

All notable changes to UpstreamSync are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
intends to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**This project has not been released.** The latest version in the tree is `1.0.0rc2`, an internal
release candidate: there is no git tag, no GitHub release and no PyPI publication. The formal state
is **READY_FOR_RELEASE_REVIEW**. Tagging and publishing require the operator's explicit
authorization and the independent review gate recorded in
[`docs/acceptance.md`](docs/acceptance.md).

## [Unreleased]

The release infrastructure for `1.0.0`: the test suite runs on macOS, and the release artefacts are
built, attested and published only by a public GitHub Actions workflow — never on a developer
machine, and without a package index or any secret.

### Added

- **A CI-only release workflow** (`.github/workflows/release.yml`). It is `workflow_dispatch` only,
  with inputs `tag` (an existing `vX.Y.Z` tag), `ref` (a full 40-character commit SHA) and `mode`
  (`build-only`, the default, or `publish`); exactly one of `tag`/`ref` must be given. The `build`
  job checks out the tag's commit (or the pinned commit) without persisting credentials, refuses a
  tag that is missing, lightweight, not the checked-out commit, or whose `v`-stripped name is not
  the version in `pyproject.toml`, then builds the wheel, the sdist, `SBOM.json` and `SHA256SUMS`
  from that committed tree with `tools/release.py`, proves the fresh install, asserts that
  `SHA256SUMS` covers both artefacts, and attests every file in `dist/` with
  `actions/attest-build-provenance` (OIDC and `attestations: write`, no secret). The `publish` job
  runs only for `mode=publish` **with a tag**, behind `environment: release` and with
  `contents: write` as its only permission: it downloads the attested artefact, re-verifies
  `SHA256SUMS`, refuses a release that already exists (or cannot be proven absent), generates the
  notes from the tagged `CHANGELOG.md` section inside the sdist, and creates the release with
  `gh release create --verify-tag` from `dist/*`. Nothing is published to a package index, the tag
  is never moved, replaced or deleted, and top-level `permissions: {}` means a job without its own
  declaration would have no token at all. `tests/test_release_workflow.py` pins every rule
  (triggers, permissions, environment, pins, expression placement, tag/ref selection, tag and
  version guards, artefact and attestation steps, refusal paths) and proves each one is
  load-bearing with a mutation table.

- **A build-only proof of the pipeline before any tag exists.** `release.yml` now accepts a pinned
  commit (`ref`) instead of a tag in `build-only` mode: it checks out exactly that commit, refuses
  a non-SHA, refuses a dispatch that names both sources or neither, refuses `mode=publish` with a
  ref (a release is always an annotated tag), and skips **only** the tag-shape, annotated-tag and
  version-equals-tag checks. The build, fresh-install proof, `SHA256SUMS` assertion, attestation
  and upload are identical, so `gh workflow run release.yml -f mode=build-only -f ref=<full sha>`
  proves the pipeline and produces an attestation bound to that commit while publishing nothing.
  The contract tests prove this twice: statically (the tag guards must sit inside the tag branch,
  the ref guards inside the ref branch) and by executing the real verification step in a scratch
  repository for both sources (a mismatched annotated tag is refused with exit `4`, while the same
  commit is a valid `ref` proof with exit `0`); seven new mutation rows cover the selection rules.

- **macOS in the test matrix.** The `test` job of `.github/workflows/ci.yml` now runs on
  `macos-latest` as well as `ubuntu-latest` and `windows-latest`, for Python 3.12 and 3.13. The
  workflow-contract tests execute the real `run:` blocks under the POSIX bash macOS ships (3.2), so
  the scripts stay free of bash-4-only constructs; the path, encoding, `uv`/`pip` and shell cases
  keep their explicit, reasoned skips instead of silently passing; and the generic workflow lint
  accepts a workflow that declares `permissions: {}` only when every job declares its own
  permissions.

- **`docs/release.md`**, the operator procedure: final independent review, annotated tag on the
  reviewed commit, `mode=build-only` dispatch followed by `gh attestation verify`, then the
  `mode=publish` dispatch gated by the `release` environment, and finally the pin block and
  tracking-issue update. It states that release artefacts are never built on a developer machine,
  that this release publishes no package to a package index, that the workflow needs no secret, and
  that dispatching requires write access while the environment's protection rule is the operator's
  control over publication.

### Changed

- **Version `1.0.0` and the production classifier.** The version is bumped in the three places the
  version test pins (`pyproject.toml`, `upstream_sync.__version__`, `uv.lock`) and the classifier
  is `Development Status :: 5 - Production/Stable`. Nothing is tagged and nothing is published:
  the release workflow does that only after the review gate passes, and a `1.0.0` version in the
  tree before its tag exists is intended.

- **Release documentation follows the infrastructure.** `docs/PINS.md` now says that a released
  artefact is the one the release workflow built from the tag with `python -m build` (recorded in
  the SBOM), that the workflow attests every artefact file, and that the test matrix covers macOS;
  the formal release checklist in `docs/acceptance.md` reflects the macOS row, the attestation row,
  the classifier, the pipeline row and the publication procedure; the version test in
  `tests/test_release_tools.py` and the documented-commands guard expect the release version
  instead of a second hard-coded copy of it.

## [1.0.0rc2] — internal candidate, not released

The internal release candidate after the real end-to-end acceptance: a remote-state export that a
local consumer can trust, the guarded E2E acceptance tooling, the acceptance matrix and release
checklist, a safe one-line explanation for a non-ok scan report, and the `1.0.0rc2` version bump.
It is not a release.

### Added

- **Task export from remote state.** `upstream-sync export` now works with
  `state_mode = "remote"`. The remote `upstream-state` document keeps its digest-only shape: the
  payload is recovered from the target repository issue the trusted record points at, and the
  full chain is re-proven — intent `verified` with `verified_at`/`body_digest`, the recorded
  issue present in a complete all-states issue walk (a missing issue is an error, never a skip),
  the issue URL being exactly `https://github.com/<target>/issues/<recorded number>`,
  `digest_text(body)` equal to the recorded `body_digest` (every body edit is detected), the
  authoritative envelope parse, the local source/repository filters, `payload_digest` equal to the
  recorded digest, the task schema, `verify_task_identity` and
  `payload["task_id"] == record.task_id`. Anything that cannot be
  proven makes the command exit non-zero (`6` for a missing issue / moved ledger, `3` for an
  envelope/schema/identity/digest mismatch) and print **no task at all** — never a skipped line
  and never a partial stream. The remote document is one snapshot: if its revision moves during
  the export the whole run restarts (at most three attempts, then a retryable exit `6`) instead
  of mixing two revisions. Only the ruled skip categories (`maintainer-source`,
  `foreign-repository`, `intent-not-verified` and the new `issue-closed`) leave the exit code
  unchanged. A remote export issues `GET` requests only and never needs (or reads) the dedicated
  `UPSTREAM_SYNC_STATE_TOKEN` write token; a recording transport in the test suite proves it.
- **The example local consumer supports remote state.** `examples/local-consumer/consumer.py`
  no longer requires `state_mode = "local"`: with remote state it verifies each task against the
  `upstream-state` document it loads itself (read-only `GET`s) and claims exactly as before. The
  four supported topologies (local/local, cloud/remote + local executor, cloud/remote + cloud
  executor, cloud/remote + execution disabled) are exercised end to end with the real CLI and a
  real consumer subprocess against an in-memory transport. One authoritative local Dispatcher
  with its shared claim store is supported; cross-machine distributed leases are not claimed.
- **Repeatable real end-to-end acceptance** (`e2e/`): a standard-library orchestrator
  (`e2e/e2e.py`) for the two dedicated GitHub test repositories
  `Shawlaw/UpstreamSync-E2E-Upstream` and `Shawlaw/UpstreamSync-E2E-Target`. It enforces an exact
  repository allowlist before every mutating operation, refuses a foreign or unmarked non-empty
  repository instead of overwriting it, never reads, prints or stores a token value (the only
  secret-related command is a names-only `gh secret list`, and every `gh` call pins the API host),
  renders the target files from `e2e/target/*.tmpl` with a validated pinned SHA, dispatches and
  re-verifies real Actions dry runs and applies, exercises the local topology, the remote export, the
  ledger single-writer lease (the manual interruption harness racing an ordinary apply, plus the
  separate fact that the called workflow's own group serialises two ordinary callers), the crash
  window of an interrupted apply and its later recovery, and the safe negative
  scenarios, and writes a JSON plus a Markdown evidence file under `out/e2e/`. The interruption
  workflow converts the millisecond timer to GNU timeout's seconds form (a real run rejected
  `<n>ms` with exit `125` before the scan ran) and prints a small CLI error envelope, so a lease
  refusal is visible in the log; the `interrupt` row is `REAL` only when the kill lands in the crash
  window and the `interrupt-recovery` row only after a later apply exits `0` with `created=0`, a
  record for every issue and no duplicate. The negative phase
  records what the product actually does: outside/inside envelope edits fail `export` with exit `3`
  (reconcile `0`/`6`), a closed issue is an `issue-closed` export skip (`0`), and a byte-identical
  forged envelope is `task-id-duplicated` drift (reconcile `6`, export `0`). The history-rewrite
  row now records the product's observed behaviour instead of the old assumption: a dry run exits
  `0` with `planned=1` and the `force-push` anomaly on the commits stream, an apply creates one
  `upstream.history-reset` issue and then blocks with scan exit `6` while the commits cursor stays
  put, and after the restore a dry run is clean (`planned=0`, `anomaly: none`). The rewrite is
  reversible by construction: the old head is pushed to a backup ref before the amend, the restore
  force-pushes that ref with `--force-with-lease=main:<after>` and deletes it only after the old
  head is back; a failed restore records the `before`/`after` SHAs and the manual commands in the
  artefact. `advance-upstream --tag`
  publishes the annotated tag's GitHub Release as well, because the product's release stream reads
  `release:<id>` objects and a bare tag is not a release event. `remote-export` resolves its
  configuration from the path `prepare` recorded. Every subprocess has a bounded default timeout
  (120 s) that maps to a network failure (exit `4`) instead of hanging a phase, and the runbook
  states that the local topology must run last: against a shared target it leaves exactly one
  expected `issue-without-record` finding, which `collect` tolerates for later rows and which can
  never hide another finding. Every acceptance row
  is derived by the tooling from this acceptance session's own phase artefacts and classified
  `REAL`, `MOCK`, `BLOCKED` or `NOT TESTED`: a dry run never satisfies an apply row,
  `planned=0, created=0` is never issue creation, a failed negative scenario or an undetected
  history rewrite is never `REAL`, an older run is never accepted, and a local ledger is never
  presented as the remote one. A runbook (`e2e/README.md`, entry point `docs/e2e.md`) documents the
  phase order, the manual fine-grained `STATE_TOKEN` secret step, adoption of a hand-made test
  repository, troubleshooting and teardown; offline tests cover the allowlist, templates, log
  parsers and classifier. `prepare` is idempotent and non-destructive on the current real state: a
  hand-made repository is adopted once its marker file is committed, an existing upstream is never
  re-seeded or force-pushed, and the rendered target files are replaced only when they differ.
- **Acceptance matrix and release checklist** (`docs/acceptance.md`): every tooling and
  hand-verified row with its exact class, run ids and issue numbers (`REAL`, `REAL (hand)`, `MOCK`,
  `NOT TESTED`; the two `REAL` kinds are never merged), plus the formal release checklist with the
  operator actions still open. The final state is READY_FOR_RELEASE_REVIEW, not a release.
- **The audited operator-action workflow is in the tree.** `e2e/target/e2e-resolve-block.yml.tmpl`
  is the reviewed template for the `create-outcome-unknown` resolution the acceptance used in run
  `48711892940`: read-only evidence first, then `Ledger.resolve_block(operator, note, evidence,
  allow_retry)` inside Actions, then an ordinary apply. It keeps `permissions: contents: read` at
  workflow and job level, hands `STATE_TOKEN` to the one resolve step, and never prints a token.

### Fixed

- **The `apply-repeat` classifier now reports the counts it observed.** The row's justification was
  a fixed "(planned=0, created=0)" string and its `details` were empty, while the committed evidence
  cited the 900 s-lease recovery run (`48697902378`), which reported `planned=1 created=0 adopted=1`
  (the adoption of the issue created before the crash). The classifier now requires `created == 0`
  and a parseable `planned`/`adopted` summary, and prints those observed numbers in the
  justification and the row's `details`; no number is invented. A missing summary degrades the row
  to `NOT TESTED`. Tests cover the adoption case, a created=1 refusal and a missing summary.
- **A non-ok scan report now explains itself in one safe sentence.** `scan --json` with a BLOCKED
  stream carried the reasons only inside `upstreams[].streams[].blocked[]`, so the reusable
  workflow's quiet summary printed "the scan stopped without a message". Every non-ok scan report
  now has a top-level `message` naming the blocked stream names and machine reasons and pointing at
  `blocked[].next_action` (for example
  `the scan is BLOCKED: security (advisory-api-inaccessible); read blocked[].next_action`). The
  sentence deliberately contains no upstream id, repository, ref or `detail`, because the quiet
  summary is a public log even when an upstream is private; a policy-refused scan gets its own safe
  sentence. The rest of the report shape is unchanged, and the human output is unchanged.
- **A missing remote ledger is not an empty one when the token cannot read contents.** A `404` on
  the `upstream-state` document path used to be resolved by a repository read alone, so a visible
  repository whose contents the token could not read looked like "no ledger yet": a read-only
  projection reported zero tasks and a consumer saw an empty queue. The read-only path now proves
  the repository is empty (`size == 0`, no commits — no state ref can exist) or that the contents
  root of the default branch is readable; a `403`/`404` there is an authentication error (exit
  `5`) that names the missing `Contents: read` permission (GitHub answers `403` or `404` here
  depending on the token type, so both are treated as "cannot read"). The write path is unchanged
  and the extra read only happens while the ledger is absent.

### Changed
- **`scan_owner` and `execution_owner` are independent roles.** The scanner of the upstreams and
  the consumer of the task queue are configured separately, each `local`, `cloud` or `disabled`;
  every one of the nine combinations is a valid configuration, including **cloud scanner + local
  executor**. `config.py` no longer rejects a configuration where both owners are concrete.
  The scan policy gate is unchanged and still reads only `scan_owner`; the ledger's writer
  lock/lease and `executor_mode` are unchanged and remain the scanner/ledger fence, independent
  of the executor's claim leases.

  **Migration note:** a local consumer now needs `execution_owner = "local"`. The example local
  deployment used to be expressed as `scan_owner = "local"` with `execution_owner = "disabled"`;
  that configuration still loads, but `execution_owner = "disabled"` no longer authorizes
  claiming (it is a policy refusal, exit `7`), and `scan_owner` is never consulted for claiming.
  `execution_owner = "cloud"` keeps refusing a local claim. `state_mode` is not an authorization
  either: it only selects where the ledger lives, and both backends are verified by the consumer.
- **Version `1.0.0rc2`.** The internal candidate is bumped in the three places the version test
  pins (`pyproject.toml`, `upstream_sync.__version__`, `uv.lock`). The package classifier is
  intentionally unchanged, and nothing was tagged or published.
- **The operator documentation matches the acceptance.** The E2E entry point and runbook state the
  final phase order (public phases first, local topology and the manual private phase last), the
  expected counts per phase and the evidence legend; the upgrade notes cover remote export, the
  local `execution_owner` requirement, the first remote-ledger apply and the killed writer's 900 s
  lease; the workflow notes state the lease-race facts and the new `scan stopped:` message; the
  runbook records the observed crash-window, dead-lease and history-rewrite procedures; the
  consumer notes state the supported cloud-scanner + remote-state + local-executor topology and the
  single-Dispatcher scope; and the engineering rules record the acceptance discipline.

### Verified in this acceptance

- **The real acceptance ran against two dedicated public GitHub test repositories**, never a
  business repository: `Shawlaw/UpstreamSync-E2E-Upstream` (upstream test data) and
  `Shawlaw/UpstreamSync-E2E-Target` (target, issues and remote `upstream-state` ledger). The
  tooling `e2e/e2e.py collect` generated the evidence at `2026-12-11T06:04:12Z` from the session's
  own phase artefacts: it lists 49 Actions runs and 22 issues. The tool certified 14 `REAL` rows,
  3 `MOCK` rows and left exactly 3 `NOT TESTED` rows (`remote-ledger-ref`, `interrupt`,
  `interrupt-recovery`). The operator's hand evidence adds 23 `REAL (hand)` rows and the release
  review rows; the matrix has 47 counted rows (the earlier two-caller limitation is recorded as a
  note, superseded by T17). The full matrix, with the two `REAL` kinds kept apart, is
  [`docs/acceptance.md`](docs/acceptance.md).
- **What those rows cover:** the pinned Actions install and contract verification; real issue
  creation and remote-ledger writes; cross-runner persistence and duplicate suppression; the
  writer-lease race in both directions; the hand-observed crash window and 900 s-lease recovery;
  the `create-outcome-unknown` block and its audited resolution; history-rewrite detection, one
  `history-reset` task, the block and the restore; the outside/inside/closed/forged negative
  scenarios; the local topology and remote export; and the private-repository phase (read-only
  projections, private remote-ledger claims, private→public refusal, private security stream
  blocked with `advisory-api-inaccessible`, visibility restored).
- **What remains not verified:** a real token lacking `Contents: read` on a private state
  repository (`NOT TESTED`; the fail-closed `AuthError` is `MOCK` only), the tool-driven crash
  window and its recovery (`NOT TESTED`; the hand-driven hit is the real evidence), macOS, signed
  or attested artefacts, and the rate-limit/network fault rows (`MOCK`). The release checklist in
  [`docs/acceptance.md`](docs/acceptance.md) names the operator action for each.

### Known limitations

- **Not released.** No tag, no GitHub release, no PyPI package and no signed artefacts; the SBOM is
  a descriptive document, not an attestation. The final state is READY_FOR_RELEASE_REVIEW.
- **No real run with a token lacking `Contents: read` on a private state repository.** The
  fail-closed behaviour (`AuthError`, exit `5`) is covered by offline tests only.
- **The tool-driven interruption did not hit the crash window.** Two kills landed before the issue
  was created; `interrupt` and `interrupt-recovery` stay `NOT TESTED` for the tooling, while the
  hand-driven kill, the dead-lease refusal and the later recovery are `REAL (hand)`.
- **No CLI command to resolve a BLOCKED intent.** Resolution goes through the audited ledger API
  (`resolve_block`) as documented in the runbook; the reviewed operator-action workflow is
  `e2e/target/e2e-resolve-block.yml.tmpl`, and a CLI wrapper is future work.
- **The example consumer evaluates the issue state at export time.** An issue closed between
  `export` and the claim is still claimable from that stale pipe; the consumer re-verifies the
  ledger, the payload digest and the claim lease at claim time but makes no issue call.
- **A remote record's `evidence` is not digest-checked on read.** A hand-edited issue number can
  point at a closed non-envelope issue (export exits `0` with an `issue-closed` skip, quietly
  retiring the task), at an open non-envelope issue (exit `3`, contract) or at a missing number
  (exit `6`, state). It can only drop a task or fail the export; it can never make an unverified
  task be emitted. **Operator rule:** treat the `upstream-state` ref as trusted state (write
  access is the state token) and investigate any unexpected `issue-closed` skip.
- **An absent remote document exports as an empty success (exit `0`).** This is the documented
  "no state yet" case, not proof that the remote ledger records no tasks.
- **Maintainer-source tasks are not exported.** Their identity needs a trusted key this milestone
  does not have; they are reported as skipped instead of silently emitted.
- **The revision bracket caveat.** A task pins the commit range it observed; a later rewrite is
  detected as an anomaly and needs an explicit re-baseline, never a silent retroactive fix.
- **The consumer scope is one authoritative local Dispatcher with its shared claim store.** There
  is no cross-machine distributed lease; the store must move with the executor.
- **A target shared by two state modes keeps one `issue-without-record` finding.** The local
  topology's issue is unknown to the remote ledger; `reconcile` reports it and never repairs it.
- **macOS is untested.** CI covers Linux and Windows (Python 3.12/3.13); the release job runs on
  Ubuntu.
- **PyPI classifiers still say "Development Status :: 3 - Alpha".** This candidate changed only
  the version field; the classifier refresh belongs to the release decision.

## [1.0.0rc1] — not released

A release candidate for the first complete version: the frozen contract, a deterministic CLI,
durable progress state, contract-checked issue creation, a reusable GitHub workflow, a local
consumer surface, and the packaging/documentation needed to hand it to another repository.

### Added

- **Frozen public contract** (`contracts/issue-task/v1`): protocol, task/state/verdict JSON
  Schemas (draft 2020-12), positive and negative fixtures, a standalone verifier and a
  `SHA256SUMS` manifest that pins every file.
- **CLI** (`upstream-sync`): `contract verify|show`, `init`, `validate`, `scan --dry-run|--apply`,
  `status`, `export` and `reconcile`, with the exit-code taxonomy `0/2/3/4/5/6/7/8/130` and
  `--version`.
- **Contract compatibility check**: `upstream-sync contract verify --against DIR` proves that a
  consumer's vendored contract copy is byte-identical to the authoritative bundle (same file set,
  same hashes) and exits `3` naming each difference.
- **GitHub adapter** (`src/upstream_sync/github/`): fixed API host, pinned API version, complete
  pagination, bounded retries with `Retry-After`, rate-limit classification, privacy/visibility
  checks, and no execution of anything from the upstream repository.
- **History reasoning**: topological commit-range planning in fragments of at most 250 commits,
  first-baseline policy, and anomaly detection (`force-push`, `history-reset`, `tag-move`,
  `ref-deleted`, `ref-missing`, `unreachable`) that blocks instead of fast-forwarding unknown
  history.
- **Deterministic tasks**: contract-validated task payloads with a content-addressed `task_id`,
  release/security/history-reset point events, an unsigned issue envelope with a human summary,
  and strict JSONL export/parse.
- **Durable ledger**: SQLite (WAL, OS lock, forward migrations) and remote `upstream-state`
  document (CAS, deterministic JSON, public metadata only) backends; intents, cursors, disposition
  records, audited BLOCKED resolutions, single-writer leases and crash recovery.
- **Contract-checked issue creation**: explicit target, label derivation, marker search (closed
  issues included), read-back verification of the exact task id, and a `create-outcome-unknown`
  block instead of a blind resend.
- **`scan --apply` pipeline**: ordered `intent → create → verify → commit_cursor → record`, with a
  read-only dry run that performs the same reads and prints the same plan.
- **Local consumer surface**: read-only `status` (cursors, intents, records, blocks, revision),
  `export` (validated contract tasks as JSONL/JSON) and `reconcile` (drift findings with suggested
  actions, exit `6`, never repairs). A reference consumer, claim store and Windows
  Task Scheduler / cron runbook live in `examples/local-consumer/`.
- **Reusable workflow**: `.github/workflows/watch.yml` with pinned actions, least privilege,
  `tool_ref` input validation, a dry-run job and a separately permissioned apply job,
  concurrency groups, and documented fail-closed token rules; `.github/workflows/self-test.yml`
  and `examples/workflows/scheduler-caller.yml` are the manual and caller examples.
- **Release readiness**: `1.0.0rc1` metadata; `tools/release.py build|verify` builds the sdist and
  wheel from a clean committed tree with an explicit builder choice (`--builder auto|build|stdlib`,
  printed and recorded in `SBOM.json`; `python -m build` is preferred, and the deterministic stdlib
  fallback carries the full project metadata), writes a deterministic CycloneDX 1.5-style
  `SBOM.json` and `SHA256SUMS`, and proves the wheel installs with pip into a fresh venv (version,
  embedded contract, `--against`, every `--help`, SBOM file list, and the installer's byte-code
  evidence — a check that fails rather than compiling the tree itself); `tools/pins.py` emits and
  validates the consumer pin block, including an optional `workflow_verified_at` commit distinct
  from `tool_ref`; `examples/tools.lock.toml` is the template; `docs/PINS.md`, `docs/runbook.md`,
  `docs/upgrading.md`, `docs/error-handling.md`, `docs/design.md` and `docs/security.md` document
  pins, operation, migration, errors, design rules and the security model.
- **Public-document hygiene as a test**: `tests/test_public_docs.py` scans every tracked text file
  via `git ls-files` for internal material (including file names and UTF-16 content), rejects
  internal task ids and review labels in the public-facing set, forbids CJK text outside
  `PROTOCOL.md` section citations, and checks that every `.md` reference resolves to a tracked
  file; `tests/test_documented_commands.py` parses every documented CLI invocation offline.
- A `release` job in CI runs the build and the fresh-install proof on `ubuntu-latest`, locally the
  same commands are run on Windows.

### Fixed

- `contract verify` treats installer byte-code (`__pycache__/` directories and `*.pyc` files) as
  build output, not as contract files, so a `pip install`-ed wheel verifies cleanly (pip
  byte-compiles the embedded verifier; `uv` and editable installs do not).
- Public files no longer carry internal tracking references: the architecture ownership map is
  keyed by component (contract authority, CLI, adapter, history, task generation, ledger, issue
  writer, scan pipeline, workflow, local consumer, release readiness), and workflow/example
  comments no longer cite internal task ids. The public-docs test now scans `tests/` and the
  workflow files for hard markers and rejects internal task ids and review labels in the
  public-facing set (`README.md`, `CHANGELOG.md`, `AGENTS.md`, `docs/**`, `examples/**`,
  `.github/workflows/**`); source and test modules keep their historical task-label comments.

### Verified

- **The reusable workflow has been run on GitHub.** Four real runs of
  `.github/workflows/self-test.yml` → `watch.yml` with `examples/self-test.toml`: the first run at
  `e5a67bf166cba607f8eb280b684d4c5a7775bad6` (the #15 merge), the other three at
  `4644b22b72593d83d9fcad9f705a9d13bc038111`:
  [48320315175](https://github.com/Shawlaw/UpstreamSync/actions/runs/48320315175) dry run
  **failed** and exposed the pip byte-compilation defect fixed above;
  [48330813590](https://github.com/Shawlaw/UpstreamSync/actions/runs/48330813590) dry run
  **succeeded** (pinned install, `contract verify` passed on the installed wheel, scan exit `0`,
  `planned=0 created=0`); [48331156728](https://github.com/Shawlaw/UpstreamSync/actions/runs/48331156728)
  repeat dry run **succeeded** with identical results and wrote nothing;
  [48331166553](https://github.com/Shawlaw/UpstreamSync/actions/runs/48331166553) `apply` run
  **failed by design** (`scan exit code: 2`, "a cloud scanner needs shared remote state") before
  any read or write. A second dispatch queued behind a running one and both completed.
- The fresh-install proof (`tools/release.py verify`) installs the wheel with pip into a clean
  virtual environment and passes: byte-compilation evidence, `--version`, embedded-contract
  verification, `--against` and every `--help`.
- Explicitly **not** verified by those runs: no run created a real issue and no run wrote the
  remote `upstream-state` ledger; that still needs an isolated target repository, a
  `state_mode = "remote"` configuration and a `state_token` secret.

### Known limitations

- **Not released.** No tag, no GitHub release, no PyPI package and no signed artefacts; the SBOM is
  a descriptive document, not an attestation.
- **No run has created a real issue or written the remote ledger.** Issue creation, duplicate
  suppression across runs, the ledger CAS and the remote-state token boundary are exercised by
  in-memory fakes, failure injection, read-only dry runs and the four workflow runs above (dry
  runs plus a refused apply). A live issue-creating run requires an isolated target repository and
  the operator's authorization.
- **No CLI command to resolve a BLOCKED intent.** Resolution goes through the audited ledger API
  (`resolve_block`) as documented in the runbook; a CLI wrapper is future work.
- **Maintainer-source tasks are not exported.** Their identity needs a trusted key this milestone
  does not have; they are reported as skipped instead of silently emitted.
- **A remote export reads the target's issues.** With `state_mode = "remote"` the payload comes
  from the issued envelope, so `export` performs one fully paginated issue walk in addition to
  the `upstream-state` read; it still writes nothing.
- **macOS is untested.** CI covers Linux and Windows (Python 3.12/3.13); the release job runs on
  Ubuntu.
- **PyPI classifiers still say "Development Status :: 3 - Alpha".** This task changed only the
  version field in `pyproject.toml`; the classifier refresh belongs to the release itself.
- **The scanned-history proof is bounded.** A first baseline is an explicit decision; a repository
  with a long backlog needs `--baseline`/`--pin-head` choices that this release documents but does
  not automate.
- Windows consoles with legacy encodings are handled (UTF-8 reconfiguration) but not every
  third-party terminal was exercised.

[Unreleased]: https://github.com/Shawlaw/UpstreamSync/commits/main
[1.0.0rc2]: https://github.com/Shawlaw/UpstreamSync/commits/HEAD
[1.0.0rc1]: https://github.com/Shawlaw/UpstreamSync/commits/HEAD

# Changelog

All notable changes to UpstreamSync are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
intends to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**This project has not been released.** The latest version in the tree is `1.0.0rc1`, a release
candidate: there is no git tag, no GitHub release and no PyPI publication. Tagging and publishing
require the operator's explicit authorization.

## [Unreleased]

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
  `execution_owner = "cloud"` keeps refusing a local claim. The example consumer still requires
  `state_mode = "local"`, because it verifies payloads against the local ledger; a
  cloud-scanner deployment keeps its state remotely and the example consumer refuses that mode
  until a digest-verified export through the target's issues is implemented.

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
- **`export` needs a local ledger.** The remote document stores payload digests only, so a
  `state_mode = "remote"` export fails closed (`6`) rather than emitting unverifiable tasks.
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
[1.0.0rc1]: https://github.com/Shawlaw/UpstreamSync/commits/HEAD

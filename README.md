# UpstreamSync

Deterministic upstream monitoring for GitHub repositories.

UpstreamSync watches the upstream repositories you configure and turns newly observed **commits,
releases and security advisories** into **contract-checked issue tasks** that a human (or a local
executor you already trust) can pick up. It contains no model calls, no merge logic and no
long-running service: given the same inputs it produces the same machine-readable output.

```console
$ upstream-sync contract verify
contract OK  version=1.0.0  files=13
```

(`13` = the 12 hash-pinned contract files plus `SHA256SUMS` itself.)

## Status

**Version `1.0.0rc2` — an internal release candidate, not a release.** There is no git tag, no
GitHub release and no PyPI publication. The formal state is **READY_FOR_RELEASE_REVIEW**: the real
end-to-end acceptance is complete and its matrix is in [`docs/acceptance.md`](docs/acceptance.md),
but publication still requires the operator's explicit authorization and the independent review
gate listed there.

| Milestone | Scope | State in this tree |
|---|---|---|
| v0.1.0 | frozen public contract, CLI, `contract verify` | implemented, hash-pinned, covered by tests |
| v0.2.0 | reliable scanning (adapter, history, task generation, ledger, issue writer, `scan --apply`), local consumption (`status`/`export`/`reconcile`) | implemented, covered by tests with in-memory fakes and failure injection |
| v1.0.0 | reusable workflow, release readiness, and the real end-to-end acceptance on two dedicated test repositories | implemented; acceptance matrix and release checklist at [`docs/acceptance.md`](docs/acceptance.md) |

### What is verified, and what is not

Honesty matters more than a green badge here. Every acceptance row is classed `REAL` (tooling),
`REAL (hand)`, `MOCK`, `BLOCKED` or `NOT TESTED`; the two `REAL` kinds are never merged, and the
full matrix with run ids is in [`docs/acceptance.md`](docs/acceptance.md).

Verified by this tree:

* the full test suite (`python -m pytest -q`) — contract hashes/schemas/fixtures, the CLI and its
  exit codes, the GitHub adapter and pagination against an in-memory transport, history/anomaly
  reasoning, task identity, both ledger backends with fault injection, issue writing, the scan
  pipeline, the read-only consumer commands, the workflow files, the E2E tooling and the release
  tooling;
* `upstream-sync contract verify` on the bundled contract, and on a wheel installed with pip into a
  clean virtual environment (`python tools/release.py build`, `python tools/release.py verify`);
* **the real end-to-end acceptance**, executed through [`e2e/e2e.py`](e2e/e2e.py) against the two
  dedicated public test repositories `Shawlaw/UpstreamSync-E2E-Upstream` and
  `Shawlaw/UpstreamSync-E2E-Target` (never a business repository), plus the operator's hand checks
  against the same two repositories:
  * a real Actions dry run with the pinned install and `contract OK`, and a real apply that
    **created issues** and **wrote the remote `upstream-state` ledger** (two ledger commits,
    document schema 4, revision 2);
  * **cross-runner persistence and duplicate suppression**: a later apply on another runner read
    the baseline from the remote ledger and created nothing twice; repeated and incremental scans
    created exactly the new tasks;
  * **the ledger writer-lease race both ways** (harness wins: it created the task and the apply
    was refused with exit 6; apply wins: it created the task and the harness was refused) with no
    duplicate task id;
  * **the crash window** between issue creation and the disposition record, observed by hand
    (an intent in `creating`, no issue number, the cursor not advanced), the immediate refusal by
    the dead writer's 900 s lease, and the recovery after the lease (adopted the issue, advanced
    the cursor, exported every task);
  * the `create-outcome-unknown` block and its audited operator resolution, and the controlled
    **history-rewrite flow** (force-push anomaly, exactly one `upstream.history-reset` task,
    stream blocked with exit 6, restore and a clean dry run);
  * the **negative scenarios** (outside-envelope prose, inside-envelope edit, closed issue, forged
    exact copy) detected with their expected exit codes and restored afterwards;
  * the **local topology** (validate, dry run, apply, status, export, reconcile and the example
    consumer claim) and the **remote export** of recorded tasks through the issue envelopes;
  * the **private-repository phase**: read-only projections, consumer claims from the private
    remote ledger, the private→public policy refusal, and the private security stream blocked with
    `advisory-api-inaccessible`; both test repositories were restored to public afterwards.

**Not verified — do not assume it:**

* **No run used a token lacking `Contents: read` on a private state repository.** Only one
  dedicated PAT exists (Contents read/write on the test target); the fail-closed `AuthError`
  (exit `5`) is covered by offline tests with in-memory fakes (`MOCK`), not by a real token.
* **The tooling itself did not land the interruption in the crash window.** Two tool-driven kills
  landed before the issue was created on a slow API day, so the tool's `interrupt` and
  `interrupt-recovery` rows stay `NOT TESTED`; the hand-driven hit and recovery are the real
  evidence.
* **macOS is untested.** CI covers Linux and Windows; the release job runs on Ubuntu.
* **Release-candidate artefacts are not signed or attested.** The SBOM is descriptive, not an
  attestation, and wheel/sdist/SBOM bytes depend on the build backend that produced them
  ([`docs/PINS.md`](docs/PINS.md#builder-dependent-artefacts)).
* **The revision bracket caveat remains.** A task pins the commit range it observed; a later
  rewrite of that range is detected as an anomaly, not retroactively fixed
  ([`docs/design.md`](docs/design.md), [`docs/PINS.md`](docs/PINS.md)).
* **The consumer scope is one authoritative local Dispatcher with its shared claim store.** There
  is no cross-machine distributed lease; moving the claim store is an executor migration
  ([`docs/local-consumer.md`](docs/local-consumer.md)).
* **A target shared by two state modes keeps one documented `issue-without-record` finding.** The
  local topology's issue is unknown to the remote ledger; `reconcile` reports exactly that finding
  and never repairs it ([`docs/runbook.md`](docs/runbook.md)).
* **There is no CLI command to resolve a BLOCKED intent.** Resolution goes through the audited
  ledger API, as documented in [`docs/runbook.md`](docs/runbook.md); a CLI wrapper is future work.
* nothing has been published or tagged, and the earlier self-test workflow runs at `e5a67bf...`
  and `4644b22...` are historical evidence of the workflow, not a release.

## Why

Forks that track an upstream usually discover upstream changes late, by hand, and without a
durable record of what was already evaluated. UpstreamSync keeps that record:

* every upstream commit range, release or advisory becomes one identifiable task;
* the task identity is a pure hash of its content, so re-running a scan cannot create a duplicate
  issue;
* progress is stored in a ledger you control (SQLite locally, or a dedicated `upstream-state` ref),
  never in a database service or a running daemon;
* nothing is executed from the upstream repository — no clone hooks, no scripts, no workflows.

## Install

Python 3.12 or newer. `1.0.0rc2` is not on PyPI, so install from a pinned commit or a built wheel:

```console
$ git clone https://github.com/Shawlaw/UpstreamSync.git
$ git -C UpstreamSync checkout <full-commit-sha>
$ python -m pip install ./UpstreamSync
$ upstream-sync --version
upstream-sync 1.0.0rc2 (contract 1.0.0)
```

or from the wheel produced by the release tool:

```console
$ python tools/release.py build --out dist
$ python -m pip install dist/upstream_sync-1.0.0rc2-py3-none-any.whl
```

`pip` byte-compiles the installed package, including the contract verifier that ships inside it
(`upstream_sync/_contracts/.../__pycache__/*.pyc`). That is expected and harmless: installer
byte-code is not a contract file, and `contract verify` ignores it (see
[`docs/upgrading.md`](docs/upgrading.md#pip-byte-compilation-is-expected-and-harmless)).

For development:

```console
$ uv venv
$ uv pip install -e ".[dev]"
$ python -m pytest -q
```

## Five-minute tour

```console
# 1. Generate a commented configuration (never overwrites an existing file)
$ upstream-sync init --repo your-org/your-fork --path upstream-sync.toml

# 2. Edit the [[upstream]] entries (repository, ref, track, baseline), then validate strictly
$ upstream-sync validate --config upstream-sync.toml

# 3. Read-only plan: real API reads, an existing ledger opened read-only, nothing written
$ upstream-sync scan --config upstream-sync.toml --dry-run

# 4. Persist the first baseline and create issues for new events
$ upstream-sync scan --config upstream-sync.toml --apply

# 5. Inspect the durable state and hand tasks to the executor you already trust
$ upstream-sync status --config upstream-sync.toml --json
$ upstream-sync export --config upstream-sync.toml --format jsonl
```

`baseline = "explicit"` requires `--apply --baseline <id>=<sha>` for the first baseline;
`baseline = "head"` pins the observed head. A dry run performs the same read-only calls and prints
the same plan `--apply` would execute, so a policy refusal or a `BLOCKED` stream is visible before
anything is written. See [`docs/runbook.md`](docs/runbook.md) for the first-baseline procedure and
every blocked reason.

`status`, `export` and `reconcile` are read-only and never create a ledger, an issue or a lock:
`reconcile` compares the ledger with the target's issues and exits `6` on drift without repairing
it. `export` emits only recorded tasks whose consistency it can prove — from the local SQLite
payload, or, with `state_mode = "remote"`, from the target issue the trusted record points at,
after re-checking the body digest, payload digest, identity and ledger revision; a task that
cannot be proven prints no line and exits non-zero. The local consumer (including the
cloud-scanner + remote-state topology) and executor-migration guide is
[`docs/local-consumer.md`](docs/local-consumer.md).

## Exit codes

`0` ok · `2` usage/config · `3` contract violation · `4` network · `5` auth · `6` state conflict /
BLOCKED · `7` policy refusal · `8` internal error · `130` interrupted.

The code is the interface: cron jobs and GitHub Actions branch on it. The concrete conditions,
retry and `Retry-After` behaviour and every fail-closed rule are in
[`docs/error-handling.md`](docs/error-handling.md).

## The public contract

`contracts/issue-task/v1` is the authoritative, versioned definition of the task envelope shared
with downstream consumers. It is frozen and hash-pinned; changing a file requires a protocol
revision published as a new directory (`v2/`), reviewed by the contract owner. Consumers pin a
full commit SHA and their vendored copy can be proved byte-identical:

```console
$ upstream-sync contract verify --against path/to/vendored/contracts/issue-task/v1
```

| File | Purpose |
|---|---|
| `PROTOCOL.md` | normative protocol text (identity, state machine, claim rules) |
| `task.schema.json` | JSON Schema (draft 2020-12) for a task payload |
| `state.schema.json` | JSON Schema for an exchangeable state snapshot |
| `verdict.schema.json` | JSON Schema for a review verdict |
| `fixtures/` | positive and negative fixtures used by both the schemas and CI |
| `SHA256SUMS` | SHA-256 of every file above |
| `verify_contract.py` | standalone verifier (no project imports) |

`upstream-sync contract verify` re-implements that verification natively and CI runs both, so a
hand edit to any contract file fails the build. Pin the contract **tree SHA** and every file hash
as described in [`docs/PINS.md`](docs/PINS.md); never follow `main`.

## GitHub Actions

`.github/workflows/watch.yml` is a reusable workflow; callers pin it (and `tool_ref`) to the same
full commit SHA, grant the minimal permissions, and get the CLI's exit code as the job result. A
manual self-test workflow and a scheduler caller example are included. Read
[`docs/workflow.md`](docs/workflow.md) before enabling `mode: apply`: the dry-run/apply split, the
ledger-token boundary, concurrency groups and the 60-day schedule behaviour are all there.

## Security posture

* Upstream issue metadata, issue bodies, diffs and logs are untrusted **data**. They never select
  a target, grant a permission, name a secret or change a workflow.
* Repository and ref targets come only from the local configuration allowlist; the GitHub API host
  is fixed and off-host redirects are refused.
* No upstream code, workflow, hook or README command is ever executed.
* Tokens are read from the environment or the GitHub CLI token store and are never written to
  logs, command lines, URLs, remote state or fixtures.
* Private upstream content must never reach a public downstream issue, artefact, log entry or the
  public remote-state document; the tool refuses private→public and unverifiable-visibility
  targets before writing.
* The reusable workflow requests `contents: read` (plus `issues: write` only in the separate apply
  job) and pins every third-party action to a full commit SHA.
* Fail closed: an exception is never "no updates", an unverifiable state is never "safe", and an
  ambiguous issue write is reported BLOCKED instead of retried.

There is no model call and no agent loop in this tool. What the downstream executor does with a
task is outside its contract.

## Documentation

* [`docs/architecture.md`](docs/architecture.md) — module boundaries, read-only ledger mode and the
  ownership map.
* [`docs/design.md`](docs/design.md) — the public design rules: command surface, configuration,
  baseline/fragmentation, state and idempotency, the remote state ref, GitHub/Actions integration
  and scheduling.
* [`docs/security.md`](docs/security.md) — trust boundaries, allowlists, token handling,
  private→public rules, untrusted data and the fail-closed posture.
* [`docs/runbook.md`](docs/runbook.md) — first baseline, reading a scan report, every BLOCKED
  reason, reconcile findings, leases, ledger backup and scheduling.
* [`docs/upgrading.md`](docs/upgrading.md) — configuration/ledger schema versions, migrations, what
  is refused instead of migrated, moving `execution_owner`, pinning.
* [`docs/error-handling.md`](docs/error-handling.md) — exit-code taxonomy, retries and fail-closed
  rules.
* [`docs/workflow.md`](docs/workflow.md) — the reusable GitHub workflow, permissions and tokens.
* [`docs/local-consumer.md`](docs/local-consumer.md) and
  [`examples/local-consumer/README.md`](examples/local-consumer/README.md) — local consumer,
  claim store, Windows Task Scheduler / cron, executor migration.
* [`docs/PINS.md`](docs/PINS.md) — pin block format, `tools/pins.py`, SBOM and what the
  fresh-install proof does and does not prove.
* [`docs/e2e.md`](docs/e2e.md) and [`e2e/README.md`](e2e/README.md) — the real end-to-end
  acceptance on two dedicated GitHub test repositories: the guarded orchestrator
  (`e2e/e2e.py`), the exact phase order, the manual `STATE_TOKEN` secret step and the
  evidence classes.
* [`docs/acceptance.md`](docs/acceptance.md) — the final acceptance matrix (every row with its
  `REAL` / `REAL (hand)` / `MOCK` / `NOT TESTED` class) and the formal release checklist with the
  operator actions that are still open.
* [`CHANGELOG.md`](CHANGELOG.md) — what changed, and the known limitations.
* [`contracts/issue-task/v1/PROTOCOL.md`](contracts/issue-task/v1/PROTOCOL.md) — the frozen
  protocol.
* `examples/` — a complete configuration, the sandbox self-test configuration, a scheduler caller
  and the reference local consumer.

## Development

```console
$ uv venv
$ uv pip install -e ".[dev]"
$ python -m pytest -q
$ python -m ruff check src tests examples tools e2e
$ python -m ruff format --check src tests examples tools e2e
```

Release tooling (never publishes anything):

```console
$ python tools/release.py build --out dist     # refuses a dirty tree
$ python tools/release.py verify --dir dist    # fresh pip install + contract/help/SBOM checks
$ python tools/pins.py --repo-sha <full-commit-sha>
$ python tools/pins.py --check tools.lock.toml
```

## License

MIT — see [LICENSE](LICENSE).

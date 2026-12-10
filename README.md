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

**Version `1.0.0rc1` — a release candidate, not a release.** There is no git tag, no GitHub
release and no PyPI publication. Tagging and publishing require the operator's explicit
authorization, and the real pin numbers are filled into the release notes at that point (see
[`docs/PINS.md`](docs/PINS.md)).

| Milestone | Scope | State in this tree |
|---|---|---|
| v0.1.0 | frozen public contract, CLI, `contract verify` | implemented, hash-pinned, covered by tests |
| v0.2.0 | reliable scanning (adapter, history, task generation, ledger, issue writer, `scan --apply`), local consumption (`status`/`export`/`reconcile`) | implemented, covered by tests with in-memory fakes and failure injection |
| v1.0.0 | reusable workflow, release readiness (pins, SBOM, fresh-install proof) — this release candidate | implemented; four real GitHub Actions runs of the reusable workflow are recorded below, and the fresh-install proof runs |

### What is verified, and what is not

Honesty matters more than a green badge here.

Verified by this tree:

* the full test suite (`python -m pytest -q`) — contract hashes/schemas/fixtures, the CLI and its
  exit codes, the GitHub adapter and pagination against an in-memory transport, history/anomaly
  reasoning, task identity, both ledger backends with fault injection, issue writing, the scan
  pipeline, the read-only consumer commands, the workflow files (YAML, pinned actions, permissions)
  and the release tooling;
* `upstream-sync contract verify` on the bundled contract, and on a wheel installed with pip into a
  clean virtual environment (`python tools/release.py build`, `python tools/release.py verify`);
* **the reusable workflow, run on GitHub four times** with `examples/self-test.toml` (the first run
  at `e5a67bf166cba607f8eb280b684d4c5a7775bad6`, the other three at
  `4644b22b72593d83d9fcad9f705a9d13bc038111`):
  * [48320315175](https://github.com/Shawlaw/UpstreamSync/actions/runs/48320315175) — dry run
    **failed**, and found a real defect: pip byte-compiles the embedded contract, which made the
    installed `contract verify` reject an unexpected `.pyc` file. That defect was fixed in #16
    and is now covered by the fresh-install proof ([`docs/PINS.md`](docs/PINS.md));
  * [48330813590](https://github.com/Shawlaw/UpstreamSync/actions/runs/48330813590) — dry run
    **succeeded**: the tool was installed from the pinned SHA, `contract verify` passed on the
    installed wheel, and the scan exited `0` with `planned=0 created=0`;
  * [48331156728](https://github.com/Shawlaw/UpstreamSync/actions/runs/48331156728) — a repeat
    dry run **succeeded** with identical results and wrote nothing;
  * [48331166553](https://github.com/Shawlaw/UpstreamSync/actions/runs/48331166553) — an `apply`
    run **failed by design**: the CLI refused with `scan exit code: 2` ("a cloud scanner needs
    shared remote state") before any read or write;
  * a second dispatch queued behind a running one and both completed;
* read-only dry runs: the self-test configuration performs real, read-only GitHub API calls for a
  first baseline and writes nothing.

**Not verified — do not assume it:**

* **No run has created a real issue or written the remote ledger.** The four Actions runs above
  prove the workflow, the pinned install and the read-only path end to end, but issue creation,
  the remote `upstream-state` ledger CAS and duplicate suppression across real runs still need an
  isolated target repository, a `state_mode = "remote"` configuration and a dedicated
  `state_token` secret — plus the operator's explicit authorization.
* nothing has been published or tagged; the Actions runs above were executed at `e5a67bf...`
  (the first run) and `4644b22...` (the other three), not at the artefact commit, and they are
  not a release;
* macOS is untested (CI covers Linux and Windows);
* release-candidate artefacts are not signed or attested; the SBOM is descriptive, not an
  attestation, and wheel/sdist/SBOM bytes depend on the build backend that produced them
  ([`docs/PINS.md`](docs/PINS.md#builder-dependent-artefacts)).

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

Python 3.12 or newer. `1.0.0rc1` is not on PyPI, so install from a pinned commit or a built wheel:

```console
$ git clone https://github.com/Shawlaw/UpstreamSync.git
$ git -C UpstreamSync checkout <full-commit-sha>
$ python -m pip install ./UpstreamSync
$ upstream-sync --version
upstream-sync 1.0.0rc1 (contract 1.0.0)
```

or from the wheel produced by the release tool:

```console
$ python tools/release.py build --out dist
$ python -m pip install dist/upstream_sync-1.0.0rc1-py3-none-any.whl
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

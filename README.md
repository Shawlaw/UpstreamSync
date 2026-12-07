# UpstreamSync

Deterministic upstream monitoring for GitHub repositories.

UpstreamSync watches the upstream repositories you configure, and turns newly observed
commits, releases and security advisories into **contract checked issue tasks** that a human
(or a local agent you already trust) can pick up. It contains no model calls, no merge logic
and no long running service: given the same inputs it produces the same machine readable
output.

```console
$ upstream-sync contract verify
contract OK  version=1.0.0  files=13
```

(`13` = the 12 hash-pinned contract files plus `SHA256SUMS` itself.)

## Why

Forks that track an upstream usually discover upstream changes late, by hand, and without a
durable record of what was already evaluated. UpstreamSync keeps that record:

* every upstream commit range, release or advisory becomes one identifiable task;
* the task identity is a pure hash of its content, so re-running a scan cannot create a
  duplicate issue;
* progress is stored in a ledger you control (SQLite locally, or a dedicated `upstream-state`
  ref), never in a database service or a running daemon;
* nothing is executed from the upstream repository — no clone hooks, no scripts, no
  workflows.

## Status

| Milestone | Scope | State |
|---|---|---|
| v0.1.0 | frozen public contract, CLI skeleton, `contract verify` | implemented |
| v0.2.0 | reliable scanning, issue creation, local consumption | in progress |
| v1.0.0 | reusable workflow plus joint acceptance | planned |

Only the `contract` command group is usable today. The `init`, `validate`, `scan`, `status`,
`export` and `reconcile` groups are being implemented task by task; see
[`docs/architecture.md`](docs/architecture.md) for the module contract they must satisfy.

## The public contract

`contracts/issue-task/v1` is the authoritative, versioned definition of the task envelope
shared with downstream consumers:

| File | Purpose |
|---|---|
| `PROTOCOL.md` | normative protocol text (identity, state machine, claim rules) |
| `task.schema.json` | JSON Schema (draft 2020-12) for a task payload |
| `state.schema.json` | JSON Schema for an exchangeable state snapshot |
| `verdict.schema.json` | JSON Schema for a review verdict |
| `fixtures/` | positive and negative fixtures used by both the schemas and CI |
| `SHA256SUMS` | SHA-256 of every file above |
| `verify_contract.py` | standalone verifier (no project imports) |

`upstream-sync contract verify` re-implements that verification natively and CI runs both, so
a hand edit to any contract file fails the build. Consumers must pin a full commit SHA rather
than following `main`.

## Install

Python 3.12 or newer.

```console
$ python -m pip install .
$ upstream-sync --version
```

For development:

```console
$ uv venv
$ uv pip install -e ".[dev]"
$ python -m pytest -q
```

## Exit codes

`0` ok · `2` usage/config · `3` contract violation · `4` network · `5` auth · `6` state
conflict · `7` policy refusal · `8` internal error.

## Security posture

* Upstream issue metadata is untrusted data. Repository and ref targets come only from the
  local configuration allowlist, and the GitHub host is fixed.
* No upstream code, workflow, hook or README command is ever executed.
* Tokens are read from the environment or the GitHub CLI credential store; they are never
  written to logs, command lines or fixtures.
* Private upstream content must never reach a public downstream issue, artifact or log entry.

## License

MIT — see [LICENSE](LICENSE).

# Upgrading and state migration

Three separate things are versioned and upgraded independently. Keep them straight:

| Thing | Version today | Where it lives |
|---|---|---|
| Package (CLI) | `1.0.0rc2` | `pyproject.toml` / `upstream_sync.__version__` (a test asserts they agree) |
| Configuration schema | `1.0.0` | `schema_version` in your TOML configuration |
| Local ledger schema | `5` | `schema_migrations` table in `ledger.sqlite` |
| Remote ledger document | `4` | `schema_version` field of the `upstream-state` JSON document |
| Public contract | `1.0.0` | `contracts/issue-task/v1` (frozen, hash-pinned) |

The tool migrates **forward and only forward**. A store written by a newer build is refused, never
downgraded; a store written by an older build is upgraded in place by the new build. Take a backup
before any upgrade ([`runbook.md`](runbook.md#6-backing-up-and-restoring-the-local-ledger)).

## Upgrading to `1.0.0rc2` (internal candidate)

No ledger schema changed since `1.0.0rc1`, so opening an existing local or remote ledger is a
normal forward read; an old document is upgraded in memory and written back only on the first
mutation (see the schema sections below). What changed for an operator:

* **Remote export works.** `upstream-sync export` no longer requires `state_mode = "local"`: with
  remote state it recovers each recorded payload from the target issue the trusted record points
  at and re-proves the body digest, issue association, payload digest, identity and ledger
  revision. A read-only token is enough; the dedicated state write token is never used for an
  export. A payload that cannot be proven makes the whole command fail and print no task at all
  (exit `6` for a missing issue / moved ledger, `3` for an envelope/schema/identity/digest
  mismatch). See [`local-consumer.md`](local-consumer.md#export-from-state_mode-remote).
* **A local consumer needs `execution_owner = "local"`.** `scan_owner` and `execution_owner` are
  independent roles; `execution_owner = "disabled"` authorizes no claiming (exit `7`), and
  `scan_owner` is never consulted for claiming. The supported topology is cloud scanner + remote
  state + local executor; one authoritative local Dispatcher with its shared claim store is the
  scope of this candidate (no cross-machine distributed lease).
* **The first apply on a remote ledger pins the baseline and creates nothing.** That is by design:
  a first baseline is an explicit decision, so the first `--apply` records the baseline (two
  ledger commits for the commits and releases cursors) and the next scan creates tasks for new
  events only.
* **A killed writer holds its 900 s lease.** If a `scan --apply` dies after taking the ledger
  writer lease, an immediate recovery is refused with exit `6` until the lease expires; run the
  recovery after the lease window (the runbook records the observed procedure). Do not try to
  clear the lease by editing the ledger.
* **A non-ok scan report now carries a top-level `message`.** The reusable workflow's quiet summary
  prints that one sentence (stream names and machine reasons only, no upstream repository name);
  the full report with `blocked[].next_action` is in `--json` or `verbose: true`.

### The ledger state is machine-readable (`1.0.0`)

`status --json` and `export --json` now state whether a durable ledger exists, and the two
commands agree on the same fact:

* for a remote ledger whose `upstream-state` document does not exist, `status --json` reports
  `ledger.available: false` (it previously reported `true` with `revision: 0`) and
  `ledger.state: "not-initialised"`; `export --json` reports the matching
  `ledger_available: false` and `ledger_state: "not-initialised"`. An absent **local** file keeps
  its long-standing `available: false`;
* an existing document or file with no intents and no records is `empty` (cursors may exist),
  and `ready` is the only state that may be consumed as a complete projection;
* exit codes and streams are unchanged: a missing document still exits `0`, the JSONL stream is
  still empty (plus one stderr warning that it does **not** mean all tasks were processed), and a
  read failure is still exit `4`/`5`/`6` with the error envelope — a failure is never a state.

A consumer that treated `available: true` + `revision: 0` as "nothing to do" must branch on
`state`/`ledger_state` instead.


## Configuration schema (`1.0.0`, strict)

* `schema_version` must be exactly `"1.0.0"`. Any other value is a configuration error (`2`).
* **Unknown keys are rejected at every level**, including inside `[watch]` and `[[upstream]]`.
  A typo (`interval_hour`) fails loudly instead of silently using a default.
* Required keys, value domains and ref rules are documented in `docs/architecture.md` and the
  commented `examples/upstream-sync.toml`: `repository` (target, `Owner/Name`), `scan_owner` /
  `execution_owner` (each `local | cloud | disabled`, independent roles — every combination is
  valid), `priority` (`P0`–`P4`), `state_mode` (`local | remote`),
  `[watch].interval_hours` (`1`–`168`), and for each `[[upstream]]`: `id`, `repository`,
  `ref` (`default` or `refs/heads/*` or `refs/tags/*`), `track` (`commits`, `releases`,
  `security`), `baseline` (`explicit` or `head`).
* There is no migration from the pre-1.0 configuration format because the strict schema *is*
  the released format. If you are carrying an older draft, regenerate it and copy the values:

  ```console
  $ upstream-sync init --repo Owner/Target --path upstream-sync.toml
  $ upstream-sync validate --config upstream-sync.toml
  ```

  `init` refuses to overwrite an existing file; move the old one aside first.

## Local ledger schema (`SCHEMA_VERSION = 5`)

The SQLite store records the schema version it was written with. Opening an older store with this
build applies the missing migrations **inside one transaction** (`MIGRATIONS` in
`src/upstream_sync/ledger/local.py`); opening a newer store is refused with exit `6`.

| Version | What the migration added | Why |
|---|---|---|
| `1` | Base tables: `schema_migrations`, `store_meta`, cursors, intents, disposition records, writer leases | The durable progress state. |
| `2` | `writer_leases.session`; `intents.claimed_by`, `intents.reason_detail`; the `resolutions` audit table | Detect leases left behind by a dead session (reclaim them without waiting out the TTL); record who claimed the create step and a local-only BLOCKED detail; record explicit block resolutions. |
| `3` | `resolutions.restored_state` | Say which state (`created`/`creating`/`pending`) a resolution actually restored, so the audit is truthful. |
| `4` | `intents.observed_digest` | Store the digest of the content that raised a `content-changed` block, so an operator can acknowledge *what* changed. The recorded payload digest is never overwritten. |
| `5` | `intents.blocked_from_state`; `resolutions.payload_digest`, `resolutions.observed_digest` | Record which state a block came from (an `accept_content` resolution restores *that* state, never a fabricated `verified`), and keep both digests in the audit. |

Read-only commands (`status`, `export`, `reconcile`, `scan --dry-run`) open the store with
`read_only=True` and **refuse to run against a store that is not at the current schema version**:
a read-only open must not migrate. The error names the stored version and tells you to run an
`--apply` scan first. That is safe: an apply scan migrates the store in a transaction before it
writes anything.

### Upgrading a local ledger

1. Stop every writer (Task Scheduler, cron, manual scans). Verify with
   `upstream-sync status --config upstream-sync.toml` that no scan is running (`status` never
   blocks a writer, so this is a sanity check, not a lock).
2. Back up `ledger.sqlite` and its `-wal`/`-shm` sidecars.
3. Try the new build on a **copy** first, in a scratch directory:

   ```console
   $ upstream-sync status --config upstream-sync.toml --state backup/ledger-copy.sqlite --json     # 6: a read-only open never migrates
   $ upstream-sync scan --config upstream-sync.toml --state backup/ledger-copy.sqlite --dry-run     # 6: dry run also opens it read-only
   $ upstream-sync scan --config upstream-sync.toml --apply --state backup/ledger-copy.sqlite       # migrates the copy in one transaction
   $ upstream-sync reconcile --config upstream-sync.toml --state backup/ledger-copy.sqlite
   ```

   (`--dry-run` does not migrate; the `--apply` line is the one that upgrades a copied store.)
4. Only then upgrade the real ledger the same way (or just point the new build at it with
   `--state`), and re-run `status`/`reconcile`.
5. Keep the backup until the next successful scan and a clean `reconcile`.

Rollback is restore-the-backup plus the old tool version. Do not run an older build against an
upgraded store: it refuses a newer schema (`6`) by design, and if it did not, it could misread a
store it cannot understand.

## Remote ledger document (`DOCUMENT_SCHEMA_VERSION = "4"`)

The `state_mode = "remote"` ledger is one compact JSON document on the dedicated `upstream-state`
ref, updated only through CAS. Its shape is versioned separately from SQLite:

| Document version | Added |
|---|---|
| `1` | Base document: `revision`, `executor_mode`, `cursors`, `intents`, `records`, `leases` (payloads reduced to digests). |
| `2` | `intents.*.claimed_by` and the `resolutions` audit list. |
| `3` | `intents.*.observed_digest` (the acknowledged content of a `content-changed` block). |
| `4` | `intents.*.blocked_from_state` and the two digests in the audit entries. |

* Versions `1`–`4` are **read** by this build: an older document is upgraded **in memory** on
  read and written back as version `4` on the next mutation. The state ref therefore stays
  readable across an upgrade without a separate migration step.
* Unknown versions, unknown top-level fields, unknown entry fields and unsupported document
  sizes are refused (`StoreCorruptionError`, exit `6`) instead of guessed.
* Every stored cursor/intent/record digest is recomputed on read: a hand-edited document is
  refused. That explicitly includes the record's `evidence` map, which is re-derived with the
  same canonical digest function the writer used and compared with the stored
  `evidence_digest`; a mismatch names the task id (exit `6`). Documents written by this or an
  earlier build use the same function, so an upgrade does not invalidate them. A resolution that
  reports an old document as `"schema_version": "4"` but keeps the old shape fails the
  digest/field checks — do not hand-edit the state ref.
* An editor who changes the evidence **and** consistently recomputes every digest produces a
  different, internally consistent document that no read can distinguish from a legitimately
  written one. The state ref is trusted state: write access to it (the state token) is the
  integrity boundary. Intent `issue_number`/`issue_url` are bookkeeping and are not
  digest-signed; a remote `export` never follows them to locate the carrier, and the issue URL /
  body-digest checks refuse a wrong carrier.
* `executor_mode` (`local`/`cloud`) is enforced on every open: one state ref serves one ledger
  writer mode. It is the **scanner/ledger** fence (the stored writer kind), not the executor
  role; `execution_owner` and the consumer's claim leases are independent of it.

### Upgrading a remote ledger

Nothing special is required: run the new build with the same configuration and token. Read-only
commands upgrade in memory only; the first mutating scan writes the current version. Because the
state ref is a git branch, the version bump is a normal commit you can inspect and revert with
git, and the previous revision is recoverable from the ref's history.

## What is refused instead of migrated

Fail closed means some data is *not* upgraded automatically. These refusals are deliberate and
each has a sanctioned way forward:

| Refused | Why | Sanctioned way forward |
|---|---|---|
| A legacy `content-changed` block that did not record the state it came from (intent `blocked_from_state` is `NULL`) | The pre-migration builds allowed `content-changed` from `pending`/`creating`/`created`/`verified`, so the origin is not inferable. Restoring `verified` would fabricate a verified event with no issue in existence. | `resolve_block(..., accept_content=True)` is refused for these. Reconcile the task id against the issue tracker by hand (`reconcile` reports the evidence) and then either (a) rebuild the state explicitly from the issue, or (b) if this is a pre-release ledger you control, delete the ledger state and let the next scan re-plan the event from the (unchanged) cursor. Do not edit the database. |
| An intent state without its evidence (for example `verified` with no issue number, or a record without evidence) | A fabricated state would report an event as handled when no issue exists. | The store is reported corrupt (`6`). Restore the backup, or rebuild the ledger deliberately; the tool will not guess. |
| A file that is not an upstream-sync ledger, or a ledger whose `schema_migrations` table is missing/empty | The file is not trusted; reading it as a ledger would invent history. | Point `--state` at the right file, or let the first `--apply` create a new ledger. |
| A local store written by a **newer** build | The older build does not know the newer fields and could misread them. | Upgrade the tool (or restore a backup taken before the newer build ran). Never downgrade in place. |
| A read-only open of a store that needs migration | A read-only command must not write (and must not disturb a concurrent writer). | Run `scan --apply` once with the new build (it migrates in a transaction), then the read-only command works. |
| A remote document with an unknown version/fields or a failed digest (including a record whose `evidence` no longer matches its `evidence_digest`) | The document may be hand-edited or written by an incompatible build. | Inspect the state ref's git history; restore the previous revision of the document, or upgrade the tool. Do not hand-edit. |
| A configuration with unknown keys or an unsupported `schema_version` | A typo must not silently select a default. | Fix the key; `validate` names the key and the file. |

The public contract is the fourth kind of "not migrated": `contracts/issue-task/v1` is frozen and
hash-pinned. A change to a contract file requires a protocol revision published as a **new
directory** (`v2/`) with review by the contract owner — never an edit in place, and never a
consumer depending on `main`.

## Moving `execution_owner`

`PROTOCOL.md` requires one `execution_owner` per repository. `scan_owner` and `execution_owner`
are independent roles, so moving the executor does not change the scanning role. Moving it
(local → cloud, machine A → machine B, Dispatcher → new consumer) is an ordered, evidence-backed
operation and is documented in
[`examples/local-consumer/README.md`](../examples/local-consumer/README.md#5-executor-migration-single-execution_owner-per-repository)
and [`local-consumer.md`](local-consumer.md#claiming-leases-and-the-single-owner-rule). Short
form:

1. Change `execution_owner` in the configuration first, so exactly one executor owns the queue.
2. Stop the old executor and its scans (drain, do not kill mid-claim).
3. Move the claim store (and its lock/backup) with the executor, or release the old claims. A new
   claim store on a new machine knows nothing about old claims and can duplicate work.
4. Start the new executor and prove it **adopts** existing claims instead of duplicating them;
   that adoption is the test of a correct migration.
5. Keep the old ledger (and, for remote state, the state ref) — it is the dedup record, not the
   claim store.

### `execution_owner = "disabled"` no longer authorizes claiming

Configuration files stay valid: `scan_owner = "local"` with `execution_owner = "disabled"` (the
old local template) still loads, and it still means "nothing is authorized to execute". What
changed is the consumer. **Before this fix** the reference consumer was authorized by
`scan_owner = "local"` alone, so that configuration **claimed** the exported tasks (exit `0`, a
claim store and hand-off artefacts were created) even though `execution_owner` said `disabled`.
**Now** the same configuration is refused with exit `7` until `execution_owner = "local"` is set:
`disabled` is no longer read as a permission, and `scan_owner` is never consulted for claiming.
Nothing is lost — the queue and the ledger are untouched; it is simply not consumed until an
operator names a local executor. To keep a local consumer running, set
`execution_owner = "local"` in the configuration; to keep it stopped, leave it `disabled` (and
expect the consumer to refuse with exit `7`).

## Pinning as a consumer (upgrades of the dependency)

A consumer must bind the contract, the reusable workflow and the CLI to **one full commit SHA**.
Never use `main`, a tag or `latest`:

* `tool_ref` input of the reusable workflow: full 40-character lowercase SHA;
* `uses: Shawlaw/UpstreamSync/.github/workflows/watch.yml@<same full SHA>`;
* the contract bundle: the git tree SHA plus every file hash from `SHA256SUMS`;
* the machine-readable pin file: `examples/tools.lock.toml`, generated by
  `python tools/pins.py --repo-sha <sha>` and validated by `python tools/pins.py --check tools.lock.toml`;
* compatibility proof after an upgrade: `upstream-sync contract verify --against <your vendored
  copy>` — exit `0` means your copy is byte-identical to the authoritative bundle; exit `3` lists
  every difference.

[`PINS.md`](PINS.md) explains the block, the workflow pin and the release-notes checksum.

## pip byte-compilation is expected and harmless

`pip install` byte-compiles the modules it installs, including the contract files embedded in the
package (`upstream_sync/_contracts/issue-task/v1/verify_contract.py`). That creates an installer
artefact:

```
<site-packages>/upstream_sync/_contracts/issue-task/v1/__pycache__/verify_contract.cpython-3xx.pyc
```

This is **not** a contract file: it is generated by the installer, its bytes depend on the
Python version, and it is never hashed by `SHA256SUMS`. `1.0.0rc2` therefore treats installer
byte-code (`__pycache__/` directories and `*.pyc`/`*.pyo` files) as build output when it verifies
a contract directory, so a normal `pip install` leaves `upstream-sync contract verify` green.
`uv`/editable installs and unpacked git checkouts do not compile eagerly and simply do not have
the directory. The fresh-install proof in
[`PINS.md`](PINS.md#fresh-install-proof-what-it-proves-and-what-it-does-not) installs with pip and
asserts the byte-code exists, precisely so this difference cannot hide again.

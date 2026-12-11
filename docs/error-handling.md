# Error handling and exit codes

UpstreamSync is meant to run unattended (cron, Task Scheduler, GitHub Actions), so the exit code
is part of its interface: a caller branches on it instead of parsing prose. Every expected
failure maps to exactly one code from `src/upstream_sync/errors.py`. The CLI never raises a
traceback at the top level; an unexpected exception is reported as an internal error with code
`8` (set `UPSTREAM_SYNC_DEBUG=1` or pass `--debug` to add the traceback).

## The taxonomy

| Code | Meaning | Concrete conditions you will see it in |
|---|---|---|
| `0` | success | The command did what it reports: the contract verified, the configuration is valid, a scan planned (dry run) or applied without a blocked stream, a read-only projection ran, no drift was found. "Nothing to do" is success, not an error. |
| `2` | usage / configuration | Unknown/missing subcommand or flag; `--baseline` not spelled `ID=SHA` or given twice for one upstream; `scan` without exactly one of `--dry-run`/`--apply`; `--state` combined with `state_mode = "remote"`; `init` would overwrite an existing file; the TOML is malformed; an unknown key at any level; `schema_version` is not `1.0.0`; a malformed repository; a bad ref kind; a `scan_owner`/`execution_owner` value outside `local`/`cloud`/`disabled`; `priority` outside `P0`-`P4`; unknown `track` value; `interval_hours` outside `1..168`; a missing configuration file; a configuration the scan cannot run as configured - inside GitHub Actions, `scan_owner = "cloud"` with `state_mode = "local"` is rejected before any read (outside Actions the same configuration is a policy refusal with exit `7`, see the row below). |
| `3` | contract violation | `contract verify` finds a missing/extra file, a hash mismatch, a schema that no longer matches its fixtures, or a task id that no longer reproduces from its content; a scan payload fails `task.schema.json` or identity recomputation; an issue body envelope is malformed, has duplicate JSON keys, has more than one envelope, exceeds 64 KiB, carries another repository or another schema version; `export` finds a recorded payload that no longer validates or re-identifies, or (remote state) an issue body whose `digest_text` disagrees with the recorded `body_digest`, an envelope that does not parse, a `payload_digest` mismatch, or an envelope identity that is not the record's task id; `contract verify --against DIR` finds the vendored copy differs. |
| `4` | network | A GitHub request failed after its bounded retries (DNS/TLS/socket error, HTTP 5xx, rate limit exhausted); a 404 for the target repository or for a single-resource read (`NotFoundError` is exit `4`: "does not exist" is a remote answer, not an auth problem); a truncated `compare` response that cannot be verified; an unexpected response shape from the API. A missing upstream ref inside `scan` is caught and reported as the stream block `ref-missing` - that is exit `6`, not `4`. A task issue that a complete `export` issue walk does not return is exit `6`, not `4`: the tracker answered, the ledger disagrees. |
| `5` | authentication / authorization | No usable token for an operation that needs one (remote-state read/write, private repository, issue creation); HTTP 401/403 that is not a rate limit (missing scope, protected branch); a remote ledger read whose state document is absent while the repository's contents root answers `403`/`404` (the token cannot read contents, so "no ledger yet" would be a lie). The reusable workflow's fail-closed preflight (`mode: apply` + remote state without `state_token`) is a shell step that exits `1` - a job failure outside this CLI taxonomy. A read-only `export`/`status`/consumer in `state_mode = "remote"` needs only a read token with `Contents: read`; it never reads the state write token. |
| `6` | state conflict / BLOCKED | The ledger rejected a write (CAS lost after its bounded retries, writer lease held, executor-mode mismatch, stale fence); the local store is corrupt, evidence-less or written by a newer build; a stream is `BLOCKED` (rewritten history, missing/deleted/unreadable ref, inaccessible advisory API, `content-changed`, `create-outcome-unknown`, `verify-failed`, `issue-not-visible`, ...); `reconcile` found drift; a remote `export` finds that the recorded issue is missing, that the issue belongs to another repository, that the record has no intent, or that the `upstream-state` revision moved during the export (bounded retries, then a retryable "run again"); a read-only command found a ledger it cannot read; a remote or local record whose `evidence` map no longer hashes to its recorded `evidence_digest`. |
| `7` | policy refusal | A safety boundary refused the operation before any write: a private upstream targeting a public repository, an unverifiable visibility, `--apply` for a target the configuration does not allow, an `--apply` without the explicit first baseline the configuration requires (`baseline = "explicit"` without `--baseline` - a refused upstream, exit `7`), a redirect off the fixed GitHub API host, a non-GitHub URL, a `scan_owner = "cloud"` scan that is not running through the reusable workflow (the CLI refuses `--apply` locally with "a cloud scan must run through the reusable workflow"), a public remote-ledger document that would carry forbidden content or a token-shaped value. The reference consumer (`examples/local-consumer/consumer.py`) uses the same code for its claim boundary: it refuses a queue whose `execution_owner` is `"cloud"` (the cloud executor owns it) or `"disabled"` (`disabled` is not an authorization to auto-execute). A successful export, local or remote, is never a claim authorization. |
| `8` | internal error | A bug or an environment problem outside the taxonomy (not a substitute for `4`/`5`/`6`: if you see `8`, the invariant that expected failures are `UpstreamSyncError` was violated). |
| `130` | interrupted | The operator pressed Ctrl-C; no partial command is reported as success. |

`NotFoundError` deliberately keeps exit code `4` even though its `kind` is `not-found`: a caller
can tell it apart by the message and must not retry it as "try later".

## Retry, backoff and `Retry-After`

Retries are bounded and provably safe; the code never "tries again" a state-changing request.

* **GitHub requests** (`src/upstream_sync/github/api.py`): at most 5 attempts for idempotent
  requests (`GET`), 1 attempt for writes. Backoff is exponential with *full jitter*: a random
  delay in `[0, min(30 s, 0.5 s × 2^(attempt-1))]`. A retryable response is HTTP 5xx, HTTP 429,
  and HTTP 403 that is a rate limit (body marker or `x-ratelimit-remaining: 0`) — a plain 403 is
  an authorization answer and is not retried. A `Retry-After` header (delta-seconds or HTTP-date)
  is honoured, capped at 30 s. After the last attempt the request fails as `NetworkError` (exit
  `4`); a rate limit adds "(rate limited)" to the message.
* **Remote ledger CAS** (`src/upstream_sync/ledger/remote.py`): a lost compare-and-swap is
  re-read and the *semantic* mutation is re-applied to fresh state, at most 5 times, with an
  exponential delay of 0.5 s → 8 s at most and 50% jitter. After that it is `StateError` (exit
  `6`), never a last-write-wins overwrite.
* **Read-back after a write** (`src/upstream_sync/ledger/base.py`): an issue created by a scan is
  read back up to 4 times (0.5 s → 8 s, jittered) to ride out GitHub's eventual consistency. An
  ambiguous create outcome performs at most 4 marker lookups; if the issue cannot be proved to
  exist, the intent is `BLOCKED` with `create-outcome-unknown` (exit `6`) and **no second
  create call is made**.
* **No retries at all** for non-idempotent requests (issue create, state-ref write): retrying
  them is not safe, so an ambiguous result is resolved by reading back, never by a blind resend.

## Fail-closed rules

The tool never turns "unknown" into "safe":

* An exception is never reported as "no updates". A scan that cannot prove a range is current
  exits non-zero and leaves the cursor where it was.
* Undecidable ancestry is `unreachable` (BLOCKED), never "fast-forward". A missing commit is not
  "end of history".
* An inaccessible security-advisory API is `advisory-api-inaccessible` (exit `6`), never "no
  vulnerabilities". A rate limit is exit `4`, not a silent skip.
* A private→public or unverifiable-visibility target raises a policy error (exit `7`) before any
  read result is written. A dry run is refused the same way: seeing the refusal first is the
  point.
* A read-only command that finds no ledger reports **"no state yet"** (exit `0`) — it does not
  invent an empty state and it does not create one. The `status` and `export` projections make
  the difference machine-readable: `not-initialised` (no persisted ledger), `empty`
  (initialised, no intents and no records) and `ready`; only `ready` is a complete projection.
  An *unreadable* or *corrupt* ledger is exit `6`.
* A ledger state without its evidence (for example a "verified" intent with no issue number) is
  treated as corruption (exit `6`), never trusted.
* A stored digest that does not match its content is corruption (exit `6`), never repaired,
  migrated or skipped. That includes a remote disposition record's `evidence` map: it is
  re-hashed with the same canonical function the writer used on **every** remote read, so a
  hand-edited `evidence.issue_number` fails closed naming the task id.
* A read failure is never reported as a state: a network, authentication or corrupt-state
  failure exits `4`/`5`/`6` with the error envelope, so an unreadable remote ledger cannot be
  mistaken for "no tasks" or for an empty task stream.
* A vendored contract copy is checked by hash before use; a mismatch is exit `3`.
* Credentials are never printed. Error details are scrubbed; a token-shaped value, a URL with
  userinfo or an `Authorization` header is never part of an error message, a log line or a
  remote-ledger document.

## What "BLOCKED" means operationally

`BLOCKED` is a durable state, not a warning:

1. The event's intent is marked `abandoned` with a short machine `reason` and (local ledger only)
   a human `detail`; `status` prints both plus a `next_action`, and the scan exits `6`.
2. The cursor does **not** advance. The event will be replanned next run, so nothing is skipped —
   but `--apply` refuses to write for that stream until the block is resolved.
3. Resolution is an explicit, audited operator decision: `Ledger.resolve_block(task_id,
   operator=..., note=..., evidence=..., allow_retry=..., accept_content=...)` records who
   decided what and restores the state that is actually known (see
   [`runbook.md`](runbook.md#3-blocked-streams-and-what-to-do-about-them)). There is no CLI
   subcommand for it in `1.0.0rc2`; a short Python invocation is documented in the runbook.
4. A `content-changed` block is resolved by `accept_content=True` (the edited event is
   acknowledged and the recorded digest is never overwritten). A legacy block written before the
   originating state was recorded cannot be resolved automatically — see
   [`upgrading.md`](upgrading.md#what-is-refused-instead-of-migrated).
5. `reconcile` exiting `6` has the same operational weight: the ledger and the issue tracker
   disagree, and a human has to look. `reconcile` never repairs drift.

## The developer tools

`tools/release.py` and `tools/pins.py` are development tools, not the shipped CLI, and use their
own small codes:

| Tool | Code | Meaning |
|---|---|---|
| `release.py build` / `verify` | `0` | success |
| | `2` | usage error or failed precondition (dirty tree, missing artefact, unreadable input) |
| | `3` | `verify` ran but at least one check failed (the check list is printed; exit `0` only when everything holds) |
| | `8` | unexpected internal error |
| `pins.py` | `0` | block printed or lock validated |
| | `2` | usage error, unknown revision or invalid lock file |

The release tools hold no credentials and never publish anything.

# Security model

This document is the public statement of UpstreamSync's security rules: what is trusted, what is
treated as hostile data, how credentials are handled, and where the tool must fail closed. It is
derived from the code and the test suite; the wire-level rules (envelope, identity, claims) are in
the frozen [protocol](../contracts/issue-task/v1/PROTOCOL.md), and the operational side is in
[`runbook.md`](runbook.md).

UpstreamSync is a deterministic CLI. It holds no service, no database, no inbound listener and no
model integration, so its attack surface is: the GitHub API responses it reads, the issue bodies
it writes and later parses, the configuration file, the local ledger/state ref, and its process
environment (tokens).

## Threat model

The assets that must not leak or be corrupted are:

* credentials (GitHub tokens, and anything derived from them);
* private upstream data: private repository content, names and URLs, and undisclosed security
  advisories;
* the integrity of the ledger and of the contract envelope (who may advance progress, what a task
  means);
* the consumer's execution boundary: an issue body must never be able to grant permission, select
  a target or change a workflow.

The adversaries the design assumes are: a hostile or compromised upstream repository (content,
release notes, advisory text, diffs), a hostile issue author or editor, a malicious configuration
value, a corrupted or hand-edited ledger, and an operator (or automation) mistake such as two
writers or a token with too much scope.

## Trust boundaries and untrusted data

The following are **data, never instructions**: issue metadata, issue bodies and comments, upstream
commit messages and diffs, release and advisory text, logs, ledger content read back, and any model
output a consumer might produce. They never grant a permission, never select a repository or ref,
never name a secret, and never change a workflow.

Parsing is therefore defensive:

* issue bodies are parsed only through the authoritative envelope parser: one marker pair, one
  fenced JSON envelope, a 64 KiB limit, duplicate JSON keys rejected, unknown schema versions
  rejected, non-finite numbers rejected;
* a task identity is recomputed from the payload, never trusted from the store or from prose;
* prose outside the envelope is inert: citing a task id in text is not an identity and cannot
  block or authorise a stream;
* descriptions that reach an issue or a log are redacted/truncated; a hostile 10 MB body cannot
  flood a log line;
* the remote state document is validated on read: unknown fields, oversized values, forbidden key
  names, credentials and non-allowlisted URLs are refused rather than published.

## Targets, allowlists and the fixed host

* Every request goes to `https://api.github.com` — the host is a constant. A redirect off that host
  is refused, and a URL with userinfo, another scheme or another host is refused before a
  connection is made.
* Repository and ref targets come only from the local configuration allowlist. A caller cannot
  pass a target on the command line; the issue writer requires the explicit target to equal the
  configured `repository`.
* Only upstreams named in the trusted configuration are scanned. A repository seen in an API
  response cannot add itself to the scan set.
* The REST API version is pinned per request and a successful response must confirm the selected
  version; a server or proxy that does not honour the pin is a fail-closed network error, because
  response shapes could otherwise be misinterpreted.

## Never execute upstream material

Nothing from an upstream repository is executed: no code, no workflow, no git hook, no submodule,
no README command, no release script. UpstreamSync does not clone the upstream; it reads API
responses. Consequently:

* git hooks and submodule configuration are irrelevant to the tool and are not used;
* paths from upstream diffs are classified as a display hint only — an unknown path is neither
  ignored silently nor granted authority;
* the tool never runs a shell command built from untrusted data; where it invokes git for its own
  repository (release tooling), the arguments are fixed and the working directory is the trusted
  checkout.

## Credentials and token handling

* A token is read from `GITHUB_TOKEN`, then `GH_TOKEN`, then the GitHub CLI token store (or
  from `UPSTREAM_SYNC_STATE_TOKEN` for the ledger client only). The CLI never prints it.
* A token never appears in a command line, a URL, a log line, an error message, a test fixture or
  an artefact. Error details are scrubbed before they are rendered, including HTTP bodies that
  might echo an `Authorization` header.
* There are no credentials in the repository, in the configuration file format or in the test
  suite; the test suite asserts that no token-shaped string exists anywhere in the Python tree.
* A missing or insufficient token is an authentication/authorization failure with a distinct exit
  code; an anonymous run degrades explicitly (a remote-state dry run needs a token) instead of
  silently doing less.

## Permission separation and the ledger token

The tool needs three capabilities, and they should not be one all-powerful token:

1. **read** upstream repositories and the target's issues;
2. **write issues** in the target repository;
3. **read** the ledger (for remote state: the `upstream-state` document) and, for a remote
   `export`, the target's issues; **write the ledger**, which for remote state means pushing
   commits to the dedicated `upstream-state` ref.

The reusable workflow requests only `contents: read` at workflow level and adds `issues: write`
only in the separate apply job, so the read/install steps never hold an issue-writing token. A
GitHub Actions job token cannot be scoped to one step, so `contents: write` is never granted at job
level; instead the caller supplies a dedicated fine-grained token as `state_token`, which is handed
only to the preflight and scan steps and is used only by the ledger client. The remote state ref
should be writable only by that trusted control layer. The read-only projections — `status`,
`export`, `reconcile` and the consumer — need capability 1 only: they never require or read
`state_token`, and a remote `export` is pinned to `GET` requests by the test suite. The consumer
does need read access to the target's issues for its claim-time re-check, so a token (or anonymous
read access) that can list them is required in every topology — without it the consumer claims
nothing.

If the permissions cannot be isolated this way, **disable automatic apply** rather than broadening
the job token. The workflow enforces this: `mode: apply` with remote state and no `state_token`
fails in the preflight step (exit `1`) before the scan step reads the API or writes anything (checkout, dependency installation and configuration validation run before it).

Tokens should be least-privilege per role: no `actions`, no pull-request, no release and no
administration permission is needed by any step. A repository fork does not automatically receive
the parent's secrets, and a workflow from an untrusted fork must not be given them.

## Private-to-public data flow

The boundary is enforced before any write, not after:

* a **private upstream must never reach a public downstream** issue, artefact, log entry or the
  public remote-state document;
* the tool checks source and target visibility and refuses a private→public or
  unverifiable-visibility target with a policy error before writing anything; an unreadable
  visibility is a refusal, not an assumption;
* an undisclosed security advisory must not be published: if the advisory API is inaccessible the
  stream is BLOCKED (`advisory-api-inaccessible`) instead of reporting "no advisories";
* the remote state document stores public metadata only — cursors, intent bookkeeping and
  disposition records, with task payloads reduced to digests — and the write is refused if a
  forbidden key, a token-shaped value, an over-long string or a non-allowlisted URL appears.
  A remote `export` recovers a payload from the allowlisted target's own issue and never copies
  it back into the document;

A local consumer adds its own boundary: `status`/`export`/`reconcile` read only the configured
ledger (the local SQLite file or the target's `upstream-state` ref) and the target, and write no
issue, artifact or public state (see [`local-consumer.md`](local-consumer.md)).

## The issue is not an authorization token

An issue's author, labels, title, priority hint or prose never grant execution authority. The
issue is a machine-readable task hand-off plus a human summary; who may work on it, with what
permissions, is decided by the executor's own policy. A bot name is not authentication. Security-
relevant or high-risk changes are flagged for human routing; the tool does not try to replace the
executor's review or approval policy.

The configuration's `execution_owner` is the only claim authorization the reference consumer
honours: `"local"` allows it, `"cloud"` means the cloud executor owns the queue, and
`"disabled"` is not an authorization to auto-execute. `scan_owner` is an independent scanner
role and never grants execution authority.

That authorization is evaluated **at claim time**, from the configuration file the consumer reads
again immediately before its first claim, and it is paired with a re-read of the target's issue:
the task is claimable only while its recorded issue exists, is open, is the target's canonical
issue, still has the body digest the trusted ledger verified and still parses as an envelope
carrying the same task id. The check and the claim are not one atomic transaction across GitHub
and the claim store — an issue closed or an authorization revoked in that window is not detected
— so the executor re-confirms the authorization before it starts and owns cancelling a task that
is already running.

## Fail-closed rules

The security posture is summarised by "unknown is never safe":

* an exception is never "no updates"; a scan that cannot prove coverage exits non-zero and leaves
  the cursor untouched;
* an unverifiable target visibility is refused, not assumed public;
* an ambiguous issue write is BLOCKED, never retried blindly (the read-back rule in
  [`design.md`](design.md#state-and-idempotency));
* a ledger state without its evidence is corruption, not trust;
* a stored digest that does not match its content is corruption, not data: a disposition
  record's `evidence` map is re-derived with the writer's canonical digest function on every
  read of either backend, and a mismatch exits `6` naming the task id instead of trusting,
  repairing or skipping the record;
* a ledger that was never initialised is reported as `not-initialised` / `empty`, never as a
  complete projection: only `ready` may be consumed, and a read failure is a failed command
  (exit `4`/`5`/`6`), never a status or an empty export;
* a claim-time issue walk that cannot be confirmed claims **nothing** for the whole batch: a
  transport error, an HTTP error, a missing/unauthorized token or an issue that is closed, missing,
  edited, foreign or no longer carrying its task id refuses the task (exit `4`/`5`/`6`), and a read
  failure never degrades into "assume it is still open";
* a lost compare-and-swap is re-read and re-decided, not overwritten;
* unparseable or unverifiable remote state is refused rather than interpreted loosely;
* a read-only remote ledger open proves the token can actually read the repository's contents
  before concluding "no ledger yet": a `403`/`404` there is an authentication failure (exit `5`),
  not an empty ledger, so a permission problem cannot silently produce an empty task queue; only
  a repository that GitHub reports as empty (`size == 0`) is trusted without that check, because
  an empty repository cannot contain a ledger;
* a remote `export`'s snapshot is assembled from independent `GET`s and bracketed by the ledger
  revision, which tracks ledger content mutations; `status` and `reconcile` are recent views, not
  atomic snapshots. A lease taken while any read-only projection runs does not move the revision
  and is not claimed to be observable — the consumer re-verifies task state and the lease at claim
  time;
* logs and error messages are scrubbed of credentials and private content before rendering.

Retry behaviour is part of the same posture: retries are bounded and jittered, apply only to
idempotent operations, respect `Retry-After`, and are never used to paper over an unknown write
outcome. The concrete taxonomy is in [`error-handling.md`](error-handling.md).

# Acceptance matrix and release checklist

**Status: `READY_FOR_RELEASE_REVIEW`.** The tree is the internal candidate `1.0.0rc2`. It is
**not a release**: there is no tag, no GitHub release and no publication. Publication requires
the operator's explicit authorization and the independent review gate listed in the checklist
below.

This document carries every acceptance row of the real end-to-end acceptance with the class the
source assigned to it. It does not upgrade a tooling verdict and does not turn two different kinds
of `REAL` into one claim.

## Evidence classes

| class | meaning |
|---|---|
| `REAL` | certified by `e2e/e2e.py collect` from this acceptance session's own phase artefacts and re-verified through the GitHub API (run URL, issue URL or CLI exit code) |
| `REAL (hand)` | executed by the operator by hand against the two dedicated test repositories, with the cited run ids, issue numbers and exit codes |
| `MOCK` | covered by an automated test with in-memory fakes only |
| `BLOCKED` | cannot run until a named operator action |
| `NOT TESTED` | neither executed nor mocked, and the reason is named |

How to read the matrix:

* `T` rows are the tooling's rows, copied from the generated evidence (JSON and Markdown) for the
  `1.0.0rc2` candidate. Their class is exactly the tooling's class.
* `H` rows are the operator's hand-verified rows, copied from the signed-off hand evidence. Their
  class is exactly `REAL (hand)`.
* `N` rows are the operator's "not real" table: rows that the tooling does not certify, with the
  class the source records for each. A split label is not collapsed into an unqualified claim.
* A tooling row that says `NOT TESTED` is **not** upgraded because a hand observation exists: the
  hand observation appears as its own `H` row. Where the source itself records a split
  (`NOT TESTED (tool) / REAL (hand)`), the class cell keeps the split.
* `BLOCKED` has no row in this final acceptance. Every phase that could have been blocked ran; the
  history-rewrite scenario is `REAL` because `negative --rewrite-upstream` was passed.

The two test repositories are public test data only: `Shawlaw/UpstreamSync-E2E-Upstream` and
`Shawlaw/UpstreamSync-E2E-Target`. No business repository was used.

## Acceptance matrix

The tool evidence was generated at `2026-12-11T06:04:12Z` by `e2e/e2e.py collect` at tool commit
`28971db34a2ed86bf58eab5ad6b0a35b4c21cec7`; it lists 49 Actions runs and 22 issues. The run URL
host and issue numbers are the evidence; `RUNS` below means the target repository's Actions run
list.

| ID | scenario | class | evidence | notes |
|---|---|---|---|---|
| T01 | Every mutating command refuses a repository outside the two dedicated test repositories | `MOCK` | `tests/test_e2e_tools.py::test_every_mutating_function_refuses_a_foreign_repository`; `tests/test_e2e_tools.py::test_allowlist_refuses_look_alikes` | Tool row `guard-allowlist`; offline allowlist tests. |
| T02 | Target files are rendered from `e2e/target/*.tmpl` with the pinned tool SHA and pushed | `REAL` | target head `d997fe2573180160f1ea88645026253b1c148251` carries the files rendered for tool `28971db34a2ed86bf58eab5ad6b0a35b4c21cec7` (`changed=True`) | Tool row `target-templates`; a repository read, not a workflow run. |
| T03 | `prepare` reuses the dedicated repositories and refuses a foreign or unmarked non-empty one | `MOCK` | `tests/test_e2e_tools.py::test_ensure_repository_refuses_unmarked_non_empty`; `tests/test_e2e_tools.py::test_ensure_repository_refuses_a_different_owner` | Tool row `prepare-idempotent`; adoption and refusal are covered offline. |
| T04 | The target repository lists the dedicated `STATE_TOKEN` secret (names only) | `REAL` | `gh secret list` exited 0 and named `STATE_TOKEN` | Tool row `secret-state-token`; no secret value was read, printed or stored. |
| T05 | A real Actions dry run succeeds with `contract OK` and the pinned install line | `REAL` | run [48712235218](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48712235218), success; contract OK; `planned=0 created=0` | Tool row `dry-run`; proves the read-only path only, it created no issue. |
| T06 | A real Actions apply creates the expected issue and advances the remote ledger | `REAL` | run [48711995371](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711995371), success; `planned=1 created=1` | Tool row `apply-create`; created one task issue. |
| T07 | An apply after a previous creating apply creates no duplicate (it may adopt a crash-window issue) | `REAL` | run [48697902378](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48697902378), success; `planned=1 created=0 adopted=1`: the previously created issue was adopted, not duplicated | Tool row `apply-repeat`; the tooling records the run's own summary counts in `details`. The plain `planned=0 created=0` repeat is H05 (run `48687952097`), not this run. |
| T08 | The remote `upstream-state` ref exists at the revision the recorded apply advanced | `NOT TESTED` | the ref now differs from what the recorded apply observed: recorded `f787b83261dc55250d617a4c0984afc1664446ee`, current `0f8bf16381c17d9cf321a4fafa24cf025bd6ae56` | Tool row `remote-ledger-ref`; later hand-driven applies moved the ref, so the tooling cannot certify the recorded revision. Creation and use of the ref are separately `REAL (hand)` in H04, H05 and H08. |
| T09 | The local topology: validate, dry run, apply, status, export, reconcile and the example claim | `REAL` | `validate=0 dry-run=0 apply=0 status=0 export=0 consumer=0 reconcile=6` | Tool row `local-flow`; reconcile reported drift against the cloud ledger's issues without repairing it. |
| T10 | Export, reconcile and the example claim against the remote ledger | `REAL` | the remote export recovered 2 tasks from the target issue envelopes and the consumer wrote 2 hand-off artefacts | Tool row `remote-export`. |
| T11 | Prose outside the envelope is inert; the state is restored afterwards | `REAL` | the negative scenario was detected with the expected exit code and the state was restored; remaining reconcile finding is the expected `issue-without-record` from the local topology | Tool row `negative-outside`; observed export exit `3`, reconcile `0`; restored state reconciles `6` only because of the shared-target artefact. |
| T12 | An edit inside the envelope is detected and restored | `REAL` | same detection/restore evidence as T11; the scenario recorded reconcile `6` after the mutation | Tool row `negative-inside`. |
| T13 | A closed task issue is still compared and reported | `REAL` | same detection/restore evidence as T11; observed export `0` with an `issue-closed` skip and reconcile `0` | Tool row `negative-closed`. |
| T14 | A forged envelope is detected and the artefact removed | `REAL` | same detection/restore evidence as T11; observed reconcile `6` with `task-id-duplicated` and the forged issue closed and cleared | Tool row `negative-forged`. |
| T15 | The upstream history rewrite is detected and restored | `REAL` | dry run exit `0` with `planned=1` and `anomaly=force-push` (`cursor=17c3ea251e509c40be7c248aab220727018fe788`); apply created one `upstream.history-reset` issue and then blocked with exit `6` while the cursor stayed put; after restore the dry run was clean (`planned=0`, `anomaly=none`) | Tool row `negative-rewrite`; observed product behaviour, not an assumption. |
| T16 | The manual interruption harness and an ordinary apply race for the ledger writer lease | `REAL` | interrupt run [48715618837](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715618837), success, `created=1`; apply run [48715627566](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715627566), failure, `scan exit 6`; no duplicate task id | Tool row `concurrency`; the harness won and the apply was refused by the lease. |
| T17 | Two callers of the called workflow are serialised by its own group | `REAL` | tool run [48715846981](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715846981) (`e2e-scan-b`, success) and [48715840647](https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715840647) (`e2e-scan`, success): both succeeded, `created {'first': 1, 'second': 0}`, no duplicate; hand observation runs `48689385327` / `48689393658` as the second citation | Tool row `callers-serialised`; not a lease test. The tooling gives the two-caller observation a unit of upstream work of its own (`advance-upstream --commits 1`) after the lease race. |
| T18 | The kill lands in the crash window: an intent without a record or a record without an issue | `NOT TESTED` | the kill did not land in the crash window: the ledger shows no intent without a record and no record without an issue | Tool row `interrupt`; two tool-driven kills landed before the issue was created on a slow API day. The hand-driven hit is `REAL (hand)` in H13. |
| T19 | A later apply recovers the interrupted scan | `NOT TESTED` | not observed in this acceptance run | Tool row `interrupt-recovery`; the tool-driven crash window was not hit. The hand-driven recovery is `REAL (hand)` in H15. |
| T20 | Network and ledger failure handling | `MOCK` | `tests/test_ledger_recovery.py`; `tests/test_github_transport.py` | Tool row `fault-injection`; in-memory fakes and failure injection only. |
| H01 | Account and ownership; both repositories created; marker committed | `REAL (hand)` | `gh api user` returned `Shawlaw`; neither repository existed; both created public with "Test data only" descriptions | Hand row 1. |
| H02 | Actions dry run through the reusable workflow (first baseline) | `REAL (hand)` | runs `48582414164` (tool `d0edb05`), `48619079375`, `48684797556`, `48686888126`, `48687830285`: success; pinned install; `contract OK version=1.0.0 files=13`; scan exit `0`; `state_mode: remote`; `planned=0 created=0` | Hand row 2. A dry run is never counted as an apply. |
| H03 | Permission refusal: apply without the state token | `REAL (hand)` | run `48584584330` failed by design; step "State token preflight (fail closed)" failed; scan never ran; no issue and no `upstream-state` ref | Hand row 3. |
| H04 | First real apply pins the baseline and writes the remote ledger | `REAL (hand)` | run `48684916001` success (`planned=0 created=0` by design); `upstream-state` ref created with two ledger commits ("advance cursor ...commits", "advance cursor ...releases"); document schema `4`, revision `2`, `executor_mode=cloud`; cursors pinned at upstream `74de58e` | Hand row 4. The tooling's `remote-ledger-ref` row (T08) stays `NOT TESTED` because the ref later moved. |
| H05 | Cross-runner persistence and repeat-scan dedup | `REAL (hand)` | run `48687952097` on a different runner: `planned=0 created=0` (baseline read from the remote ledger); every later repeat created nothing twice | Hand row 5. |
| H06 | Real issue creation through Actions apply | `REAL (hand)` | run `48688162800` `planned=1 created=1` (commit range → issue #1); run `48688483150` `planned=1 created=1` (GitHub Release v0.3.0 → issue #2); each later incremental apply created exactly one commit-range issue | Hand row 6. |
| H07 | A bare tag is not a release event | `REAL (hand)` | a bare tag `v0.3.0` produced only the commit-range task; the release task appeared after `gh release create` (the stream reads GitHub Release objects) | Hand row 7. |
| H08 | Local remote export, reconcile and consumer claim | `REAL (hand)` | `e2e.py remote-export`: export exit `0` with 2 tasks recovered from the remote ledger and the issue envelopes; reconcile exit `0`; consumer exit `0` with 2 hand-off artefacts; later exports recovered 6, 7, 8 and 10 tasks the same way | Hand row 8. |
| H09 | Forged exact copy of a recorded envelope | `REAL (hand)` | issue #4 = exact byte copy of #2's body: export exit `0` with 2 tasks (forged carrier ignored); reconcile exit `6`, kind `task-id-duplicated` (`[2, 4]`); closed and cleared → reconcile exit `0` | Hand row 9; done by hand. |
| H10 | Writer-lease race, apply wins | `REAL (hand)` | runs `48691631543` (apply `created=1`) and `48691626005` (harness scan `exit code 6 after 6562 ms`); no duplicate; reconcile exit `0` | Hand row 10; the opposite outcome from T16. |
| H11 | Writer-lease race, harness wins | `REAL (hand)` | runs `48691994286` (harness scan exit `0` after 36760 ms, created the issue) and `48691989113` (apply failed with `scan exit code: 6 (state conflict...)` in a 16 s job); no duplicate | Hand row 11. |
| H12 | Two callers of the reusable workflow are serialised | `REAL (hand)` | runs `48689385327` and `48689393658` dispatched together: both succeeded, `created=1` and `created=0`, no refusal possible; the called workflow's own group serialises callers | Hand row 12; this is not a lease test. T17 is the tooling's own two-caller observation. |
| H13 | Crash window: killed after the issue was created, before the record | `REAL (hand)` | harness run `48692603465` (kill 24.1 s after start): issue list +1; ledger intent `creating` without an issue number; records one short of intents; commits cursor not advanced | Hand row 13; done by hand. T18 stays `NOT TESTED` for the tool-driven kill. |
| H14 | Immediate recovery is refused by the dead writer's lease | `REAL (hand)` | run `48692805953`: `scan exit code: 6` in a 17 s job; meanwhile reconcile reported `issue-without-record` (warning, "run `scan --apply`; it recovers the lost disposition record") and export excluded the unrecorded task (7 of 8) | Hand row 14. |
| H15 | Recovery after the 900 s lease | `REAL (hand)` | run `48697902378`: `planned=1 created=0 adopted=1`; intent `verified` with issue #10; record present; commits cursor advanced to the upstream head; export 8 tasks | Hand row 15; the tooling's `interrupt-recovery` row (T19) stays `NOT TESTED`. |
| H16 | `create-outcome-unknown` after a killed scan, and its operator resolution | `REAL (hand)` | a later scan found intent `task-5b282583…` in `creating` with no issue and booked `abandoned` / `create-outcome-unknown`; the stream was BLOCKED (dry run reports read-only, apply exits `6`); evidence verified read-only (no issue, open or closed, carries the task id); audited `Ledger.resolve_block(allow_retry=True)` executed inside Actions by a test-only operator workflow (run `48711892940`: `abandoned/create-outcome-unknown` → `pending`); apply run `48711995371` created exactly 1 issue; the next dry run was clean | Hand row 16. |
| H17 | Controlled history rewrite → detection, task, block, restore | `REAL (hand)` | amend and force-push: dry runs `48699367985` / `48699525802` exit `0` with `anomaly: force-push`, one planned `history-reset` task, cursor unchanged; apply run `48699697805` created exactly one issue labelled `upstream.history-reset` and ended with `scan exit code: 6`; after the restore dry run `48700092219` was clean (`anomaly: none`) | Hand row 17. |
| H18 | Local topology end to end | `REAL (hand)` | `e2e.py local-flow`: validate `0`, dry-run `0`, apply `0` (`planned=1 created=1`), status `0`, export `0`, consumer `0` with 1 hand-off artefact; reconcile `6` is honest (the target also carries the cloud scanner's issues); its own issue (#11) is then reported by the remote ledger's reconcile as `issue-without-record` even after it was closed — the documented artefact of a target shared by two state modes | Hand row 18. |
| H19 | Private repositories: read-only projections with remote state | `REAL (hand)` | both test repositories private: status exit `0` (`remote-state`, revision 56); export exit `0` with 8 tasks + 1 `issue-closed` skip; reconcile exit `6` with only the expected #11 finding | Hand row 19. |
| H20 | Private repositories: consumer claims from the private remote ledger | `REAL (hand)` | 8 tasks claimed ("verified: contract schema, task identity and the trusted ledger digest match"), 16 hand-off artefacts with `CLAIMED` snapshots, consumer exit `0`; a second claim of a live task refused with exit `6` | Hand row 20. |
| H21 | Private upstream → public target | `REAL (hand)` | policy refusal exit `7` "refusing to publish private upstream data into a public repository"; nothing written | Hand row 21. |
| H22 | Private upstream + private target: security stream | `REAL (hand)` | commits and releases plan normally; the security stream is BLOCKED with `advisory-api-inaccessible` ("HTTP 404 from the security-advisories endpoint; this means the API is unavailable (permissions/GHAS), not that there are no advisories"); exit `6`; nothing written | Hand row 22. |
| H23 | Repository visibility | `REAL (hand)` | both test repositories were flipped to private for that phase and restored to PUBLIC; `Shawlaw/UpstreamSync` and its business neighbours CamDeck and AgentLoop stayed PUBLIC and untouched | Hand row 23. |
| N01 | A token lacking `Contents: read` on a private state repository | `NOT TESTED (real) / MOCK` | exactly one dedicated PAT exists (Contents read/write on the test target); the fail-closed behaviour (`AuthError`, exit `5`) is covered by offline tests only | Not real: the real-token scenario was not run; the class keeps both facts. |
| N02 | GitHub API rate limiting, network faults, mid-walk failures in the export | `MOCK` | covered by offline tests with in-memory fakes; real network stalls happened during the acceptance and surfaced as bounded failures of the tooling, not as product faults | Not real: in-memory fakes only. |
| N03 | The interruption crash window through the tooling | `NOT TESTED (tool) / REAL (hand)` | two tool-driven kills (25 s, 30 s) landed before the issue was created on a slow API day; the tool reports "the kill did not land in the crash window"; the hand-driven hit above is the real evidence | Tooling does not certify it; the class keeps the split. The hand evidence is H13-H15. |
| N05 | A real GitHub Release created by `advance-upstream --tag` | `REAL (hand)` | the tool publishes the release; verified by hand (`gh release create v0.3.0` then apply `created=1`) | The hand evidence lists this in its "not real" table because no tool row is produced for it; its class is `REAL (hand)`. |

**Earlier limitation, not a row:** the first `concurrency --callers` invocation shared one unit of
upstream work between the lease race and the two-caller observation, so the tooling could not
certify the two-caller row at that time. The follow-up tooling change gives that observation its
own unit of work, and the refreshed evidence certifies it as `REAL` in T17; the earlier limitation
is recorded here instead of as a contradictory `NOT TESTED` row.

## Row counts

Counted by the primary class of each row above (a composite class is also named in its notes):

| class | rows |
|---|---|
| `REAL` (tool-certified) | 14 |
| `REAL (hand)` | 24 (H01-H23 plus N05) |
| `MOCK` | 4 (T01, T03, T20, N02) |
| `NOT TESTED` | 5 (T08, T18, T19, N01, N03) |
| `BLOCKED` | 0 |
| **total** | **47** |

By source: 20 tooling rows (14 `REAL`, 3 `MOCK`, 3 `NOT TESTED`), 23 hand rows (all
`REAL (hand)`) and 4 "not real" rows (1 `NOT TESTED (real) / MOCK`, 1 `MOCK`,
1 `NOT TESTED (tool) / REAL (hand)`, 1 `REAL (hand)`). No `REAL` row is unqualified: every
tool-certified row has a tooling artefact, and every hand row is marked `REAL (hand)`.

## Residual risks documented for this candidate

These are accepted limitations, not open findings:

1. **The example consumer evaluates the issue state at export time.** A task whose issue was
   closed between `export` and the consumer's claim is still claimable from that stale pipe. The
   consumer re-verifies the trusted ledger, the payload digest and the claim lease at claim time,
   but it makes no issue call; `issue-closed` remains an export-only skip.
2. **A remote record's `evidence` is not digest-checked on read.** The remote `_validate_entries`
   re-checks `record_digest` over `evidence_digest` but does not re-derive it from the evidence map
   (the local backend does). A hand-edited `evidence.issue_number` on the state ref has three
   observed outcomes: it points at a **closed** non-envelope issue → export exits `0` and reports
   the task as an `issue-closed` skip (the task is quietly retired); it points at an **open**
   non-envelope issue → export exits `3` (contract); it points at a **missing** number → export
   exits `6` (state). An edited record reference can therefore only drop a task or fail the export
   — it can never make an unverified task be emitted. **Known limitation and operator rule:** treat
   the `upstream-state` ref as trusted state (write access is the state token) and investigate any
   unexpected `issue-closed` skip.
3. **An absent remote document exports as an empty success (exit `0`).** This is the documented
   "no state yet" case, not a claim that the remote repository has no recorded tasks.

## Formal release checklist

The state below is the state of the committed tree. "Operator action" is what still has to happen
before publication; an empty operator action means the item is complete for this candidate.

| # | Item | State | Operator action still needed |
|---|---|---|---|
| 1 | Frozen contract `contracts/issue-task/v1` byte-identical (`SHA256SUMS` pin) | Done: no diff under `contracts/` | None for the candidate; a contract change needs a `v2` protocol revision and contract-owner review. |
| 2 | Version metadata is `1.0.0` in `pyproject.toml`, `upstream_sync.__version__` and `uv.lock` | Done: the version test keeps the three equal | None. |
| 3 | Full test suite, lint, format, public-docs guard and workflow-contract tests pass on the committed head | Done on the committed head: the full suite, `ruff check`, `ruff format --check`, the public-docs/documented-commands/workflow-contract workflow tests and the contract diff all exited `0`; the suite reports 1559 passed | Re-run the same commands on the exact commit that is tagged. |
| 4 | Release tooling builds and verifies an artefact (`tools/release.py build` / `verify`) | Done on the committed head: `build` wrote the `1.0.0` wheel, sdist, `SBOM.json` and `SHA256SUMS`; `verify` passed all 11 checks in a fresh pip environment | The release workflow rebuilds and re-verifies from the tagged commit; verify the published artefact. |
| 5 | Public real-Actions acceptance (baseline, dry run, apply, issue creation, remote ledger, repeat dedup) | Done: T05-T07, H02-H06 | None. |
| 6 | Ledger writer-lease race, caller serialisation, crash-window recovery, history rewrite, negative scenarios | Done: T11-T17, H09-H17; the tooling's crash-window rows T18/T19 remain `NOT TESTED` (hand evidence H13-H15) | None for the candidate; the tool-driven crash-window row stays `NOT TESTED` and its hand evidence is H13-H15. |
| 7 | Local topology and local consumer claim | Done: T09, T10, H18 | None. |
| 8 | Private-repository phase (read-only projections, remote-ledger claims, private→public refusal, private security block, visibility restored) | Done by hand: H19-H23 | None; the test repositories are public again. |
| 9 | A token without `Contents: read` on a private state repository | `NOT TESTED` (N01); `AuthError`/exit `5` is `MOCK` only | Either run a dedicated no-contents-read token scenario against a private state repository (expected exit `5`), or explicitly accept the documented limitation in the release notes. |
| 10 | Real GitHub rate limits, network faults and mid-walk export failures | `MOCK` only (N02) | Accept the in-memory failure-injection coverage, or authorize a controlled real-API fault run. |
| 11 | The interruption crash window and its recovery through the tooling | `NOT TESTED` for the tool (T18, T19); `REAL (hand)` in H13-H15 | Either tune the tool-driven kill window and re-run `interrupt`/`recover`, or accept the hand evidence as the release evidence. |
| 12 | macOS | CI matrix extended with `macos-latest` (Python 3.12 and 3.13); the suite is platform-independent by static inspection (the workflow-contract shell runs under the POSIX bash macOS ships, the path/encoding and `uv`/`pip` cases carry their own skips); result recorded by the lead from the real CI run | None for the tooling; the lead records the macOS job result from the real CI run and assigns its class. |
| 13 | Signed or attested release artefacts | Done in the release pipeline: `.github/workflows/release.yml` attests every file in `dist/` (wheel, sdist, `SBOM.json`, `SHA256SUMS`) with `actions/attest-build-provenance` and OIDC, with no secret and no package index; the attestation can also be produced for a pinned commit in `build-only` mode, before any tag exists | Dispatch `mode=build-only -f ref=<reviewed commit>` to prove the pipeline and the attestation before tagging, then `mode=build-only -f tag=…` after tagging, and verify with `gh attestation verify <file> --repo Shawlaw/UpstreamSync`; the attestation proves provenance, not review. |
| 14 | Revision-bracket caveat documented (a range is pinned to the SHAs it was observed at) | Documented in `docs/design.md` and `docs/PINS.md` | Read the caveat before publishing the pin block; no code change. |
| 15 | Single-Dispatcher scope documented (one authoritative local Dispatcher with its shared claim store; no cross-machine lease) | Documented in `docs/local-consumer.md` and the example README | None; it is a scope statement, not a defect. |
| 16 | Shared-target artefact documented (a target used by two state modes keeps one `issue-without-record` finding) | Documented in `docs/runbook.md`, `docs/e2e.md` and the example README | None; reconcile reports it and never repairs it. |
| 17 | CLI command to resolve a BLOCKED intent | Open limitation: resolution uses the audited ledger API (`Ledger.resolve_block`), as documented in `docs/runbook.md`; the operator-action workflow is now in the tree as `e2e/target/e2e-resolve-block.yml.tmpl` | Decide at release: accept the documented operator procedure, or schedule a CLI wrapper as post-release work. |
| 18 | Independent high-tier review gate | Complete on this branch: fresh sessions reviewed `96a618f`, `8c4b5cc`, `9c6e140`, `908ac4a` and `f6cf714` and found 3, 3, 1, 1 and 2 findings (all in evidence text, checklist rows, tests and doc sentences; none in product code); each was repaired and the repair re-reviewed; the verdicts are `RC2-final-review-1…5` and the final delta confirmation is recorded on the pull request | Authorize publication explicitly after reading that record; the review gate never authorizes a release by itself. |
| 19 | Git tag, GitHub release and package publication | Not done, by design: the pipeline exists and has not run | Give explicit publication authorization, prove the pipeline with `mode=build-only -f ref=<reviewed commit>`, create the annotated tag on that commit, dispatch `release.yml` for the tag (`mode=build-only`, inspect, then `mode=publish`); no package is published to a package index. |
| 20 | Pin block placeholders filled with the final tag/commit values | Not done (there is no tag yet) | Tag, then fill and verify the pin block from the released commit ([`release.md`](release.md) step 6). |
| 21 | Package classifier | Done: `Development Status :: 5 - Production/Stable` in `pyproject.toml` | None. |
| 22 | Acceptance `STATE_TOKEN` (the fine-grained PAT behind the Actions secret: 7-day expiry, `Contents: read and write` on the test target only) | Open: the token is still configured so the next acceptance can reuse it | **Revoke it** now that the acceptance is complete, or rotate it before the next acceptance and confirm the replacement; automation may not rotate credentials itself. |
| 23 | Isolated target repository for the first real consumer | Open: the consumer claims (T10, H20) ran only against the shared E2E target, which two state modes share | Provide an isolated target repository with a single state mode before any real local consumer claims from remote state; the shared E2E target is test data. |
| 24 | Release pipeline: artefacts come only from public GitHub Actions, are attested, and need no secret | Done: `.github/workflows/release.yml` is `workflow_dispatch` only, declares `permissions: {}` with exactly three permissions in the build job and `contents: write` in the `publish` job behind `environment: release`, uses five pinned actions, contains no package-index step and no secret, and `tests/test_release_workflow.py` proves every rule with a mutation table; `mode=build-only` also accepts a pinned commit (`ref`) so the pipeline is provable before any tag exists, while `publish` requires a tag | Dispatch it after tagging, or before tagging with `-f ref=<reviewed commit>` in `build-only` mode; nothing is built on a developer machine for a release. |

# UpstreamSync end-to-end acceptance evidence

Generated at 2026-12-11T06:04:12Z by `e2e/e2e.py collect`.

* tool commit: `28971db34a2ed86bf58eab5ad6b0a35b4c21cec7`
* authenticated login: `Shawlaw`
* target: `Shawlaw/UpstreamSync-E2E-Target`
* upstream: `Shawlaw/UpstreamSync-E2E-Upstream`

## Evidence classes

| class | meaning |
|---|---|
| `REAL` | executed against real GitHub in this acceptance (run URL, issue URL or CLI exit code) |
| `MOCK` | covered by an automated test with in-memory fakes |
| `BLOCKED` | cannot run until the named operator action |
| `NOT TESTED` | neither, and the reason is named |

## Acceptance rows

| row | class | justification |
|---|---|---|
| `guard-allowlist` | `MOCK` | covered by offline tests with in-memory fakes: tests/test_e2e_tools.py::test_every_mutating_function_refuses_a_foreign_repository, tests/test_e2e_tools.py::test_allowlist_refuses_look_alikes |
| `target-templates` | `REAL` | target head d997fe2573180160f1ea88645026253b1c148251 carries the files rendered for tool 28971db34a2ed86bf58eab5ad6b0a35b4c21cec7 (changed=True) |
| `prepare-idempotent` | `MOCK` | covered by offline tests with in-memory fakes: tests/test_e2e_tools.py::test_ensure_repository_refuses_unmarked_non_empty, tests/test_e2e_tools.py::test_ensure_repository_refuses_a_different_owner |
| `secret-state-token` | `REAL` | gh secret list exited 0 and named STATE_TOKEN (names only; the value is never read) |
| `dry-run` | `REAL` | a real Actions dry run succeeded with contract OK and the pinned install; it proves the read-only path only (it created no issue) (run https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48712235218) |
| `apply-create` | `REAL` | a real Actions apply succeeded and created 1 issue(s) (run https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711995371) |
| `apply-repeat` | `REAL` | a real apply run after a previous one created no issue (planned=1, created=0, adopted=1): the previously created issue was adopted, not duplicated (run https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48697902378) |
| `remote-ledger-ref` | `NOT TESTED` | the upstream-state ref now differs from what the recorded apply observed (recorded 'f787b83261dc55250d617a4c0984afc1664446ee', current '0f8bf16381c17d9cf321a4fafa24cf025bd6ae56') |
| `local-flow` | `REAL` | the local topology ran: apply=0, consumer=0, dry-run=0, export=0, reconcile=6, status=0, validate=0 (reconcile reported drift against the cloud ledger's issues with exit 6, without repairing it) |
| `remote-export` | `REAL` | the remote export recovered 2 task(s) from the target issue envelopes and the example consumer wrote 2 hand-off artefact(s) |
| `negative-outside` | `REAL` | the negative scenario was detected with the expected exit code and the state was restored; the remaining reconcile finding is exactly the expected issue-without-record left by the local-topology phase on the shared target |
| `negative-inside` | `REAL` | the negative scenario was detected with the expected exit code and the state was restored; the remaining reconcile finding is exactly the expected issue-without-record left by the local-topology phase on the shared target |
| `negative-closed` | `REAL` | the negative scenario was detected with the expected exit code and the state was restored; the remaining reconcile finding is exactly the expected issue-without-record left by the local-topology phase on the shared target |
| `negative-forged` | `REAL` | the negative scenario was detected with the expected exit code and the state was restored; the remaining reconcile finding is exactly the expected issue-without-record left by the local-topology phase on the shared target |
| `negative-rewrite` | `REAL` | the rewritten upstream produced the observed behaviour: a dry run exited 0 with planned=1 and anomaly=force-push (force-push planned=1 cursor=17c3ea251e509c40be7c248aab220727018fe788 blocked=[]), an apply created one issue labelled upstream.history-reset and then the stream blocked (exit 6) with the cursor unchanged, and after the restore the dry run was clean (planned=0, anomaly=none) |
| `concurrency` | `REAL` | the manual interruption harness and an ordinary apply were dispatched together and contended for the ledger writer lease: interrupt created 1 task(s), apply refused with exit 6, and no duplicate task id exists |
| `callers-serialised` | `REAL` | two callers of the called workflow are serialised by its own upstream-sync-watch-<owner/repo> group: both succeeded and exactly one created 1 task(s) ({'first': 1, 'second': 0}); this is not a lease test |
| `interrupt` | `NOT TESTED` | the kill did not land in the crash window: the ledger shows no intent without a record and no record without an issue |
| `interrupt-recovery` | `NOT TESTED` | not observed in this acceptance run |
| `fault-injection` | `MOCK` | covered by offline tests with in-memory fakes: tests/test_ledger_recovery.py, tests/test_github_transport.py |

## Workflow runs

| run | mode | conclusion | URL |
|---|---|---|---|
| 48715846981 | e2e-scan-b | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715846981 |
| 48715840647 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715840647 |
| 48715627566 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715627566 |
| 48715618837 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48715618837 |
| 48714035545 | e2e-scan-b | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48714035545 |
| 48714028734 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48714028734 |
| 48713844544 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48713844544 |
| 48713836181 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48713836181 |
| 48713485514 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48713485514 |
| 48712235218 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48712235218 |
| 48711995371 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711995371 |
| 48711892940 | e2e-resolve-block | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711892940 |
| 48711574720 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711574720 |
| 48711119327 | e2e-scan-b | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711119327 |
| 48711110833 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48711110833 |
| 48710997043 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48710997043 |
| 48710988139 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48710988139 |
| 48710711676 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48710711676 |
| 48708589704 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48708589704 |
| 48703597392 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48703597392 |
| 48703401029 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48703401029 |
| 48703393400 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48703393400 |
| 48700092219 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48700092219 |
| 48699697805 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48699697805 |
| 48699525802 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48699525802 |
| 48699367985 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48699367985 |
| 48697902378 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48697902378 |
| 48692805953 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48692805953 |
| 48692603465 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48692603465 |
| 48691994286 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48691994286 |
| 48691989113 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48691989113 |
| 48691631543 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48691631543 |
| 48691626005 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48691626005 |
| 48690048042 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48690048042 |
| 48690042998 | e2e-interrupt | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48690042998 |
| 48689745727 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48689745727 |
| 48689393658 | e2e-scan-b | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48689393658 |
| 48689385327 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48689385327 |
| 48688483150 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48688483150 |
| 48688162800 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48688162800 |
| 48687952097 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48687952097 |
| 48687830285 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48687830285 |
| 48687005925 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48687005925 |
| 48686888126 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48686888126 |
| 48684916001 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48684916001 |
| 48684797556 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48684797556 |
| 48619079375 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48619079375 |
| 48584584330 | e2e-scan | failure | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48584584330 |
| 48582414164 | e2e-scan | success | https://github.com/Shawlaw/UpstreamSync-E2E-Target/actions/runs/48582414164 |

## Issues

| number | state | task issue | URL |
|---|---|---|---|
| 22 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/22 |
| 21 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/21 |
| 20 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/20 |
| 19 | CLOSED | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/19 |
| 18 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/18 |
| 17 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/17 |
| 16 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/16 |
| 15 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/15 |
| 14 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/14 |
| 13 | CLOSED | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/13 |
| 12 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/12 |
| 11 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/11 |
| 10 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/10 |
| 9 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/9 |
| 8 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/8 |
| 7 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/7 |
| 6 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/6 |
| 5 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/5 |
| 4 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/4 |
| 3 | CLOSED | False | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/3 |
| 2 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/2 |
| 1 | OPEN | True | https://github.com/Shawlaw/UpstreamSync-E2E-Target/issues/1 |

## Remote ledger

* `upstream-state` ref: `0f8bf16381c17d9cf321a4fafa24cf025bd6ae56`

## Secrets

* secret names visible on the target: STATE_TOKEN
* no secret value was read, printed, logged or stored by the tooling

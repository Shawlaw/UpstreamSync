# End-to-end acceptance

UpstreamSync's real end-to-end acceptance runs against two dedicated GitHub test repositories and
proves what the unit suite cannot: the pinned install inside GitHub Actions, a successful contract
verification, a real read-only scan, real issue creation, the remote `upstream-state` ledger, the
ledger's single-writer lease (the manual interruption harness racing an ordinary apply), an
interrupted-apply crash window and its later recovery, the local consumer topology, the safe
negative scenarios and the private-repository phase. It never runs against a production or
business repository.

* The runbook - prerequisites, the exact order of phases, the manual `STATE_TOKEN` secret step, the
  evidence classes, troubleshooting and teardown - is [`e2e/README.md`](../e2e/README.md).
* The orchestrator is [`e2e/e2e.py`](../e2e/e2e.py); it enforces the two-repository allowlist and
  never reads, prints or stores a token value. The target templates include the reviewed
  `e2e-resolve-block.yml` operator action for a `create-outcome-unknown` block
  ([`../e2e/target/e2e-resolve-block.yml.tmpl`](../e2e/target/e2e-resolve-block.yml.tmpl)); the
  procedure is in [`runbook.md`](runbook.md).
* The final acceptance matrix, the two `REAL` kinds (tooling and hand) and the release checklist are
  in [`acceptance.md`](acceptance.md).
* The offline tests are [`tests/test_e2e_tools.py`](../tests/test_e2e_tools.py).

## Final phase order and expected counts

The public phases run first; the local topology runs last among them because it leaves one expected
`issue-without-record` finding on the shared target; the private phase is a manual visibility flip
at the very end, followed by `collect`.

| # | phase | command | expected result |
|---|---|---|---|
| 1 | prepare | `python e2e/e2e.py prepare --tool-sha <full-commit-sha>` | both repositories created or adopted idempotently; upstream seeded only when empty; target files pushed only when they differ |
| 2 | first dry run | `python e2e/e2e.py dry-run --tool-sha <full-commit-sha>` | `contract OK`, pinned install, scan exit `0`, `planned=0, created=0` (read-only) |
| 3 | first apply | `python e2e/e2e.py apply --tool-sha <full-commit-sha> --expect-created 0` | pins the baseline and writes the remote ledger; creates nothing |
| 4 | advance | `python e2e/e2e.py advance-upstream --commits 1 --tag v0.3.0` | one commit and one GitHub Release (a bare tag is not a release event) |
| 5 | planned dry run | `python e2e/e2e.py dry-run --tool-sha <full-commit-sha>` | `planned>0, created=0` |
| 6 | creating apply | `python e2e/e2e.py apply --tool-sha <full-commit-sha> --expect-created 2` | two issues created; remote ledger CAS advances |
| 7 | repeat apply | `python e2e/e2e.py apply --tool-sha <full-commit-sha> --expect-created 0` | no duplicate issue |
| 8 | lease race (and callers) | `advance-upstream --commits 1`, then `python e2e/e2e.py concurrency --tool-sha <SHA> --expect-created 1 [--callers]` | exactly one scan creates; the other is refused with exit `6`; no duplicate. `--callers` first adds its own unit of upstream work and observes two callers serialised (one creates, one creates `0`) |
| 9 | interrupt and recovery | `python e2e/e2e.py interrupt --tool-sha <SHA> --kill-after-ms 25000`, then `python e2e/e2e.py recover --tool-sha <SHA> --lease-wait-seconds 900` | the kill lands in the crash window; recovery exits `0` with `created=0`, a record per task issue, no duplicate |
| 10 | local topology (last public phase) | `python e2e/e2e.py local-flow --state out/e2e/local/ledger.sqlite` | validate/dry-run/apply/status/export/consumer `0`; reconcile `0` or `6` (drift reported); one local issue |
| 11 | remote export | `python e2e/e2e.py remote-export` | export `0` with at least one task; reconcile `0` or `6`; consumer claims with hand-off artefacts |
| 12 | negatives | `python e2e/e2e.py negative --rewrite-upstream` | each scenario detected with its expected exit code and restored; the rewrite shows `force-push`, one `history-reset` issue, a blocked stream and a clean post-restore dry run |
| 13 | collect | `python e2e/e2e.py collect --out out/e2e` | JSON and Markdown evidence from this session's own artefacts; run ids re-verified; older runs rejected |
| P | private phase (manual, last) | flip both dedicated repositories to private by hand, run the documented `status`/`export`/`reconcile`/consumer/policy/security checks, flip them back to public | read-only projections and remote-ledger claims work; private→public is refused with exit `7`; the private security stream is blocked with `advisory-api-inaccessible` (exit `6`); both repositories are public again |

A phase that cannot be certified keeps its honest class: `callers-serialised`, `concurrency`,
`negative-*` and `remote-export` are `REAL` only on this session's own artefacts; a tool-driven kill
that misses the crash window leaves `interrupt` / `interrupt-recovery` `NOT TESTED` (the hand-driven
hit is `REAL (hand)`); `MOCK` requires the named offline test. The full legend is in
[`e2e/README.md`](../e2e/README.md#evidence-classes).

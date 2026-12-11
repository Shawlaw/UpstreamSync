# End-to-end acceptance

UpstreamSync's real end-to-end acceptance runs against two dedicated GitHub test repositories and
proves what the unit suite cannot: the pinned install inside GitHub Actions, a successful contract
verification, a real read-only scan, real issue creation, the remote `upstream-state` ledger, the
ledger's single-writer lease (the manual interruption harness racing an ordinary apply), an
interrupted-apply crash window and its later recovery, the local consumer topology and the safe
negative scenarios. It never runs against a production repository.

* The runbook - prerequisites, the exact order of phases, the manual `STATE_TOKEN` secret step, the
  evidence classes, troubleshooting and teardown - is [`e2e/README.md`](../e2e/README.md).
* The orchestrator is [`e2e/e2e.py`](../e2e/e2e.py); it enforces the two-repository allowlist and
  never reads, prints or stores a token value.
* The offline tests are
  [`tests/test_e2e_tools.py`](../tests/test_e2e_tools.py).

Short version:

```console
$ python e2e/e2e.py guard
$ python e2e/e2e.py prepare --tool-sha <full-commit-sha>
$ python e2e/e2e.py dry-run --tool-sha <full-commit-sha>
$ python e2e/e2e.py apply --tool-sha <full-commit-sha> --expect-created 0
$ python e2e/e2e.py advance-upstream --commits 1 --tag v0.3.0   # tag + GitHub Release
$ python e2e/e2e.py apply --tool-sha <full-commit-sha> --expect-created 2
$ python e2e/e2e.py concurrency --tool-sha <full-commit-sha> --expect-created 1  # harness vs apply
$ python e2e/e2e.py interrupt --tool-sha <full-commit-sha> --kill-after-ms 25000
$ python e2e/e2e.py recover --tool-sha <full-commit-sha> --lease-wait-seconds 900
$ python e2e/e2e.py collect --out out/e2e
```

The generated JSON and Markdown evidence files label every acceptance row `REAL`, `MOCK`,
`BLOCKED` or `NOT TESTED` with a justification; a dry run is never counted as an apply,
`planned=0, created=0` is never counted as issue creation, a failed negative scenario or an
undetected history rewrite is never `REAL`, and an older Actions run can never satisfy a row from
this acceptance. Read the runbook before dispatching an apply: the `STATE_TOKEN` secret is a manual
step, and the remote ledger write never uses the `gh` CLI login.

# Releasing UpstreamSync

A release is a set of artefact bytes plus the proof of where those bytes came from. Both come from
public GitHub Actions; a developer machine never produces a release artefact.

## What a release is, and what it is not

* **Artefacts come only from the `release` workflow.** `.github/workflows/release.yml` is
  `workflow_dispatch` only. It checks out an existing annotated tag (or, in `build-only` mode, a
  pinned commit), builds the wheel, the sdist, the SBOM and `SHA256SUMS` from that committed tree,
  proves the wheel installs in a fresh environment, signs a build-provenance attestation with its
  OIDC identity, and only then — on an explicit `mode=publish` dispatch — creates the GitHub
  release from those same bytes.
* **No package index.** This release is not published to PyPI and the workflow contains no
  package-index step, no `twine`, no upload token and no repository secret. The wheel and the
  sdist are release assets on the GitHub release; a consumer installs from them or from the pinned
  commit.
* **No secret of any kind.** The build job uses the automatic job token (`github.token`) for
  read-only repository access and OIDC (`id-token: write`) for the attestation; the publish job
  uses the job token to create the release. `permissions: {}` is declared at workflow level, so a
  job that forgot to declare its own permissions would have none.
* **A local build is a smoke test, not a release.** `python tools/release.py build --out dist`
  and `python tools/release.py verify --dir dist` are how a reviewer checks the tooling on a
  developer machine. They produce artefacts that are never released: for a release the workflow
  rebuilds from the tag, and the tag build's SHA-256 values are the released ones. A `ref` run
  rebuilds from the pinned commit and publishes nothing, so its hashes are not release hashes
  either.

## Choosing the source: `tag` or `ref`

A dispatch names **exactly one** source:

* **`tag`** — an existing annotated tag of the form `vX.Y.Z`. This is the release path. The
  workflow verifies the tag shape, that the tag object is annotated, that the checkout is the tag's
  commit, and that `pyproject.toml` declares the version the tag names (without its `v`).
* **`ref`** — a full 40-character commit SHA of `Shawlaw/UpstreamSync`. This is the **proof path**:
  it builds, verifies, asserts `SHA256SUMS`, attests and uploads exactly as the tag path does, so
  the pipeline can be proven before any tag exists. The workflow verifies that the input is a full
  lowercase SHA and that the checkout is exactly that commit, and it skips **only** the
  tag-specific checks (there is no tag to check). The attestation still binds the artefact bytes to
  this repository, this workflow and that commit.

`mode=publish` requires `tag`: a release is always an annotated tag, and a ref is refused for
publication (the publish job additionally does not start without a tag). `mode=build-only` accepts
either source. Giving both inputs, or neither, is refused before anything is built.

## Who may run it

`workflow_dispatch` can be started by a user with **write access** to the repository. The build job
runs immediately. The publish job runs behind `environment: release`, so the environment's
protection rule (required reviewers, or a wait timer) is the operator's control over publication:
without an approval from the protection rule, nothing is published. The workflow file's
permissions are the first control (the publish job can only write the repository, nothing else);
the environment rule is the second.

## The procedure

1. **Final independent review.** Review the exact commit that will be tagged. Confirm the version
   is `1.0.0` in the three pinned places (`pyproject.toml`, `upstream_sync.__version__`,
   `uv.lock`), the classifier is `Development Status :: 5 - Production/Stable`, the frozen
   contract is byte-identical, and the full suite, lint and the release tooling pass on that
   commit.
2. **Prove the pipeline on the reviewed commit, before any tag exists.** This runs the real build,
   fresh-install proof, `SHA256SUMS` assertion, attestation and upload against the commit — and
   publishes nothing:

   ```console
   gh workflow run release.yml -f mode=build-only -f ref=<full 40-character commit sha>
   gh run list --workflow release.yml --limit 1
   ```

   The `ref` must be the full lowercase SHA. If this run fails, fix the commit or the workflow and
   review the new commit; no tag has been created yet. The artefacts from this run are a proof of
   the pipeline and are **not** the released ones — the release is built again from the tag.
3. **Tag the reviewed commit.** First move the entries under `## [Unreleased]` in
   `CHANGELOG.md` into a `## [1.0.0] — <date>` section: the publish job generates the release
   notes from that section inside the sdist and refuses a version with no section instead of
   inventing notes. Then create an annotated tag on that commit, never on a branch tip that has
   moved since the review:
   `git tag -a v1.0.0 -m "UpstreamSync 1.0.0" <reviewed-commit>` and push the tag
   (`git push origin v1.0.0`). The workflow refuses a lightweight tag, a tag that does not exist,
   a checkout that is not the tag's commit, and a `pyproject.toml` version that does not equal the
   tag without its `v`.
4. **Build, verify and attest the tag without publishing.**

   ```console
   gh workflow run release.yml -f tag=v1.0.0 -f mode=build-only
   gh run list --workflow release.yml --limit 1
   ```

   The default mode is `build-only`, so a dispatch that does not ask to publish cannot publish.
   Download `release-dist` from the run, compare its `SHA256SUMS` with the run log
   (`sha256sum -c SHA256SUMS`), and verify the provenance:

   ```console
   gh attestation verify upstream_sync-1.0.0-py3-none-any.whl --repo Shawlaw/UpstreamSync
   gh attestation verify upstream_sync-1.0.0.tar.gz --repo Shawlaw/UpstreamSync
   gh attestation verify SBOM.json --repo Shawlaw/UpstreamSync
   ```

   Every file in `dist/` is attested: the wheel, the sdist, `SBOM.json` and `SHA256SUMS`. The
   attestation binds the file's bytes to this repository, this workflow file and the tag's commit.
5. **Publish the GitHub release.** Only after step 4 was inspected:

   ```console
   gh workflow run release.yml -f tag=v1.0.0 -f mode=publish
   ```

   The publish job downloads the attested artefact, re-verifies `SHA256SUMS` on the downloaded
   bytes, refuses when a release already exists for the tag (or when that cannot be proven), and
   creates the release with `gh release create --verify-tag`, attaching every file in `dist/` and
   using release notes generated from the `CHANGELOG.md` section of that version inside the sdist.
   It never moves, replaces or deletes a tag or a release.
6. **Record the release.** Fill the pin block in `docs/PINS.md` with the released commit, the
   contract tree SHA and the per-file hashes (`python tools/pins.py --repo-sha <commit>`), link
   the release and its attestation verification in the tracking issue, and state which builder the
   SBOM names (`python -m build` in the workflow). Update [`acceptance.md`](acceptance.md) with
   the release row and the macOS result the lead recorded from the real CI run.

## What each job may do

| job | runner | permissions | steps |
|---|---|---|---|
| `build` | `ubuntu-latest` | `contents: read`, `id-token: write`, `attestations: write` | check out the tag's commit (or the pinned commit) without persisting credentials; verify the tag or the commit; install the build backend; `tools/release.py build` / `verify`; assert `SHA256SUMS` covers the wheel and the sdist; attest every file in `dist/`; upload `release-dist` |
| `publish` | `ubuntu-latest`, behind `environment: release`, `if: inputs.mode == 'publish' && inputs.tag != ''` | `contents: write` | download `release-dist`; `sha256sum --check --strict SHA256SUMS`; refuse an existing release; generate the notes from the sdist's `CHANGELOG.md`; `gh release create --verify-tag` with `dist/*` |

Top-level `permissions: {}` and `concurrency: {group: upstream-sync-release,
cancel-in-progress: false}` are declared once; an in-flight release is never cancelled. Every
action is pinned to a full 40-character commit SHA; the release procedure's approved pins are in
`tests/test_release_workflow.py` and a changed pin fails that test.

## Refusals and what they mean

| step | refusal |
|---|---|
| source | both `tag` and `ref` are given, or neither is |
| publish source | `mode=publish` with a `ref` (a release is always a tag) |
| tag shape | the `tag` input is not `vX.Y.Z` |
| tag exists | the input names a tag that is not in the repository |
| tag kind | the input names a lightweight tag instead of an annotated one |
| tag checkout | the checkout is not the tag's commit |
| tag version | `pyproject.toml` declares a version the tag does not name |
| ref shape | the `ref` input is not a full 40-character lowercase commit SHA |
| ref checkout | the checkout is not the requested commit |
| build | the working tree is not the committed one (`release.py` refuses a dirty tree) |
| verify | the wheel does not install, its version or embedded contract does not match, or a check fails (exit `3`) |
| checksums | `SHA256SUMS` does not cover the wheel and the sdist, or a hash does not match |
| publish | `SHA256SUMS` does not match the downloaded bytes; a release already exists; the release status cannot be proven |

## Limits of this procedure

* **No PyPI in this release.** The artefacts exist as GitHub release assets and as the attested
  build output of the tag; nothing is uploaded to a package index, and no token for one exists.
* **A commit proof is not a release.** The `ref` path proves the pipeline and the attestation binds
  the bytes to the commit, but nothing is published from it and it creates no tag. Only the
  `tag` + `mode=publish` dispatch creates a release.
* **The attestation proves provenance, not quality.** It states that this workflow built these
  bytes from this repository at this commit; it does not replace the review in step 1, and the SBOM
  is descriptive rather than an attestation of its own.
* **The release notes are generated from the changelog.** A version without a `CHANGELOG.md`
  section cannot be published: the publish job stops instead of inventing notes.
* **Only the tag's commit is released.** There is no way to attach the release to a branch, a
  different commit or a locally built artefact; the workflow would have to change, which is itself
  reviewable.
* **The macOS result is a CI fact, not a local one.** The test matrix runs Linux, macOS and
  Windows; the release build runs on `ubuntu-latest` only, and the wheel is `py3-none-any`.

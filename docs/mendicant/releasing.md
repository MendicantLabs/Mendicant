# Release process (FR-10.09)

Publication requires explicit maintainer approval. The release script
enforces this with an environment gate and a green beta validation;
there is no auto-publish workflow in the repository.

## Steps

1. **Confirm the tree is clean.** The script refuses to tag with
   uncommitted changes, so `HEAD` is exactly what ships.
2. **Run the release script:**

   ```sh
   MENDICANT_RELEASE_APPROVED=1 RELEASE_VERSION=v0.1.0-beta.1 \
       python3 scripts/release/release.py
   ```

   The script, in order:
   - refuses on a dirty tree or if `HEAD` already carries a tag,
   - runs `scripts/validate_beta.py` (clean install from a freshly
     built wheel plus the security and evidence-integrity acceptance
     suites) and refuses on any failure or skip,
   - refuses without `MENDICANT_RELEASE_APPROVED=1`,
   - requires `docs/mendicant/changelog.md` to exist,
   - creates an annotated tag,
   - builds the release bundle from the tagged tree and writes
     `dist/` with wheel, sdist, `SHA256SUMS.txt`, and
     `provenance.json` (commit, tag, dependency lock hash, builder,
     platform, artifact checksums).

`release.py` is a beta tag-and-build entrypoint, not the complete release
verification gate. Its beta step runs `validate_beta.py` (four acceptance files),
not the full `scripts/ci_local.sh` zero-skip suite, browser matrix, or Docker L4
suite. Run the required M6 fast, browser, and available Docker gates before
requesting release approval. The script creates the tag before invoking the build;
if the build fails, inspect and remove the local tag only after confirming the
failure, then fix the cause rather than rerunning blindly.

3. **Publish manually.** Attaching the changelog, migration notes
   (`changelog.md`, Migration notes), rollback guidance
   (`changelog.md`, Rollback guidance), `SHA256SUMS.txt`, and
   `provenance.json` to the release notes is a human step. Nothing
   uploads itself.

## Changelog policy

Every release entry covers: what changed, migration notes referencing
the alembic revisions it ships, and rollback guidance. The changelog
lives at `docs/mendicant/changelog.md` and is validated by the
release script's existence check.

## Approval semantics

`MENDICANT_RELEASE_APPROVED=1` is the explicit maintainer approval
record for a run. Approval is per-invocation: the variable must be
present every time. A maintainer who has not reviewed the diff, the
scorecard (`docs/mendicant/scorecard.md`), the supply-chain review
(`docs/mendicant/supply-chain.md`), and the beta validation results
(`docs/mendicant/beta-validation.md`) should not set it.

## M4 additions: SBOMs, third-party notices, multi-arch GHCR build, cosign (PRD rev 1.5.0)

`release.yml` keeps the original gated `workflow_dispatch` + `release`
environment build, wheel clean-install smoke, `dist/` upload, and adds:
1. CycloneDX 1.5 SBOM generation into `dist/` (`sbom-python.cdx.json` from the 63
   `requirements.lock` runtime pins, `sbom-web.cdx.json` from 140 production npm
   `name@version` entries) plus `scripts/generate_third_party_notices.py --check`
   and `scripts/cleanroom_audit.py` gates before upload.
2. SBOM SHA-256 digests appended to `dist/SHA256SUMS.txt` and verified with
   `(cd dist && sha256sum -c SHA256SUMS.txt)` before artifact upload.
3. Optional `multiarch-images` job (`needs: build`, `environment: release`,
   `permissions: contents:read, packages:write, id-token:write`). It runs ONLY on
   `workflow_dispatch` with boolean input `push: true`. It builds and pushes all
   four Mendicant images (`docker/Dockerfile.app`, `.proxy`, `.sandbox`,
   `.sandbox-manager`, which already pin both `NUCLEI_SHA256_AMD64/ARM64` and
   `HTTPX_SHA256_AMD64/ARM64`, `ASNMAP_SHA256_AMD64/ARM64`, and the pinned Censys wheel/dependency hashes) for `linux/amd64,linux/arm64` to
   `ghcr.io/<owner>/mendicant-<component>:<tag>` with Buildx OCI provenance and
   SBOM attestations (`provenance: true`, `sbom: true`), then signs each
   multi-arch image index by digest using keyless Sigstore OIDC via
   `sigstore/cosign-installer@v4.1.4` (Cosign v3; `cosign sign --yes <img>@<digest>`).
   Without `push: true` (and release environment approval), nothing is pushed or
   signed. Digest manifests are uploaded per component as workflow artifacts.

Offline/local verification after downloading a multi-arch image and its
`signed-images.txt` artifact (requires `cosign` and network access to Sigstore's
Rekor transparency log and GHCR):

```bash
cosign verify ghcr.io/<owner>/mendicant-app@sha256:<digest> \
  --certificate-identity-regexp "https://github.com/<owner>/<repo>/\.github/workflows/release.yml@.*" \
  --certificate-oidc-issuer "https://token.actions.githubusercontent.com"
```

Also verify `SHA256SUMS.txt` from `dist/` locally (`sha256sum -c SHA256SUMS.txt`).

**Verification honesty note:** the M4 workflow changes in this repository were
validated as YAML syntax and via unit tests of the local generator/gate scripts,
and the SBOM, notices `--check`, pip-audit (with documented exception), and
clean-room scripts were executed locally. None of `ci.yml`, `e2e.yml`, or
`release.yml` has yet been executed on GitHub Actions from this build
environment, and no multi-arch image push or cosign signature has been
performed here. M4 requires two consecutive green GitHub `--full` runs before
v1 release sign-off; that evidence must come from real GitHub runs.


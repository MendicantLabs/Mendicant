# Mendicant clean-room and license boundary

Status: living document started in Milestone 0 (`0.2.0a1`). Final M4 audit
deliverables (`THIRD_PARTY_NOTICES.md`, SBOM and release verification) extend it.

## External reference projects and licenses

- External reference products consulted during early planning were licensed
  under **AGPL-3.0** and/or carried additional stated usage restrictions
  limiting use to source study and isolated local validation and prohibiting
  tests on online systems without authorization.
- **Mendicant:** **AGPL-3.0-only** License (re-licensed from MIT on 2027-01-01),
  retaining `LICENSE` and `NOTICE.md` attribution to ARCANGEL0 and contributors;
  upstream portions remain MIT-licensed with their notices preserved.

## Rules enforced from M0 onward

1. Workflows, concepts, and high-level feature ideas may be specified from
   READMEs, public documentation, and screenshots. Implementation is written
   fresh from `docs/Mendicant-PRD.md` and Mendicant's existing AGPLv3 codebase.
2. No external reference source files, SQL DDL, schema SQL strings, prompts,
   tests, translations, or UI components are vendored, copied, or ported.
3. `AGENTS.md` and `CONTRIBUTING.md` bind contributors and coding agents to this
   rule. New code review includes provenance review.
4. Mendicant's authorization and scope boundaries are original design: SQL
   engagement scope and policy gates plus (from M2) Docker network and MITM
   proxy enforcement. Mendicant does not adopt external reference projects'
   restrictive end-user license terms; Mendicant is AGPL-3.0-only while
   requiring operators to have authorization for any testing they run.

## M0 verification evidence

- Only public README material and public repository root listings were read
  for M0 (to confirm stack, lineage, and license/use-restriction wording).
  No external reference source files were fetched into Mendicant's repository
  or opened to write M0 code, migrations, models, or prompts.
- Repository brand and namespace scan: zero legacy brand strings anywhere in the
  repository and PRD; zero imports of `textual`, `mendicant.tui`, or
  `mendicant.config.storage` in `mendicant/` Python code.
- Database coupling scan: zero `asyncpg`, `pgserver`, `psycopg`, `postgresql`,
  `JSONB`, or `FOR UPDATE SKIP LOCKED` strings in `mendicant/db/`,
  `mendicant/alembic/`, `mendicant/api/`, `pyproject.toml`, or either lockfile.
- Frontend runtime dependencies are all permissively licensed (MIT, Apache-2.0,
  ISC; exact versions and SPDX identifiers in `NOTICE.md` and
  `web/package-lock.json`). Python dependency license inventory runs in
  `scripts/ci_local.sh` on every fast-tier run.

## M4 clean-room and license audit record (PRD rev 1.5.0)

Audit tooling added in M4 (reproducible, run in CI `supply-chain-hardening` job):
`scripts/cleanroom_audit.py`, `scripts/release/sbom.py`, and
`scripts/generate_third_party_notices.py`. Latest machine output is saved at
`docs/mendicant/cleanroom-audit-m4.json`.

Observed audit results in the build environment:
- Reference-name and legacy-brand string scan across all scanned files:
  **0** occurrences anywhere, with no allowlisted exceptions. Unexpected
  reference-mention files: **0**.
- Forbidden `import`/`from` statements referencing external reference projects
  in `mendicant/` or `web/src/`: **0**. Legacy brand strings in code: **0**.
- `THIRD_PARTY_NOTICES.md` generated at repo root from `requirements.lock` runtime
  pins (63 runtime packages) and `web/package-lock.json` production packages
  (140 unique name@version entries); `--check` drift verification passes.
- CycloneDX 1.5 SBOM generator (`scripts/release/sbom.py`) emits
  `sbom-python.cdx.json` and `sbom-web.cdx.json` (generated into `dist/` by
  `release.yml` at build time). Both lockfile-based so SBOMs do not drift with a
  developer's locally installed dev extras.
- License review boundary (honest, not overstated): runtime dependency trees are
  permissive-licensed EXCEPT one reviewed allowlist item, **`svglib`
  (`LGPL-3.0-or-later`)**, a transitive dependency of `xhtml2pdf` used for PDF
  rendering. `svglib` was reviewed in M0 (`docs/mendicant/supply-chain.md` and
  `docs/mendicant/supply-chain-allowlist.json`): it is consumed as an unmodified
  Python library with its license text shipped in the package. Unreviewed
  copyleft in Python runtime closure: **0**; unreviewed copyleft in production
  npm closure: **0**. Do not claim a 100% MIT-only dependency tree while
  `xhtml2pdf` -> `svglib` is present. If strict zero-LGPL redistribution is
  desired before `v1.0.0`, replacing `xhtml2pdf` (and therefore `svglib`) with a
  permissive PDF renderer is the tracked follow-up (see PRD 16.5). Mendicant
  itself is AGPL-3.0-only; copying no external reference code, schema DDL,
  prompts, tests, or UI remains a hard rule.

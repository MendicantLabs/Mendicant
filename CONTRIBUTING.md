# Contributing to Mendicant

Mendicant is an original, AGPLv3-licensed security assessment platform. By
contributing, you certify your code is original or comes from a permissively
licensed source (MIT, BSD, Apache-2.0, ISC) compatible with AGPL-3.0, and
that you have read `AGENTS.md`.

## Non-negotiable clean-room policy

Do not copy or port code, SQL DDL, prompts, or UI components from external
reference projects licensed under AGPL-3.0 or custom-restricted terms. Product
workflows and concepts may be specified from public documentation; implementation
must be written fresh from `docs/Mendicant-PRD.md`.

## Local checks

Python 3.12 or 3.13 and Node 20+ are required for M0 development.

1. `python -m pip install --require-hashes -r requirements-dev.lock` then `python -m pip install --no-deps -e .` (or `pip install -e '.[dev]'` for unpinned development).
2. `cd web && npm ci && npm run lint && npm run typecheck && npm run build && cd ..`.
3. `./scripts/ci_local.sh` (fails on any test failure or skip).

Commits should be small, scoped to one milestone, and include migration and
regression tests for any schema or lifecycle change.

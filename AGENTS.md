# Mendicant contributor and coding-agent rules

## Clean-room and licensing boundary (hard rule)

Mendicant is licensed under AGPL-3.0 (see `LICENSE`). External reference
products in its upstream product family are AGPL-3.0 and may add restrictive
usage terms on top; regardless of license compatibility, Mendicant's
clean-room rule forbids copying their source. Public documentation and
screenshots are useful for understanding *product concepts* only.

- NEVER copy source code, SQL DDL, schema SQL strings, prompt strings, tests,
  translations, or UI component source from external reference projects.
- NEVER vendor files from external reference projects into this repository.
- Write original Python, TypeScript, SQLAlchemy models, Alembic migrations, and
  prompt text from the specifications in `docs/Mendicant-PRD.md` and Mendicant's
  own AGPLv3 codebase. Keep `LICENSE` and `NOTICE.md` attributions intact.
- Permissive third-party libraries (React, Tailwind, shadcn/ui primitives,
  `@xyflow/react`) are allowed under their own licenses with attribution.

## Database and runtime invariants

- SQLite is the ONLY database engine. SQLAlchemy 2.x async via `aiosqlite` (WAL).
  No PostgreSQL, asyncpg, pgserver, psycopg, JSONB, or `FOR UPDATE SKIP LOCKED`.
- Short transactions only: never `await` LLM calls or external tool/network
  calls inside an open SQL transaction. One `AsyncSession` per operation/coroutine.
- Single Uvicorn process (`workers=1`). Alembic owns schema changes; run
  `render_as_batch=True` and exclude FTS5 virtual/shadow tables from drift checks.
- Keep `0001_sqlite_baseline` frozen: never point an old migration at live
  `Base.metadata.create_all` after models evolve.

## Testing and CI

- Zero skipped tests: skipped tests fail `scripts/ci_local.sh` and CI.
- Fast tier: `./scripts/ci_local.sh` (backend unit/schema/CLI tests + supply-chain
  gate + frontend lint/typecheck/test/build). Docker E2E layers are explicitly
  labeled NOT RUN in fast tier and belong to `--full` in later milestones.
- Shell scripts use LF endings (`.gitattributes` enforces `*.sh text eol=lf`).

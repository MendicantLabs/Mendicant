# Beta release validation record

## Method

`scripts/validate_beta.py` validates a clean commit. Unless `--skip-build` or `--allow-dirty` is supplied, it refuses a dirty worktree. It builds the tracked commit with `git archive HEAD` (so ignored local files such as a development `.env` or `web/dist` do not alter the result), builds an sdist and wheel from that archive, installs the wheel into a clean Python environment with `--no-deps --no-index` against available offline wheel/cache dependencies, and runs CLI smoke checks against the installed distribution. It then runs the focused Phase 7.1, 7.2, 7.3, and Phase 8 acceptance suites from the archived source tree. JUnit XML is parsed and fails validation if any test is skipped, failed, errored, or unexpectedly collected as zero.

The four smoke checks are:
- package import plus top-level `mendicant --help`;
- `mendicant --version`;
- `mendicant serve --help`;
- `mendicant admin --help` (which must also show `rotate-kek` and `export-secrets`).

It does not create a git tag. It is separate from `scripts/release/release.py`, which creates a tag before building and is not run for milestone candidate packages.

## Supported platforms

- Python `>=3.12` (project requirement).
- SQLite only. Alembic head is `0010_execution_readiness`; `0001_sqlite_baseline` is frozen.
- The local M6 run environment is Linux (sandbox container OS). Results for macOS or a different Python minor version are not claimed here unless run separately.

## Latest M6 observed results

Clean build validation was run on committed tree `6d63005b7d444848c3e0684a355c7a9aaa8aa3f3` with:

```sh
MENDICANT_PYTHON=/tmp/mendicant-live-venv/bin/python \
  /tmp/mendicant-live-venv/bin/python scripts/validate_beta.py
```

Observed result: **PASS**.

- Reproducible build from `git archive HEAD`: built `mendicant-0.2.0a1-py3-none-any.whl`.
- Isolated clean install: passed.
- Clean-install smoke (`import mendicant` and top-level help, `--version`, `serve --help`, `admin --help`): passed.
- Independent acceptance suites from the archived commit:
  - `tests/test_phase7_1.py` (evidence integrity): **8 passed**, 0 failed, 0 errors, 0 skipped.
  - `tests/test_phase7_2.py` (authorization boundary): **6 passed**, 0 failed, 0 errors, 0 skipped.
  - `tests/test_phase7_3.py` (lifecycle integrity): **4 passed**, 0 failed, 0 errors, 0 skipped.
  - `tests/test_phase8.py` (diagnostics): **3 passed**, 0 failed, 0 errors, 0 skipped.
  - Total: **21 passed**, **0 skipped**.
- The only commits after this clean build are documentation and release metadata updates. The final package commit is re-run through the full `validate_beta.py` script before packaging; the package `RELEASE_INFO.json` records that final commit SHA.

No git tag was created. Docker L4, deployment smoke, and running image digests remain **NOT RUN** here and are reported separately in `docs/mendicant/compatibility-m6.md`.

## Earlier milestone records

Historical PostgreSQL and pre-Live M2 results are intentionally superseded rather than presented as current M6 evidence. L4 Docker tests and running image digests are not part of `validate_beta.py` and must be reported separately from a Docker-capable host.

# Verified dead-code audit review and cleanup

## Scope and baseline

This cleanup was performed against the current source tree from
`mendicant-code-https-proxy.tar.gz` (M6-R1 plus local interface, remote sign-in,
and Caddy HTTPS work), **not** the `/home/agent/Mendicant-M6-R1-verify/fixtest`
path named in `DEAD-CODE-AUDIT.md`.

`DEAD-CODE-AUDIT.md` is retained with a warning banner as the original input. This
document is the verified disposition. Point-in-time documents under
`docs/development/` remain historical records and may mention removed files by
name. Active setup, configuration, interface, and PRD current-behavior notes were
updated.

## Method

- AST import closure including package `__init__.py` side effects.
- Repository-wide identifier and string searches across Python, TypeScript,
  tests, scripts, config, OpenAPI, and docs.
- Checks for FastAPI dependencies, decorators, Pydantic validators, dynamic
  `importlib.import_module` strings, `__all__` exports, CLI entry points, and
  OpenAPI/schema references.
- Live test runs rather than deleting test coverage based on grep alone.
- Backend and frontend type, lint, build, and test gates. Docker L4 was not run
  because Docker is unavailable in this environment.

## What was removed


### 25 retired legacy fleet modules under `mendicant/agents/`

`approval_form.py`, `bindings.py`, `bootstrap.py`, `commands.py`, `context.py`,
`decomposer.py`, `events.py`, `factory.py`, `fleet.py`, `inspection.py`, `llm.py`,
`mcp_process.py`, `metrics.py`, `planner.py`, `report.py`, `root.py`, `runtime.py`,
`runtime_fleet.py`, `skill_governance.py`, `skill_manager.py`, `spec.py`, `status.py`,
`steering.py`, `usage.py`, and `worker.py` (all under `mendicant/agents/`).

### 8 other retired backend modules

- `mendicant/db/registry.py`: only imported by retired `agents/factory.py`. Database models and tables are unchanged.
- `mendicant/inference/bridge.py`: only used by retired `agents/llm.py` to bridge legacy callers into adapters.
- `mendicant/db/usage.py`: zero importers. Its second helper existed only for `usage_hook_factory`.
- `mendicant/api/schemas/workspace.py`: zero importers; its only schema class was not referenced by routers or OpenAPI.
- `mendicant/services/single_instance.py`: zero importers. Live per-database single-instance protection uses `DatabaseLock` in `api/lifecycle.py` and `api/runner.py`. The old module locked a per-user path and could terminate unrelated processes, so it was retired rather than wired in.
- `mendicant/services/docker_installer.py`: zero importers. Docker is intentionally a Compose prerequisite; live installation does not run package-manager or sudo commands from the app.
- `mendicant/workspace/intel.py`: zero importers and zero external callers for its functions. This was a 933-line unwired Session Intel backend, not the live report-intel functions in `assessment_report.py`.
- `mendicant/events/coalesce.py`: never instantiated by production code. Its sole consumer was one unit test. Only that narrow test was removed; the other three tests in `tests/test_sse_outbox_m1.py` remain.

### 5 deleted frontend files and one dependency

- `web/src/components/oversight/index.ts`: orphan barrel with zero importers.
- `web/src/i18n/en.ts` (and empty `src/i18n/`): unwired i18n catalog with zero importers.
- `web/src/labels.ts`: imported only by the dead i18n file and its own test.
- `web/src/labels.test.ts`: tested only the dead label dictionary and dead severity helper.
- `web/src/lib/severity.ts`: test-only module. Live UI uses `SeverityBadge` in `components/ui/common.tsx`.
- `@testing-library/user-event` removed from `web/package.json` and `package-lock.json`. Zero test/script imports.

### Backend symbols removed from retained modules

- Unused constants: `CHAT_DEFAULT_MAX_TOOL_CALLS`, `ACTIVE_TASK_STATUSES`,
  `DEFAULT_NANO_CPUS`, `CA_PUBLIC_CERT_PATH`, and `EXECUTION_BACKENDS`.
- Properties/attributes with zero readers: `AdapterProfile.api_key_clean` and
  `LocalProcessExecutor.dev_only` (execution gating uses `allow_local`).
- Unused dependencies and context managers: `get_current_user`, `db_tx`,
  `read_session`, and `_backup_dir_for`. Live auth is `SecurityMiddleware`; live
  transactions use `run_write_tx`/`run_read_tx`.
- Unused database/queue helpers: `anchor_exploration_node`, `requeue_as_new`,
  `provider_type_for_legacy_row`, and `get_engagement` in `agents/evidence.py`.
- Unused security helpers and cascading class: `http_client_no_redirect_kwargs`,
  `safe_extract_zip`, `validate_zip_member_infos`, and `UnsafeArchiveError`.
  Live URL validation `validate_outbound_url` and `UnsafeURLError` remain.
- Unwired SearXNG setup/stop functions and orphaned helpers: `setup_local_searxng`,
  `stop_local_searxng`, `_ensure_image`, `_write_container_settings`, `_runtime`,
  `_port_available`, and `_image_available`. Live `ensure_local_searxng_running`
  remains.
- Unused GUI helpers and orphaned helpers in armory: `open_install_terminal`,
  `open_text_editor_terminal`, `_terminal_command`, and `_find_terminal`.
- Other zero-reference helpers: `redact_history`, `report_model_context`,
  `open_assessment_pdf`, `_base_models_url`, and `armory_executable_and_prefix`.
- Incompatible legacy custom-MCP validation pair `validate_custom_tool_definition`
  and `validate_custom_tool_definitions`. Their schema (`id/command/parameters`)
  does not match live custom tools. Real validation remains in
  `CustomMCPAdapter.register` and HTTP custom-tool CRUD `_validate_custom_tool`.
- Six unused Pydantic schema classes absent from code, tests, and OpenAPI:
  `AssetImportBody`, `MCPServerIn`, `CustomToolIn`, `CustomToolTestIn`,
  `SystemVersionResponse`, and `WorkspaceUploadResult` (the last file was deleted).

### Frontend symbols removed or made internal

- Removed `fmtDuration`, `truncateMiddle`, `ApproveBody`, `RejectBody`, and
  `ApiRoutePath`. The now-unused `SchemaBody` alias and `components` type import
  were removed with the two aliases to satisfy `noUnusedLocals`.
- Removed unused default exports from `AssessmentGraphPanel` and
  `OversightWorkspace`. Named imports remain unchanged.
- Removed genuinely unused `CardFooter` from `components/ui/card.tsx`. The audit
  incorrectly called it in-module-used.
- Removed unnecessary `export` keywords, without deleting definitions, for
  verified in-module-only types, interfaces, functions, and components in
  `api/client.ts`, `api/types.ts`, `ui/badge.tsx`, `ui/button.tsx`, `lib/graph.ts`,
  `FindingsPage.tsx`, `TrafficPage.tsx`, `lib/approvals.ts`, `Toaster.tsx`, and
  `AssessmentContext.tsx`.
- Six oversight type declarations were only **un-exported**, not deleted:
  `ConversationMode`, `OversightAssessment`, `OversightBlocker`,
  `OversightRuntime`, `OversightApprovalRecord`, and `MessageProvenance`.

## Legacy fleet retirement boundary

The audit claimed direct-import nonreachability, but `mendicant/agents/__init__.py`
eagerly imported the fleet barrel. Importing live `agents.scope` or `agents.admin`
therefore loaded the fleet anyway.

Before deleting the 25 fleet modules, `agents/__init__.py` was reduced to exports
for `hitl` and `scope` only. The retired dependency helpers `db/registry.py` and
`inference/bridge.py` had no remaining callers.

**Deliberately kept from `mendicant/agents/`:** `admin.py`, `config.py`,
`correlation.py`, `diagnostics.py`, `evidence.py`, `hitl.py`, `policy.py`,
`redaction.py`, `scope.py`, and `__init__.py` (minimal barrel).

Other deliberate keeps:

- `providers/pool.py` and `providers/usage.py`: `agents/config.py` still imports
  `LLMProfileSpec` from `providers/pool.py`. The `LLMProfilePool` unit test now
  calls live inference adapters directly instead of the deleted fleet bridge.
- `db/intent_queue.py`: still used by the maintained `scripts/benchmark_m4.py`
  and `tests/test_sqlite_two_graphs.py` concurrency test. The benchmark was not
  deleted.
- `providers/client.py`, `providers/claude_code.py`, `providers/codex_cli.py`, and
  `providers/google_cloud.py`: these four form a documented legacy provider/CLI
  backend capability in `docs/INFERENCE_PROTOCOLS.md`. They are unwired in current
  production paths but were left intact as an explicit capability-retirement
  decision rather than mixed into safe mechanical cleanup.

## Test changes (narrow and accounted for)

- `tests/test_sse_outbox_m1.py`: removed only the `EventCoalescer` import and its
  one test. Outbox rollback and both real SSE tests remain.
- `tests/test_packaging_and_cli.py`: removed one test that built the retired
  `build_runtime`/`ConsoleContext` and removed the obsolete `context.py` file
  assertion. Replaced the other `build_runtime` test with live `ConfigManager`
  and `EngagementScope` validation assertions. All other CLI and packaging tests
  remain.
- `tests/test_phase7_3.py`: removed only the test that constructed retired
  `WorkerAgent`/`ToolCall`. The other three lifecycle/approval tests remain.
- `tests/test_inference_api_and_pools.py`: replaced only the secondary-pool
  test's `agents.llm` and `inference.bridge` transport calls with direct calls to
  live `get_adapter` implementations. Pool priority, protocol normalization,
  token usage accounting, and rolling-window ceiling assertions remain.
- `web/src/labels.test.ts`: deleted with the test-only label and severity modules
  it tested (3 Vitest cases removed).

No tests were marked skipped, and no live production behavior tests were removed.

## Audit claims proven wrong and left unapplied

1. **False nonexistent test filename:** the audit names
   `tests/test_events_coalesce_m5.py`, which does not exist. The real file is
   `tests/test_sse_outbox_m1.py`, and it contains other valuable live tests that
   were preserved.
2. **False "test-only" production code (all kept and live):**
   - `ApprovalService` is instantiated by `get_approval_service` and used by
     approval routes, engine/manager, and `ToolGate`.
   - `__main__._run_serve`, `_split_admin_argv`, and `_fixture_db_url` run in live
     CLI paths.
   - `parse_planner_output` and `extract_explicit_targets` run in `Planner.wake`;
     the latter enforces explicit-target scope rejection.
   - `_clean_headers` runs on every internal traffic batch item.
   - `get_task_manager` and `serialize_task` run in live task endpoints and list
     serialization.
3. **Other compatibility and isolation code kept:**
   - `complete_openai` and `complete_anthropic` are documented compatibility
     wrappers with their own passing regression file.
   - The four legacy query helpers in `db/graph.py` are tested/documented
     compatibility wrappers (`asset_coverage`, `link_nodes`, `lineage_subgraph`,
     `asset_subgraph`).
   - `open_engagement` in `agents/evidence.py` is retained for ORM test fixtures.
   - `unregister_secret_value` and `clear_registered_secrets` are retained for
     redaction lifecycle and cross-test isolation.
4. **Oversight type definitions were not dead:** the four types named in Section A
   are used by live `OversightAgent`, `OversightConversation`, and
   `OversightSnapshot` interfaces. Only their unnecessary exports were removed.
   `MessageProvenance` fields are rendered by `ConversationDrawer.tsx`.
5. **Documented `category_safety_class` kept:** although it has no in-repo reader,
   both PRD and M1 interface contract specify the alias. It remains for
   compatibility.
6. **Write-only flags are not broken enforcement (all kept untouched):**
   - `_global_emergency_stop` is only a cache mirror. Authoritative admission uses
     SQLite `global_emergency_stop` and `policy_center.emergency_stop`. Reading the
     in-memory cache for enforcement would be less safe after restart.
   - `emergency_actor` and per-task/global audit records preserve actor details;
     audit events and audit-log rows already write `actor` explicitly.
   - `_injected_policy` and `_injected_approvals` are redundant mirror attributes;
     `ToolGate` uses `self._policy` and `self._approvals` and honors injections.
   - `_stopping` is not needed for current proxy shutdown ordering.
   - `require_model` is not ignored in effect: discovery intentionally allows no
     model, connection/capability probes return structured model-required errors,
     and adapters validate model presence before inference.
   - `emergency_halt` uses `actor`; both callers pass constant `reason` and write
     explicit status reasons and audit rows separately.
   - Unused `spec` in `build_armory_argv` drops no tool-specific fixed arguments;
     executable selection happens separately.
   - `shell` parameters stay ignored on purpose. Both executors construct argv
     arrays without a shell. Honoring `shell=True` would weaken injection safety.
   - `unrecognized_blocks` is an internal counter used by a test. Exposing it in
     proxy status would be an API addition, so it was left out of dead-code cleanup.

## Verification results

- Ruff (Python `mendicant`, `tests`, `scripts`, `tests_l4`): **passed**.
- OpenAPI snapshot check: **passed, unchanged**. No `openapi.json` or
  `schema.d.ts` changes were needed.
- Frontend typecheck, OpenAPI sync, ESLint, and production build: **passed**.
- Frontend Vitest: **112 passed in 17 files** (previously 115 in 18; only the 3
  dead-label tests were removed), zero skipped.
- Focused backend tests for fleet/package/pool/SSE/graph changes: **44 passed**.
- Full non-Docker backend `tests/` suite: **534 passed in 406.41s**, exit code 0.
- Full suite zero-skip JUnit check: **passed: 534 tests, 0 failures, 0 errors, 0 skipped**.
- Docker L4 and live Docker stack tests: **NOT RUN** (Docker daemon unavailable).
- Chromium browser E2E (setup plus Chromium gates/Live): **19 passed**, zero skipped or flaky.
- Cleanroom audit and clean wheel build/install: **passed** on 543 tracked files (no forbidden reference imports or unreviewed copyleft).
- Clean `validate_beta.py` run from a committed git tree (`git archive HEAD`): **PASS**.
  Clean sdist/wheel build, isolated wheel install, all four CLI smoke checks, and
  acceptance suites passed with zero skipped: evidence integrity **8**, authorization
  boundary **6**, lifecycle integrity **3**, diagnostics **3** (20 acceptance tests total).
  The lifecycle count is 3 because the one retired `WorkerAgent` test was removed.
- Independent review of backend removals found zero live production importers or callers
  of the deleted modules and symbols. Review notes on docs consistency were addressed.

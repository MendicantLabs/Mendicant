> **Status: historical input, verified and superseded by `DEAD-CODE-CLEANUP.md`.**
> Do not use this file as a deletion script. It was written against a different
> `fixtest` tree and contains wrong paths, a nonexistent test filename, missed
> package `__init__.py` side effects, and false "test-only" classifications for
> live production functions. Verified removals and retained items are recorded in
> `DEAD-CODE-CLEANUP.md`.

DEAD-CODE AUDIT — Mendicant
Date: 2026-12-31 | Repo audited: /home/agent/Mendicant-M6-R1-verify/fixtest/Mendicant
Mode: REPORT ONLY — no source, test, config, or lock file was modified.

TL;DR
- Zero unused imports/locals in Python (ruff F clean) and zero in TS (tsc/eslint clean).
- ~35 frontend items dead or over-exported; 1 truly unused devDep (user-event).
- ~30 backend symbols provably dead (constants, helpers, orphan modules, dead schema classes).
- BIGGEST FINDING: two full orchestration stacks exist. engine/ is the live one; the
  agents/ "fleet" stack (~20 modules + 7 exclusive deps) is dead in prod, kept alive only
  by 3 test files + 1 benchmark. Retire-or-document decision needed.
- A handful of "write-only" state vars and dropped parameters suggest un-wired features
  (emergency-stop flag, injected policy/approvals, proxy stop flag) — investigate, don't delete.

Top 3 actions
1. Decide the agents/ legacy-stack retirement (biggest cleanup; ~27 modules + tests).
2. Delete the HIGH-confidence frontend dead exports + orphan barrel/i18n files (safe now).
3. Investigate the write-only state vars (_global_emergency_stop, _injected_approvals,
   _stopping) — they look like un-wired features, not safe deletes.

SCOPE
- Source only. Excluded: tests/, tests_l4/, web/tests/, playwright configs, mocks,
  fixtures, dist/, node_modules/, generated files (web/src/api/schema.d.ts),
  build output, alembic/versions (loaded by path at runtime).
- "This codebase" taken as the Mendicant fixtest repo (the one under active work).
  Correct me if a different tree was meant.

METHOD / TOOLING
- tsc --noEmit --noUnusedLocals --noUnusedParameters  -> clean
- eslint (js+ts recommended + react-hooks, repo config)          -> clean
- ruff (project config E4/E7/E9/F)                               -> clean
- ruff --select F,ARG                                            -> 58 findings, ALL ARG
  (unused parameters); zero F-family (no unused imports/locals).
- vulture (min-confidence 60), knip, ts-prune, depcheck          -> candidates
- custom AST scan (string-aware, config-text-aware, prod/test split) -> candidates
- EVERY candidate then grep-verified repo-wide incl. string literals,
  dynamic dispatch, route tables, decorator registration, shell/CI wiring.

CONFIDENCE LEGEND
- HIGH = provably unreferenced (repo-wide grep across all import forms + string/dynamic
  dispatch checked; tool-confirmed).
- MED  = likely dead; needs human check (test-only, cluster-dependent, or a
  dynamic-dispatch/decorator edge case).

FALSE-POSITIVE CLASSES EXCLUDED (verified live — do NOT "clean up")
- ~160 FastAPI endpoint functions: zero Python references because they are registered
  via @router.* decorators (HTTP is the caller). Spot-confirmed (approvals.py, tasks.py).
- In-module dispatch: traffic/parsers.py parse_nmap_xml/parse_burp_xml/parse_nuclei_jsonl
  (called by parse_content:356-360); evidence/service.py create_evidence_record (string
  catalog :43); policy_gate.py extract_targets_extended (:456); maintenance.py
  passive_checkpoint_sync/parse_backup_hhmm (:151/:246); security/middleware.py
  PUBLIC_PATHS/CONTENT_SECURITY_POLICY (:370/:173); proxy/service.py
  ProxyRuntime/MendicantMitmAddon/create_control_app/create_health_app (used by
  main_async, launched via `python -m mendicant.proxy.service` per docker-compose.yml:56).
- Tooling blind spots: web/public/sw.js (registered at main.tsx:29-31 under PROD — knip
  can't trace string registration); scripts/lighthouse-a11y.mjs (run by
  scripts/ci_local.sh:191 — knip can't trace shell); lighthouse + chrome-launcher devDeps
  (imported by the a11y script :9-10); autoprefixer/postcss (postcss.config.js pipeline);
  vite/vitest config default exports (entry convention).

================================================================================
A. FRONTEND — DEFINITELY DEAD (HIGH)  [safe to delete now]
================================================================================
web/src/components/oversight/index.ts            orphan barrel file
  ev: knip "unused files"; zero importers (all consumers import './OversightWorkspace'
      / './types' directly).                              action: delete
web/src/i18n/en.ts (whole src/i18n/ catalog)     unwired i18n
  ev: knip "unused files"; zero importers of 'en'/MessageCatalog in src+tests; nothing
      calls i18n.                                        action: delete (or wire i18n)
web/src/lib/format.ts:32  fmtDuration            dead export
  ev: knip unused exports; zero refs in src+tests.        action: delete
web/src/lib/format.ts:38  truncateMiddle         dead export
  ev: knip; zero refs.                                   action: delete
web/src/lib/types.ts:6    ApproveBody            dead type
  ev: knip; zero refs.                                   action: delete
web/src/lib/types.ts:7    RejectBody             dead type
  ev: knip; zero refs.                                   action: delete
web/src/lib/client.ts:3   ApiRoutePath           dead type
  ev: knip; zero refs.                                   action: delete
web/src/components/graph/AssessmentGraphPanel.tsx:1132  default export
  ev: knip "duplicate exports" + ts-prune; ALL importers use the NAMED export; default
      never imported.                                    action: delete default export
web/src/components/oversight/OversightWorkspace.tsx:452  default export
  ev: knip duplicate + ts-prune; importers use named.    action: delete default export
web/src/components/oversight/types.ts:1   ConversationMode    dead type
web/src/components/oversight/types.ts:32  OversightAssessment dead type
web/src/components/oversight/types.ts:43  OversightBlocker    dead type
web/src/components/oversight/types.ts:54  OversightRuntime    dead type
  ev: knip unused types; grep of the whole oversight/ dir (excl. types.ts/index.ts) is
      empty — not used even inside the directory.         action: delete
web/package.json  devDeps "@testing-library/user-event"  unused dependency
  ev: knip + depcheck; zero refs in src/tests/scripts/playwright configs.
                                                          action: remove from devDeps

================================================================================
B. FRONTEND — DEAD EXPORTS NEEDING SIBLING EDITS (MED)
================================================================================
web/src/components/oversight/types.ts:64  OversightApprovalRecord
web/src/components/oversight/types.ts:74  MessageProvenance
  ev: zero external imports, BUT referenced by sibling types within types.ts
      (ts-prune "used in module"). Deleting requires editing those siblings.
                                                          action: investigate, then delete

================================================================================
C. FRONTEND — OVER-EXPORTED (cleanup, NOT dead — in-module use)
================================================================================
Remove the `export` keyword (make internal); low priority:
  client.ts:3 ApiGetPath, client.ts:47 getCookie, client.ts:60 RequestOptions,
  types.ts:9 UserInfo, types.ts:57 ScopeDict, types.ts:107 FindingEvidenceItem,
  types.ts:186 LlmModelInfo, types.ts:202 LlmCapabilityStatus, types.ts:398
  AssessmentRuntimeBrief, card.tsx:52 CardFooter, Button.tsx:16 BadgeProps,
  Button.tsx:17 ButtonProps, graph.ts layoutLayeredIterative/LayoutNode/LayoutEdge,
  FindingsPage.tsx:25 FindingExpandRow, TrafficPage.tsx:57 TrafficDetailDrawer,
  approvals.ts:18 FieldDiff, approvals.ts:35 SchemaField, Toaster.tsx:5 ToastItem,
  severity.ts SeverityLevel/SeverityBadgeVariant, AssessmentContext.tsx:5
  AssessmentSelectionMode.
Out of scope (not flagged): tests/e2e/helpers.ts repoRoot/workDir/readUiCreds (test
infra), vite.config.ts:5 + vitest.config.ts:5 defaults (entry convention), schema.d.ts
generated symbols.

================================================================================
D. BACKEND — DEFINITELY DEAD (HIGH)  [safe to delete now]
================================================================================
Dead constants / properties / flags:
  mendicant/engine/chat.py:45          CHAT_DEFAULT_MAX_TOOL_CALLS  (def only)  delete
  mendicant/sandbox/orchestrator.py:39 ACTIVE_TASK_STATUSES         (def only)  delete
  mendicant/sandbox/policy.py:29       DEFAULT_NANO_CPUS            (def only)  delete
  mendicant/sandbox/policy.py:45       CA_PUBLIC_CERT_PATH          (def only)  delete
  mendicant/inference/registry.py:35   EXECUTION_BACKENDS           (def only)  delete
  mendicant/inference/types.py:39      api_key_clean                MED — single ref
                                       (no attribute access); verify not a pydantic
                                       validator, then delete.
  mendicant/tools/defs.py:106          category_safety_class        MED — same
                                       validator caveat; verify, then delete.
  mendicant/tools/executors.py:126     dev_only = True              dead feature-flag
                                       attribute (declared, never read). delete or wire.
                                       (This is the ONLY dead feature flag found.)
Dead helpers / functions (live prod files):
  mendicant/api/deps.py:22             get_current_user             dead FastAPI
                                       dependency (zero refs, incl. Depends()).
                                       investigate which auth path replaced it, then delete.
  mendicant/api/routers/system.py:347  _backup_dir_for              delete
  mendicant/db/tx.py:168               db_tx                        delete (run_read_tx/
                                       run_write_tx are the live API)
  mendicant/db/tx.py:185               read_session                 delete
  mendicant/db/usage.py:31             usage_hook_factory           delete
  mendicant/db/graph.py:170            anchor_exploration_node      delete (zero callers;
                                       calls anchor_nodes in-module but nothing calls it)
  mendicant/engine/claim.py:322        requeue_as_new               delete (superseded by
                                       requeue_intent_as_new — the name graphs.py:48 imports)
  mendicant/inference/registry.py:58   provider_type_for_legacy_row delete ("legacy row"
                                       migration remnant)
  mendicant/security/ssrf.py:103       http_client_no_redirect_kwargs  delete
  mendicant/security/ssrf.py:140       safe_extract_zip             delete
  mendicant/services/searxng.py        setup_local_searxng,         delete (live path is
                                       stop_local_searxng               ensure_local_searxng_running,
                                       used by search/engines.py:499)
  mendicant/services/redteam_armory.py open_install_terminal,       delete
                                       open_text_editor_terminal
  mendicant/tools/redaction.py:60      redact_history               delete (redact_value/
                                       redact_command are live)
  mendicant/workspace/assessment_report.py:498  report_model_context  delete
  mendicant/workspace/assessment_report.py:1079 open_assessment_pdf   delete
  mendicant/agents/evidence.py:399     get_engagement               delete (zero refs;
                                       open_engagement in same file is test-only)
  mendicant/llm/profiles.py:38         _base_models_url             delete (dead private)
Dead but suspicious (investigate — possibly un-wired features):
  mendicant/services/docker_installer.py:56  install_docker_engine  (installer's install
                                       fn never called — is Docker install un-wired?)
  mendicant/services/single_instance.py:135  acquire_instance_lock  (single-instance lock
                                       never acquired — is the guard un-wired?)
  mendicant/tools/custom_mcp.py:193     validate_custom_tool_definitions
                                       (custom tools registered WITHOUT validation?)
Orphan modules:
  mendicant/events/coalesce.py         EventCoalescer never imported (only SQL
                                       func.coalesce matches). delete (+ its test
                                       tests/test_events_coalesce_m5.py).
  mendicant/workspace/intel.py         zero importers anywhere; parse_nmap_services/
                                       ensure_intel/upsert_*/intel_page/intel_context all
                                       zero-ref. delete OR wire (intel-correlation
                                       feature appears never finished).
Dead API schema classes (dict-body migration remnants):
  mendicant/api/schemas/assets.py:8      AssetImportBody       delete (endpoint takes dict)
  mendicant/api/schemas/mcp_tools.py:10  MCPServerIn           delete
  mendicant/api/schemas/mcp_tools.py:31  CustomToolIn          delete
  mendicant/api/schemas/mcp_tools.py:44  CustomToolTestIn      delete
  mendicant/api/schemas/system.py:28     SystemVersionResponse delete
  mendicant/api/schemas/workspace.py:8   WorkspaceUploadResult delete
  (NOT dead — used in endpoint signatures: SessionCreateBody, SessionPatchBody,
   SteeringConfirmBody, ConversationCreate, MessageCreate.)

================================================================================
E. BACKEND — WRITE-ONLY STATE (MED-HIGH, investigate — set/stored, never read)
================================================================================
  mendicant/engine/manager.py:181     _global_emergency_stop   written at 91/182/1170/1316,
                                         never read. Does emergency stop rely solely on
                                         task cancellation? The flag gates nothing.
  mendicant/engine/policy_center.py:32 emergency_actor         assigned in init/set/reset
                                         (36/40), never read. Emergency audit actor lost?
  mendicant/proxy/service.py:302      _stopping                set at 302/611, never read.
                                         Stop flag set but nothing checks it?
  mendicant/proxy/service.py:169,300  unrecognized_blocks      incremented/reset, never
                                         read in prod (a test reads it). Metric never
                                         reported?
  mendicant/tools/gate.py:216-217     _injected_policy,        assigned in __init__, never
                                      _injected_approvals      read. The gate ignores the
                                         injected policy/approval service?
  NOTE: these look like un-wired features or readers removed in a refactor. Do NOT
  delete blindly — confirm the intended behavior first.

================================================================================
F. BACKEND — VESTIGIAL / DROPPED PARAMETERS
================================================================================
  mendicant/db/base.py:117-118  make_engine(pool_min_size, pool_max_size)
     ignored, BUT docstring (:122-124) documents it as an intentional SQLite NullPool
     compat shim. Callers passing values: bootstrap.py:142 (cluster), admin.py:37/105/134.
     action: keep (documented) OR remove param + update 4 callers. LOW.
  mendicant/llm/profiles.py:79  resolve_profile_config(require_model)
     body ignores it; 3 callers pass True/False expecting enforcement
     (discover_models:232, test_llm_connection:345, test_model_capabilities:429).
     action: investigate — model-requirement enforcement silently dropped. MED-HIGH.
  mendicant/engine/engine.py:631  emergency_halt(reason, actor)
     body never uses/logs reason; manager.py:923/1175 pass reason.
     action: investigate — halt reason lost (audit gap). MED-HIGH.
  mendicant/tools/armory_argv.py:37  build_armory_argv(spec, args)
     body uses only args; spec dropped (executable resolved separately via
     armory_executable_and_prefix:80). Caller runtime.py:1229 passes spec.
     action: remove spec param + update caller, or keep for symmetry. MED.
  shell param — sandbox/executor.py:58, tools/executors.py:150
     callers pass shell=False (runtime.py:1191/1282); body ignores it; armory_argv.py:40
     documents "execution always uses shell=False". vestigial. remove or keep as doc. MED.
  ruff ARG002 set on live prod files (verify per function before acting):
     policy_gate.py:287 tool_name; quarantine.py:76 block_unreviewed;
     tools/runtime.py:886 cancel_event; runtime.py:425-427 intent_id/session_id/
     tool_execution_id; evidence/service.py actor; llm/pool.py engagement_id;
     api/app.py:176 app.  MED.
  Cluster-file params (ride on the G retirement): agent_host.py:875 provider_tools(mode)
     [caller agents/runtime.py:517]; agents/steering confirm(operator)/
     heuristic_strategy(session); agents/worker.py:47 default_resolver(intent) — a stub
     returning [] used as default (worker.py:67, runtime_fleet.py:118).

================================================================================
G. BACKEND — LEGACY agents/ ORCHESTRATION STACK (the big decision)
================================================================================
Two full orchestration stacks exist. engine/ is LIVE; the agents/ "fleet" stack is DEAD
in prod, kept alive only by 3 test files + 1 benchmark.

LIVE (engine/): engine/engine.py:18-21 wires GoalDecomposer/Planner/Worker (engine
versions); engine/manager.py wires claim/engine/scope_ops + RealToolRuntime; routers
import engine.chat/steering/manager/policy_center.

DEAD CLUSTER (zero prod importers outside agents/ — verified across all import forms
AND symbol forms: FleetRuntime/AgentFactory/build_default_fleet/RootOrchestrator/
WorkerAgent/AgentStatusTracker/CommandProcessor/SkillManager/MCPRegistry/EventBus/
MetricsCollector/ApprovalQueue/ApprovalGate — only engine.steering.SteeringEngine
matches, a different live class):
  bootstrap.py, factory.py, fleet.py, runtime_fleet.py, root.py, commands.py,
  context.py, llm.py, status.py, worker.py, planner.py, decomposer.py, steering.py,
  report.py, skill_manager.py, events.py, metrics.py, mcp_process.py,
  approval_form.py, bindings.py, inspection.py

LIVE EXCEPTIONS within agents/ (KEEP): scope.py (used by engines everywhere),
  evidence.py (routers), hitl.py + policy.py (tools/approvals.py, gate.py),
  correlation.py (providers/pool.py lazy import), redaction.py (security/redaction.py:8
  — the LIVE redaction core!), admin.py (__main__.py:196 CLI), config.py + diagnostics.py
  (admin.py imports ConfigManager + build_diagnostic_bundle/health_snapshot → CLI-wired).

CLUSTER-EXCLUSIVE DEPS (also prod-dead via the cluster):
  providers/pool.py      (only agents/* files import it; live stack uses llm/pool.py —
                          TWO LLMProfilePool implementations exist!)
  db/registry.py         (only agents/factory.py:13)
  db/intent_queue.py     (only agents/ files + tests + benchmark)
  inference/bridge.py    (only agents/llm.py:63/103)
  providers/client.py, providers/claude_code.py, providers/codex_cli.py
                          (only agents/runtime.py + bridge.py)

TEST/BENCHMARK FOOTPRINT (small): tests/test_inference_api_and_pools.py,
  tests/test_packaging_and_cli.py, tests/test_phase7_3.py, scripts/benchmark_m4.py,
  plus agents/__init__.py re-exports.

CAVEAT: providers/claude_code.py + codex_cli.py hold the MENDICANT_OK capability probe —
verify no external probe path before retiring (the llm router does NOT import providers
per grep → likely cluster-only).

VERDICT: HIGH confidence (grep-proven zero prod refs across all forms) — but this is a
RETIREMENT DECISION (~20 modules + 7 exclusive deps + 3 tests + benchmark + re-exports),
not a safe delete. Retire-or-document as "legacy, not wired." Do NOT delete piecemeal.

================================================================================
H. BACKEND — TEST-ONLY (prod-dead but covered by tests; retiring needs test removal)
================================================================================
  llm/protocols.py  complete_openai/complete_anthropic — pre-adapter LLM layer; live
                    stack uses inference/adapters. retire w/ tests or wire. MED.
  db/graph.py       link_nodes/lineage_subgraph/asset_subgraph/asset_coverage — prod
                    imports only the error classes; query layer is test-only. MED.
  tools/approvals.py ApprovalService — zero external refs; gate._injected_approvals is
                    write-only. Live approval flow = HTTP endpoints + direct DB. MED.
  __main__.py       _run_serve/_split_admin_argv/_fixture_db_url — test-only CLI helpers. MED.
  engine/planner.py parse_planner_output/extract_explicit_targets — test-only. MED.
  agents/evidence.py open_engagement — test-only. (rides on evidence.py cleanup)
  security/redaction.py unregister_secret_value/clear_registered_secrets — test-only
                    functions in a live module. MED.
  api/routers/internal.py _clean_headers — test-only header cleaner (suspicious). MED.
  api/routers/tasks.py get_task_manager/serialize_task — test-only accessors. MED.
  agents/bootstrap.py build_runtime, agents/llm.py pool_caller/adapter_usage_caller
                    — cluster (ride on G).

================================================================================
I. DEAD FEATURE FLAGS / ENV
================================================================================
- No dead MENDICANT_* flags: all 29 env vars read by prod Python are wired.
  MENDICANT_TAG is consumed by docker-compose.yml:53 + install.sh + tests_l4/conftest.py
  (deployment-level, not the Python app — NOT dead). MENDICANT_OK is a protocol sentinel
  string (capability probe), not an env flag.
- Only dead feature flag found: tools/executors.py:126 dev_only (see D).
- Docs gap (not dead code): ~35 env vars read by Python are absent from .env.example.

================================================================================
J. VERIFIED CLEAN (nothing found)
================================================================================
- Unused Python imports/locals: ruff project config (E4/E7/E9/F) clean; F,ARG run →
  all 58 findings are ARG (parameters), zero F-family.
- Unused TS imports/locals/params: tsc --noUnusedLocals --noUnusedParameters clean;
  eslint (js+ts recommended + react-hooks) clean.
- Commented-out code blocks: none (only "#" matches are prose; TODO/FIXME scan hit only
  the mktemp XXXX template).
- Frontend dead tabs/routes/API calls: the chat-tab remnants were already removed in the
  earlier TaskDetailPage fix (verified in shipped bundle index-CUl57L7x.js); all pages
  routed via App.tsx (knip found no unused page files); no orphan API client methods
  beyond those listed.
- Backend routers: all 21 router modules registered via include_router (ls vs
  include_router cross-check) — no orphan routers; retests.py included.
- alembic/versions: excluded by design (loaded by path at runtime).

================================================================================
PRIORITIZED LIST
================================================================================
SAFE TO DELETE NOW (HIGH, provably unreferenced, no test coupling):
  Frontend: oversight/index.ts; src/i18n/ (en.ts); fmtDuration; truncateMiddle;
    ApproveBody; RejectBody; ApiRoutePath; AssessmentGraphPanel default export;
    OversightWorkspace default export; ConversationMode/OversightAssessment/
    OversightBlocker/OversightRuntime; @testing-library/user-event devDep.
  Backend: CHAT_DEFAULT_MAX_TOOL_CALLS; ACTIVE_TASK_STATUSES; DEFAULT_NANO_CPUS;
    CA_PUBLIC_CERT_PATH; EXECUTION_BACKENDS; get_current_user (after confirming the
    replacement auth path); _backup_dir_for; db_tx; read_session; usage_hook_factory;
    anchor_exploration_node; requeue_as_new; provider_type_for_legacy_row;
    http_client_no_redirect_kwargs; safe_extract_zip; setup_local_searxng;
    stop_local_searxng; open_install_terminal; open_text_editor_terminal; redact_history;
    report_model_context; open_assessment_pdf; get_engagement; _base_models_url; the 6
    dead schema classes (AssetImportBody, MCPServerIn, CustomToolIn, CustomToolTestIn,
    SystemVersionResponse, WorkspaceUploadResult); events/coalesce.py (+ its test);
    executors.py dev_only attribute.

NEEDS A DECISION / INVESTIGATE:
  1. agents/ legacy stack (~20 modules) + 7 exclusive deps (providers/pool.py,
     db/registry.py, db/intent_queue.py, inference/bridge.py, providers/client +
     claude_code + codex_cli) + 3 test files + benchmark — RETIRE OR DOCUMENT. Biggest
     item. Do not delete piecemeal.
  2. Dropped parameters with live callers: resolve_profile_config(require_model),
     emergency_halt(reason), build_armory_argv(spec), shell — fix wiring or remove
     param + callers. (make_engine pool params are a documented compat shim — leave.)
  3. Write-only state: _global_emergency_stop, emergency_actor, _stopping,
     unrecognized_blocks, _injected_policy/_injected_approvals — un-wired features or
     removed readers; investigate before touching.
  4. Un-wired service functions: install_docker_engine, acquire_instance_lock,
     validate_custom_tool_definitions — installer/security features that appear never
     wired; investigate.
  5. workspace/intel.py orphan — delete or finish wiring the intel-correlation feature.
  6. Test-only prod-dead: llm/protocols.py, db/graph.py query layer, ApprovalService,
     internal.py _clean_headers, tasks.py get_task_manager/serialize_task, planner.py
     parse helpers — retire with tests or wire.
  7. Frontend over-exports (~22 symbols) — make internal (cleanup, not urgent).
  8. ~35 undocumented env vars — docs gap.
  9. MED-confidence items needing a decorator check: api_key_clean, category_safety_class
     (pydantic validator?).

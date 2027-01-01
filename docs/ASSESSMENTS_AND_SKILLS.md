# Assessments, Worker Concurrency, and Skill Library

This document describes the single-active assessment, worker concurrency, scoping, and skill-library change set introduced after M4-R4. It builds on M4-R4 and leaves the unified inference architecture (`mendicant/inference/` and `mendicant/llm/pool.py`) and per-profile LLM concurrency controls unchanged.

## 1. Single-active assessment execution

- Multiple assessments can be saved as drafts and switched between freely. "Assessment" maps 1:1 to the `engagements` table (`Engagement` model), exposed at existing `/api/tasks*` routes and `/tasks*` URLs. There is no separate assessment table.
- Only one assessment can be actively executing at a time.
- Start and resume admission (`TaskManager.start_task`, `TaskManager.resume_task`, plus in-transaction checks inside `_cas_start` and `_resume_tx`) is serialized under `TaskManager._lock` and rejects starting or resuming a different assessment while another non-archived assessment is in `starting`, `running`, `pausing`, or `stopping`.
  - `pausing` and `stopping` are included so a new assessment cannot begin while the previous assessment's workers are still draining.
- Idempotent `start` on the already-running assessment (with a live engine) still returns `200` and wakes it.
- Rejection returns HTTP `409` with error code `max_running_tasks_reached` (kept for client compatibility), message naming the blocking assessment and its status, and `details.max_running_tasks = 1`, `details.active_task_id`, and `details.active_assessments`.
- Pausing (reaching `paused`), stopping (`stopped`), or completing (`completed`) an assessment frees the slot so another assessment can be started or resumed.
- Startup and restart recovery are unchanged: interrupted work is marked `interrupted` and never auto-replayed. Existing legacy rows with higher stored concurrency or `AppSetting` `max_running_tasks` values do not relax admission.

### Deprecated `max_running_tasks` setting

- Removed from the System settings UI (the "Assessment execution policy" card explains the fixed policy).
- Kept in `SYSTEM_SETTING_DEFAULTS` and `GET /api/settings/system` for API compatibility, where it always reports the effective limit `1` (even if a legacy database row stores `4`).
- `PUT /api/settings/system` with `max_running_tasks` other than integer `1` returns HTTP `400` (`invalid_setting`) with a deprecation message. Sending `1` is accepted and stored as `1`.

## 2. Worker concurrency (independent of LLM concurrency)

- `Engagement.concurrency` defaults to **4** for newly created assessments, range **1..16**.
- Updated consistently in ORM default and `server_default` (`4`), `TaskCreate.concurrency` default `4`, `TaskEngine` and `TaskManager` fallbacks, migration `0006_assessment_skills` (`server_default` `'4'`), and wizard default.
- All existing stored `concurrency` values (including `3`) are preserved unchanged. Booleans are rejected on create (`TaskCreate` pre-validator).
- Internal worker safety cap (`global_worker_cap`, default 24) remains non-configurable. Only engagements in `starting`, `running`, `pausing`, or `stopping` (active or genuinely draining) contribute worker allocations to the cross-engine check; paused assessments do not consume active worker budget.
- Live scaling reuses `PATCH /api/tasks/{task_id}` with `{"concurrency": N}` (which calls `TaskManager.scale_workers` post-commit on running tasks). Because `PATCH` commits the DB column before runtime scaling and logs-and-continues if runtime scaling fails, the UI always refetches `/api/tasks/{task_id}/overview` and displays the observed `worker_allocation` counts.

### Worker allocation definitions

From `mendicant/engine/allocation.py`:
- `configured`: `Engagement.concurrency`.
- `allocated`: unstopped worker loops in the live engine (excluding workers with set stop events). Falls back to non-stopped persisted `WorkerRuntime` rows only when no live engine exists and the assessment is active/draining.
- `executing`: live workers with status `executing` (or carrying a current intent in a non-idle/non-error/non-stopped state).
- `available_slots`: `max(0, configured - allocated)`.
- Draft assessments always report `elapsed_s = 0` (never derived from creation `started_at`).

## 3. Assessment selection, scoping, and shared assets

- `AssessmentProvider` (`web/src/components/AssessmentContext.tsx`) persists the selected context in `localStorage` key `mendicant_selected_assessment` and is initialized synchronously on load. Default selection is `all`.
- Global selector (`Layout` context bar, `data-testid="global-assessment-selector"`) options:
  - `All assessments` (`all`, default): aggregate read-only context for assessment views.
  - `Standalone (unassigned)` (`standalone`): explicit standalone context.
  - Individual saved assessments: specific assessment context.
- Selecting a context never starts, pauses, resumes, or stops any assessment. Explicit `/tasks/:taskId` URLs take precedence on detail/graph pages; the global selector scopes `/dashboard`, `/findings`, `/assets`, `/traffic`, and `/workspace`.
- Under `All assessments`:
  - `/findings`, `/traffic`, `/dashboard` use existing unfiltered aggregate endpoints (compatible with existing consumers).
  - `/workspace` shows a non-error empty state prompting for an explicit assessment or Standalone selection rather than opening a writable default workspace.
  - Chat lives in the assessment workspace at `/tasks/:taskId?chat=open`. Its **Session scope** selector defaults to **All sessions**, listing task, worker, retest, and standalone sessions across contexts with full message history. **This assessment** narrows the same panel to the current assessment. In the all-sessions view, creating a chat uses an explicit visible "New chat target" selector (defaulting to `Standalone (unassigned)`), never a silent fallback. Viewing Chat never creates a session (`ChatPanel` auto-create-on-view behavior removed).
- Scoped components remount via React `key={contextKey}` and namespace TanStack Query keys by context so selected rows, filters, and chat session IDs reset cleanly on switch.
- API filters:
  - `GET /api/findings?task_id=<id|standalone>` (existing), `GET /api/traffic?task_id=...` (existing), `GET /api/workspace?task_id=...` (existing), `GET /api/chat/sessions?engagement_id=...` (existing `engagement_id` parameter retained; both refer to the same engagement ID). Omitting `engagement_id` lists sessions across all assessments and standalone contexts; `engagement_id=standalone` lists only unassigned sessions.
  - `GET /api/assets?task_id=<id|standalone>` (new optional filter): joins `EngagementAsset` for a specific assessment (returns `EngagementAsset.in_scope` as `in_scope` plus `asset_global_in_scope`), and for `task_id=standalone` returns assets with no `EngagementAsset` membership. Unfiltered responses are unchanged.
  - `PATCH /api/tasks/{task_id}/assets/{asset_id}` (new): body `{"in_scope": bool}` updates only the existing `EngagementAsset` membership row. Never touches global `AssetNode.in_scope` and returns `404` (`engagement_asset_not_found`) instead of creating a membership for an unassociated asset.
  - `GET /api/dashboard/summary?task_id=<id|standalone>` (new optional filter, also accepts `engagement_id` alias): scopes findings, membership assets, tool executions, LLM token/cost usage, token series, and recent activity while preserving all legacy response keys and unfiltered behavior. Adds `scope`, `active_assessment`, and `selected_assessment` blocks additively. Unknown task IDs return 404.

## 4. Dashboard

- The `Active tasks N / M` counter card is removed. In its place is the **Active assessment** panel (`data-testid="active-assessment-panel"`) showing running assessment name, status, configured workers, allocated workers, actively executing workers, available slots, progress percentage, elapsed execution time, and tokens/cost.
- When no assessment is running, it shows a non-error empty state with links to browse or create saved assessments.
- A selected-assessment strip (`data-testid="selected-assessment-strip"`) distinguishes the selected context from the running assessment. Stat cards below show either scoped statistics for the selected assessment/standalone context or clearly labeled aggregate statistics.

## 5. Instructional skill library (Option A)

### Scope and runtime boundary

Instructional skills are operator-managed reference material only in this release:
- Never registered in `ToolCatalog` or `RealToolRuntime`.
- Never injected into planner or worker prompts.
- Importing never executes code, installs dependencies, or grants tool permissions.

### Persistence and migration

- New model `InstructionalSkill` in table `instructional_skills` (introduced by migration `0006_assessment_skills`, down revision `0005_inference_profiles`; current head is `0010_execution_readiness` and `0001` remains frozen). Dedicated table is required because `SkillGovernance` is a metadata-only ledger keyed by tool `name` with no content/description/enabled columns, and `CustomTool` holds executable argv definitions.
- Columns: `id` (UUID PK), `skill_key` (unique slug), `name`, `description`, `content`, `format` (`markdown`/`json`/`yaml`), `origin`, `source_filename`, `version`, `trust`, `enabled`, `created_at`, `updated_at`.

### API endpoints (`/api/skill-library`)

| Method & path | Purpose |
| --- | --- |
| `GET /api/skill-library` | Paginated list with optional `q`, `trust`, `enabled` filters. Returns quarantined and disabled items by default. |
| `POST /api/skill-library` (201) | Manual create (`name`, `description`, `content`, `version`, `skill_key`, `format`). |
| `POST /api/skill-library/import` (201) | Import pasted text/JSON body (`content`, optional `filename`, `format`, `name`, `skill_key`). |
| `POST /api/skill-library/import-file` (201) | Multipart file upload (`file`, optional form fields `format`, `name`, `skill_key`). |
| `GET /api/skill-library/{skill_id}` | View content and metadata. |
| `PATCH /api/skill-library/{skill_id}` | Edit fields, change `trust` (`unreviewed`/`reviewed`/`quarantined` only), or toggle `enabled`. |
| `DELETE /api/skill-library/{skill_id}` | Delete library row. Builtin/custom/MCP tool rows never exist here so return 404. |

### Formats and validation rules

- Formats: Markdown (`.md`, `.markdown`), `SKILL.md` (YAML frontmatter optional), JSON mapping, YAML mapping.
- YAML parsing uses `yaml.safe_load` (`PyYAML` already a dependency). Frontmatter block is bounded to 64 KiB and must be a mapping.
- Max import size **1 MiB** (`413` `skill_too_large`), valid UTF-8 required (`400` `invalid_utf8`).
- JSON/YAML root and frontmatter must be mappings; `name` and non-empty `content` required (frontmatter name falls back to first `# Heading` or non-generic filename stem).
- Duplicate `skill_key` or name returns `409`. Collision with any builtin, custom, or MCP tool name or MCP server name returns `409` (`skill_tool_collision`).
- Imported skills always start with `trust = "unreviewed"` and `enabled = false`. Supplying `trust` in import bodies is rejected (`extra="forbid"`).
- Operator trust changes on library items allow only `unreviewed`, `reviewed`, `quarantined` (`builtin` returns 400).
- Credential detection runs `scan` and `redact_text` from Mendicant's redaction module on raw import text and parsed fields. Detected credentials are rejected with HTTP `400` (`skill_secret_detected`) and a redacted error (only pattern names, never secret values).
- All create, import, update, trust change, and delete operations write `AuditLog` rows containing metadata only (IDs, names, trust/enabled before/after, byte size, content SHA-256), never full content or secrets.

### Custom tool delegation and quarantine visibility

- JSON/YAML objects containing `executable` and `argv_template` (or `kind: "custom_tool"`) are recognized as custom tool definitions and delegated to the shared `create_custom_tool_in_tx` helper in `mcp_tools.py` (the exact `_validate_custom_tool` validator and `CustomTool` persistence/audit path used by `POST /api/custom-tools`). They never become instructional skills or run on import.
- Fixed operator quarantine visibility bug: `GET /api/skills` previously called `RealToolRuntime.list_tool_defs()`, which filters quarantined and blocked-unreviewed tools. `list_tool_defs` now accepts `include_quarantined: bool = False` (agent callers default to filtered behavior unchanged), and operator `/api/skills`, `/api/skills/review`, and `/api/skills/document` pass `include_quarantined=True` so operators always see and can review or restore quarantined/blocked tools.

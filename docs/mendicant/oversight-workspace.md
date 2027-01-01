# Unified assessment oversight workspace

The dashboard provides a single operator workspace for a selected or active assessment. Live opens directly into a central persistent conversation, with the coordinator selected by default or the first available participant when no coordinator exists. Participant navigation stays compact on the left, recorded activity stays in a collapsible and resizable rail on the right, and the message composer remains at the bottom of the conversation. On small screens, the conversation appears first, followed by activity and participant navigation. Opening or creating a conversation changes only the dashboard query string and never starts assessment execution. Start remains a separate explicit lifecycle action. Service health, budgets, worker scaling, sandbox configuration, readiness, approvals, and destructive controls remain available through secondary disclosures.

## Participant channels

Every participant has one durable conversation per assessment, role, and subject:

- **Worker:** lifecycle-aware operator directives. Before Start, guidance is recorded for the logical worker without starting an engine. While running or paused, guidance is queued for the worker's current process incarnation. A paused worker cannot consume it before Resume. Stopped or otherwise unavailable workers use read-only status explanations.
- **Retester:** read-only Q&A grounded in the selected retest, its conclusion, evidence references, and execution history. Messages never reach the executing retester.
- **Report writer:** direct two-way assistant messaging for report drafting and revision. It has no tools and does not publish or modify a report automatically.
- **Coordinator:** direct two-way assistant messaging about assessment-level coordination and recorded state. It has no tools and cannot start, stop, or steer execution.

The configured role model answers read-only channels without tools, execution session IDs, intent IDs, or arbitrary model overrides. Offline worker and retester responses are generated explanations of records, not live agent messages. Model output must be checked against the linked records before an operator relies on it. Worker directives do not bypass scope, approvals, emergency stop, or other execution policy gates.

## Persistence and isolation

Conversation records and delivery states are stored in SQLite. A uniqueness constraint prevents duplicate channels for the same assessment, role, and subject. Every read and write verifies that the conversation and participant belong to the open assessment.

The selected participant is stored in the dashboard URL as `agent=role:subject`. Browser refresh restores that selection. Unsent drafts are stored locally under a key containing the assessment, role, and subject, so drafts do not leak between agents or assessments. Server-stored messages survive browser refresh and application restart. Messages interrupted during generation are marked failed during recovery rather than remaining indefinitely in a processing state.

A logical worker identity is distinct from its process-incarnation UUID. Restarting a stopped worker creates a fresh incarnation. Pause and Resume retain the live worker process and incarnation. Configured pre-Start workers are shown without runtime presence or an incarnation. Retest sessions preserve participant metadata so their original transcripts remain readable while new sends must use the read-only oversight participant route.

## Message provenance and delivery

The interface distinguishes these entry types:

- **Historical record:** a persisted activity, status, evidence, or execution record with its recorded timestamp.
- **Generated status explanation:** a tool-free model answer about offline worker or retester records, with a grounding snapshot timestamp and safe source descriptors.
- **Worker directive:** durable operator guidance with recorded, queued, consumed, answered, failed, or expired state. Recorded and queued do not mean the worker model observed the guidance. Consumed means one current incarnation atomically dequeued it. Expired work is never replayed into a replacement incarnation.
- **Worker directive response:** the worker's persisted answer in the same oversight conversation, linked to the directive and process incarnation.
- **Direct assistant response:** a report writer or coordinator response with its persisted delivery state.

Operator and assistant messages show their applicable delivery state. For report writer, coordinator, and generated status channels, delivered means persisted in the oversight conversation and is not a human read receipt. For worker directives, each state describes the durable execution-delivery path separately. Each worker may have at most 20 unfinished directives, and redacted directive content is limited to 4000 characters. Concurrent sends revalidate routing and queue capacity at the database write boundary. Runtime incarnation transitions and their directive expiry passes commit in the same write transaction, so a send cannot remain targeted to a replaced or stopped incarnation.

Conversation history defaults to the latest 50 messages and accepts cursor-based older pages of up to 200 messages. Older pages are merged chronologically without duplicating the latest page. Model grounding remains bounded to eight previous delivered messages, so loading older history does not expand the model context. The interface refreshes the current participant mode and sends it as an expectation with each message. If lifecycle routing changed while the composer was open, the server rejects the send with `participant_mode_changed` and preserves the draft for review.

## Activity rail and execution inspector

The right activity rail can be collapsed, expanded, and resized between 288 and 560 pixels. Its width and open state are stored locally. It switches between all assessment activity and the selected participant, and searches generated argument-free record descriptions, event kinds, and agent identifiers. Persisted step, event, command, result, and error text is not copied into this view. Results are capped at 200.

Compact activity indicators inside the central conversation, participant activity buttons, and rail entries all open the same inline inspector without leaving chat. The inspector shows safe labeled record details and participant navigation. When an activity record contains a tool execution ID, it fetches the existing `GET /api/tool-executions/{exec_id}` detail and renders it only when its engagement ID matches the open assessment. Redacted inputs, execution and retrieval status, exit codes, timeout and duration, diagnostics, output previews, source outcomes, artifact metadata, and traffic links are presented separately. Output previews pass through registered-secret redaction at the API boundary and render as text. The oversight inspector exposes artifact IDs, hashes, and sizes but does not expose raw artifact or output downloads. There is no general in-flight tool execution API, so completed and blocked records must not be presented as exact live tool state.

Participant activity and response provenance can open the matching worker conversation, finding, approval, retest, or runtime view through existing routes. A scope denial is shown as a policy decision for one request and is not treated as proof that an agent is blocked. A heartbeat is the last persisted contact time, not a guarantee of current liveness.

## Graph evidence

The Graph pane reuses the same assessment-scoped exploration and Asset graph views as assessment detail. Legacy `?tab=graph` navigation remains supported. Goal, intent, fact, finding, and asset events invalidate the matching assessment's cached exploration, Asset graph, and intent-detail queries after a 300 ms debounce, including while no graph panel is mounted. Same-instance refreshes preserve dragged node positions.

Loading, request failure with retry, empty, filtered-empty, truncated, paused, disconnected, and historical states are presented separately. A failed refresh does not replace an already loaded graph with an empty state. Intent inspection links to assessment-authorized assets, findings, evidence and artifacts, traces, and worker activity. Derived facts include provenance and timestamps. Large graph responses retain the existing 2,000-node server cap.

Graph mutations and Re-queue are unavailable for terminal, transitional `stopping` or `pausing`, archived, or explicitly read-only presentations. Re-queue accepts only failed or interrupted intents, and the server revalidates every linked asset's assessment membership and effective `in_scope` state before cloning. Interrupted assessments retain explicit recovery without automatic replay. Historical graph evidence remains readable, and opening oversight does not start or resume execution.

Completed, stopping, pausing, stopped, failed, and archived assessments, plus any assessment with an archive timestamp, use read-only oversight. Opening a participant uses a non-creating conversation lookup. Existing messages remain readable, while conversation creation, worker directives, direct messages, retries, readiness provisioning, lifecycle controls, emergency stop, and approval-decision navigation are unavailable. These restrictions apply to direct API calls as well as the interface, and manager write transactions recheck archive and lifecycle state to close route-to-write races.

## Controls and audit

Pause, resume, stop, and emergency stop use the existing authorized API endpoints. Stop and emergency stop require confirmation. State-version checks remain in effect where supported. If an oversight model response finishes after the assessment becomes read-only, the accepted operator request is closed as failed without persisting an assistant answer, response audit, response event, or conversation timestamp update. If readiness provisioning crosses the same boundary, no readiness audit is written; sandbox cleanup is attempted and reported truthfully as completed, unavailable, or failed, with manual-remediation guidance when needed. Stop also attempts sandbox cleanup when its final lifecycle write is rejected. Oversight approval records contain no arguments and provide no approve button: the operator opens the existing informed approval workflow, reviews exact arguments there, and decides through the existing authorized and audited controls. Existing audit logging records control and approval decisions. Oversight conversation creation, message submission, response generation, and failure are also audited with record identifiers and safe metadata, not message contents or credentials.

These controls apply to the assessment unless an existing approval specifically identifies a worker or intent. Worker directives add operator guidance only. They do not add per-worker network permissions, scope changes, arbitrary tool arguments, or a way to bypass lifecycle and approval controls.

## Security boundaries

The oversight API preserves existing authentication, CSRF, scope, approval, credential, and audit controls. Responses and grounding snapshots exclude credential values, raw tool arguments, secret references, worker instructions, persisted command or result text, risk summaries derived from arguments, and raw error text. Activity descriptions are independently generated from safe record metadata rather than sanitized copies of execution text. User and model text passes through the existing redaction path. Retesters receive only their own retest and finding context, and response provenance is limited to the participant's actual grounding. Assistant Markdown is sanitized by the frontend.

## Installation and migration

The archive contains the full source tree, compiled `web/dist`, Python distributions, installation scripts, Alembic migrations, and checksums. No earlier archive is required.

For a new Docker Compose installation, run `./install.sh`. For an existing installation, preserve `.env`, the Compose project name, and data volumes, then run:

```sh
docker compose up -d --build --no-deps app
```

Migration `0007_oversight_workspace` creates the oversight conversation and message tables and their isolation indexes. The current Alembic head is `0010_execution_readiness`: `0008_draft_start_boundary` clears only draft creation timestamps and makes `started_at` nullable, `0009_participant_routing` adds process-incarnation identity, participant metadata, and durable worker directives with runtime and retest backfills, and `0010_execution_readiness` adds timeout, diagnostics, retrieval, and source-execution provenance. Generic pre-existing chat sessions keep null participant fields and continue to route as `main_agent`; legacy retest sessions receive explicit retester metadata and remain read-only. Migration `0001_sqlite_baseline` remains frozen. Startup verifies integrity and free space and writes an online SQLite backup before applying pending migrations. Production rollback restores the pre-migration snapshot rather than relying on Alembic downgrade.

To verify the included Python distributions:

```sh
(cd dist && sha256sum -c SHA256SUMS.txt)
```

## Development checks

```sh
python3 -m pytest tests/test_oversight_workspace.py tests/test_worker_directives.py tests/test_review_chat.py -q
python3 scripts/export_openapi.py
cd web
npm ci
npm run codegen
npm run typecheck
npm test
npm run lint
npm run build
npx playwright install chromium
npm run test:e2e -- tests/e2e/oversight.spec.ts --project=chromium
```

Provider connectivity and real agent execution still require a configured local deployment. Browser and unit tests use deterministic fixtures and do not contact target systems.

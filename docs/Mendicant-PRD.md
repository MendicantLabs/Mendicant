# Mendicant Product Requirements Document

**Product:** Mendicant (working title, configurable brand name in UI settings)
**Document version:** 1.5.6 (M4-R2 real-Docker L4 `10 passed in 164.91s` and Step 4 smoke 15/15 observed on unmodified `Mendicant-M4-R2.zip` commit `4f72e2298dbb3855cc22a7b83bccc58e50cc7649` on `agent-01`, closing the deferred M3 container verification gap for the R2 image; M4-R3 replaces recursive CTEs with cycle-safe Python BFS after SQLite 3.54.1 planner spin and makes notices metadata deterministic; M4-R3 externally verified on all 7 package gates on `agent-01` (commit `a1d0f7f553ca528fe211a6d6d7f3708ff07feaba`, see R3 external close-out below); M4-R4 packages unified LLM inference architecture (5 HTTP protocols, shared pools, migration 0005, 441 local tests passed, see M4-R4 section below) and M4-R4 external package gates subsequently verified 7/7 on unmodified zip commit `370c72a8dd5c67a8a767e4bb0e02645636d48814` (see M4-R4 external close-out below); M4 GitHub Actions x2 `--full`, full 24h soak, and real non-fixture field run still pending external execution)
**Status:** Milestone 0 complete (2026-12-27); Milestone 1 complete (2026-12-28, see 16.2); Milestone 2 COMPLETE (owner reported all green on unmodified shipped `Mendicant-M2-R4.zip` commit `ba08421240e76bb2d16425ae98386e259c0db294` on 2026-12-28, see 16.3); Milestone 3 CODE COMPLETE and local non-Docker / L5 / L6 / Lighthouse gates observed (see 16.4); Milestone 3 real-Docker L4 / Step 4 container verification gap closed by R2 image run on `agent-01` (`Mendicant-M4-R2.zip` commit `4f72e229...` L4 10/10 and smoke 15/15, see 16.5 R3 subsection; `Mendicant-M3-R1.zip` itself was not separately re-run and release `--full` remains unexecuted); Milestone 4 CODE AND LOCAL HARDENING DELIVERABLES COMPLETE with measured benchmarks (6 PASS / 3 documented deviations on 2-vCPU sandbox for M4-R3) and clean local tests (441 passed on M4-R4 unified inference code, 0 skipped; 426 on M4-R3); M4-R4 external package gates PASSED 7/7 on unmodified zip commit `370c72a...` (L4 10/10, smoke 15/15, L6 12/12, Lighthouse 100 on 7/7, benchmark 5 PASS / 4 documented deviations with invariants held); M4 hard exit gates (GitHub `--full` twice, real 24h soak, non-fixture field assessment) NOT yet met (see 16.5)
**License target:** AGPL-3.0-only (clean-room design and implementation; re-licensed from MIT on 2027-01-01)
**Target release:** v1.0 (self-hosted single-server assessment platform)

> License note (2027-01-01): Mendicant was re-licensed from MIT to
> AGPL-3.0-only. Historical milestone logs and checklists further down this
> document still reference the original MIT license.

---

## 1. Executive summary

Mendicant is an original, AGPLv3-licensed, self-hosted, multi-agent security assessment console that pairs a browser GUI with a persistent SQL engagement database. An operator defines authorized scope and rules of engagement, launches a task, and a coordinated fleet of LLM agents (goal decomposer, planner, worker agents, interactive main agent, report writer, and retest agent) plans and executes tool-driven testing while recording every asset, intent, fact, finding, evidence artifact, HTTP exchange, and operator approval in SQLite.

The product combines two strengths that existing codebases keep separate today:

1. **Operator console experience and structure:** browser-first console served at `http://localhost:8787` with live Server-Sent Events (SSE), task board, interactive dual-graph visualization and coverage, traffic recording proxy, human-in-the-loop approvals, standalone and task chat, retests, and one-command Docker startup.
2. **Stronger safety, provenance, and scope guarantees than the reference tools:** Mendicant keeps and extends its existing programmatic `EngagementScope`, policy revision counter, approval argument digest binding, double-decide protection, `candidate` / `verified` / `retracted` evidence state machine, cross-engagement isolation checks, and usage budgets. Out-of-scope actions are blocked by policy and by container network/proxy boundaries rather than relying on prompt instructions.

Clean-room rule: external reference products are licensed under AGPL-3.0 or custom-restricted terms that may limit real penetration tests even with authorization. Mendicant is itself AGPL-3.0-only licensed (re-licensed from MIT on 2027-01-01); the clean-room rule still forbids copying external reference source regardless of license compatibility. The PRD specifies workflows and concepts only. Implementation must not copy external reference source code, SQL DDL, prompt strings, or UI component source. Repository-level enforcement lives in `AGENTS.md` and `CONTRIBUTING.md`. Only public README and documentation material was consulted to confirm stack and usage terms; no external reference source files were vendored or copied. Third-party permissive UI libraries (React, Tailwind, shadcn/ui under their own licenses, React Flow / `@xyflow/react`) are permitted with attribution and license notices.

---

## 2. Locked product decisions

These decisions were confirmed by the owner and are non-negotiable for v1 architecture.

| Area | Locked decision | Consequences |
|---|---|---|
| Single SQL engine | **SQLite direct WAL** via SQLAlchemy 2.x async (`sqlite+aiosqlite`) | Exactly one SQL engine. No PostgreSQL, `asyncpg`, `pgserver`, or dual-database abstraction. Workers write directly via short transactions. No separate writer queue actor layer. One backend process at a time. |
| Two graphs | **Two graph domains in one SQLite file** (asset graph + exploration graph linked by anchor tables) | Cross-graph joins, anchors, coverage rollups, and atomic lineage+fact writes happen inside one database. |
| Backend language | **Python 3.12+ (tested on 3.12 and 3.13) + FastAPI** | Reuses existing Python models, policy/scope, HITL, evidence, Armory, and provider transport code. Uvicorn runs with exactly one worker process. |
| Primary operating model | **Task fleet plus chat** | Tasks run goal decomposition -> event-driven planner with persistent todolist -> N workers. Per-task main-agent chat and standalone chat are first-class features. |
| Tool execution | **Per-task Docker sandbox containers** | Each active task gets its own sandbox container, workspace volume, and Docker network. Bash and Armory CLI tools run inside sandboxes, never on the backend host OS. |
| v1 extra subsystems | **HTTP MITM traffic capture** and **one-click finding retests** | Recording MITM proxy with CA, Traffic page, agent traffic tools, HAR export, evidence linking, and a dedicated retest agent flow. |
| Auth model | **Single admin account** with loopback default bind | First-run `/setup` protected by a one-time setup token. HttpOnly session cookie auth backed by hashed tokens in SQL, Argon2id password hash, CSRF protection. |
| LLM transport for v1 | **Shared protocol adapter layer supporting `openai_chat`, `openai_responses`, `openai_completions`, `anthropic_messages`, and `ollama_native`** (legacy `openai`/`anthropic` normalized on read) | Covers local Strata/vLLM/Ollama-compatible servers and cloud APIs. Profiles, keys, limits, and role bindings stored encrypted in SQL and managed in GUI. |
| UI language | **English only in v1** | Architecture uses a small label dictionary so i18n can be added later without rewriting views. |
| M2 sandbox base image (locked by owner 2026-12-28) | **Lean Debian/Python image with common recon tools by default**; extra tool images (full Kali toolbox, heavy wordlist bundles) deferred to optional profiles | Smaller attack surface and faster `install.sh` build (supports the < 10 min gate). `Dockerfile.sandbox` uses `debian:bookworm-slim` / `python:3.12-slim-bookworm` pinned by digest plus an explicit package list (`docker/sandbox-packages.txt`) and SHA256-verified Go tool binaries, never `kali-linux-default`. |
| M2 default task network mode (locked by owner 2026-12-28) | **`bridge_egress` is the default** for new tasks (`network_mode='bridge_egress'` in schema and `TaskCreate`); **`proxy_only` remains an explicit per-task opt-in** | Direct sandbox egress with NAT so raw SYN scans and non-proxy-aware tools work. Scope is enforced at the tool policy gate and at the MITM proxy for proxied HTTP, with honest UI labeling ("Policy gate (bash can bypass network scope)", never "hard-contained"). `proxy_only` (`internal=True` bridge, zero-hit canary gate) stays offered at task creation and recommended in the wizard for strict scope or sensitive engagements. |
| M2 MITM CA handling (locked by owner 2026-12-28) | **Mendicant generates its own CA per install on first proxy start**, never a shared CA baked into an image; private key stored `0600` in the `proxy-data` volume owned by UID `10001`, and **only the public CA cert is ever mounted or copied into sandboxes** | CA private key never enters any sandbox container, workspace volume, or `app` container. Public cert is installable on the host/browser via `GET /api/proxy/ca.crt`. Backups include CA keys only on explicit operator opt-in. |
| M2 topology non-goals (locked by owner 2026-12-28) | **Single Docker host only.** No multi-host sandboxes, no Kubernetes, no remote Docker daemons | All sandbox containers, bridges, and volumes are created and reconciled on the local Docker daemon via the single `sandbox-manager` sidecar. |

### Deferred beyond v1 (explicit non-goals)

- Multi-user accounts, teams, and RBAC (single admin account in v1; schema uses `actor` strings so multi-user can be added later).
- Claude Code, Codex CLI, or OpenCode subscription-auth bridges (API keys and local OpenAI-compatible endpoints only in v1).
- Multiple backend server replicas or horizontal server scaling (SQLite direct WAL mandates single writer process).
- Multi-host sandboxes, Kubernetes orchestration, or remote Docker daemons (single Docker host via the local `sandbox-manager` sidecar only; locked for M2 by owner 2026-12-28).
- In-app binary self-updating (container upgrades use image rebuild or pull plus compose recreate, with automatic DB backup before migration).
- ScopeSentry server sync (replaced in v1 by direct file imports: nmap XML, Burp XML, nuclei JSONL, CSV).
- PostgreSQL compatibility or automated in-place migration of legacy Postgres databases.

---

## 3. Goals, success metrics, and personas

### 3.1 Product goals

- **G1. One-command startup:** a user on Kali with Docker installed runs `./install.sh` or `docker compose up -d`, opens `http://127.0.0.1:8787`, completes setup in under 3 minutes, and runs a task against an authorized lab target without installing a database server or Python packages manually.
- **G2. SQL is the system of record:** every engagement state change, graph edge, intent claim, tool execution, full output artifact, HTTP exchange, approval decision, chat message, LLM call summary, and audit event is persisted in SQLite. No engagement-critical state lives only in RAM or loose JSON session files.
- **G3. True multi-agent execution with hard boundaries:** tasks execute real tool calls concurrently inside per-task sandbox containers, obey engagement scope at policy and network layers, and stop at human approval gates according to autonomy mode.
- **G4. Evidence a pentester can defend:** verified findings link to full untruncated output or HTTP traffic, claim digests, reviewer identity, asset anchors, and reproduction context. Exports can be redacted for sharing or unredacted for proof with explicit operator choice.
- **G5. Crash honesty and recoverability:** killing and restarting the backend container never replays external actions automatically, never corrupts committed SQL state, and surfaces interrupted work clearly for operator decision.

### 3.2 Measurable success criteria for v1 exit

- `docker compose up -d` from a clean checkout brings up `app`, `proxy`, and `sandbox-manager` and reaches `/api/ready` = 200 in under 90 seconds on first run (excluding initial Docker image pull).
- Closed-loop Playwright + API E2E against an in-repo local vulnerable target container with a deterministic mock OpenAI tool-calling server completes task creation -> goal decomposition -> intent execution -> HTTP traffic recorded -> candidate finding proposed -> human approval/verification -> verified finding on Findings page -> Markdown/PDF report generated, with zero skipped tests.
- Hard-boundary E2E proves an out-of-scope `bash` `curl` and an out-of-scope HTTP tool call from inside a task sandbox produce **zero** connections to an out-of-scope listener container.
- Concurrency test with 16 simultaneous SQLite-writing worker coroutines issuing realistic multi-row short transactions completes with **0 unrecovered `database is locked` failures** and **0 duplicate intent executions**.
- `docker kill <app>` mid-task followed by `docker compose start app` preserves all committed findings/evidence and marks in-flight running intents `interrupted` with zero automatic external re-executions.

### 3.3 Personas

| Persona | Needs | Typical workflow |
|---|---|---|
| Solo red-team operator (primary) | Run authorized lab boxes, CTF engagements, and client tests with local Strata models on a V100S rig plus cloud fallback models; keep a durable, searchable record of what was tried and proven. | Creates task from scope, runs Guided or Auto mode, approves high-impact cards, steers via chat, verifies findings, exports report and evidence ZIP. |
| Lab / CTF practitioner | Fast target setup, low friction, tool-rich environment, clear flag/fact tracking, retests after attempts fail or fixes are applied. | Imports nmap XML or enters CIDR, runs Auto within CIDR scope, uses cross-worker trace search via agents, retests findings. |
| Client engagement lead | Defensible scope boundaries, rules of engagement windows, audit trail of approvals and scope changes, redacted vs full proof exports. | Sets CIDR/domain allow and deny rules, time window, high-impact approvals on, exports client report plus full evidence archive. |

---

## 4. Functional scope and operating journeys

### 4.1 End-to-end primary journeys

**Journey A: First-run setup (under 3 minutes)**
1. Operator runs `./install.sh`. Script checks Docker and Compose v2, generates `.env` with random `POSTGRES`-free secrets (`MENDICANT_SECRET_KEY`, `MENDICANT_SANDBOX_TOKEN`, initial `MENDICANT_SETUP_TOKEN`), and starts Compose services.
2. Startup prints `http://127.0.0.1:8787` and the one-time setup URL token (or token code) once to stdout.
3. Operator opens `/setup`, enters token and a password (min 12 characters, strength meter). Password is hashed with Argon2id in `admin_users`, setup token hash cleared in `app_settings`.
4. Operator lands on LLM settings wizard: chooses template (`Local OpenAI-compatible / Strata`, `Ollama`, `OpenAI`, `Anthropic`, `OpenRouter`, `Custom OpenAI-compatible`), enters base URL and key (stored encrypted), clicks **Test connection**. Test verifies basic turn and tool calling. Operator sets default planner and worker profiles (can be same profile).
5. Settings check verifies `sandbox` image is present; if not built locally it instructs `docker compose build sandbox` or pulls configured image tag. Dashboard becomes ready.

**Journey B: Run an assessment task**
1. From Tasks -> **New task**, operator fills the 4-step wizard: name/company/objective/RoE, scope (allow CIDRs/domains, deny list, optional port restrictions, optional start/end window), LLM profiles & concurrency & budgets, autonomy mode (`recon`, `guided`, `auto`) and sandbox network mode.
2. Client sends `POST /api/tasks` with an idempotency key (`client_request_id`) so double-click cannot create duplicate tasks.
3. Operator clicks Start. `TaskManager` transitions task `queued -> starting`, calls `sandbox-manager` to create task network, workspace volume, and sandbox container, starts or verifies needed MCP sessions, spawns `TaskEngine`, and transitions to `running`.
4. GoalDecomposer proposes a bounded Goal DAG (LLM JSON with schema validation, max 40 nodes, depth <= 2), stored in `goals` and linked by lineage edges.
5. Event-driven Planner wakes on graph changes, updates persistent `task_plans` todolist, emits 0..N intents with target asset anchors and category tags.
6. Workers claim intents atomically from SQLite, run an LLM tool loop (calling sandbox bash/CLI tools and MCP tools), pass policy and HITL approval checks, write tool executions + full output artifacts + `worker_steps`, and persist assets, facts, candidate findings, lineage edges, and anchors in SQL.
7. Operator monitors live Dashboard, Task Overview, Exploration Graph, and Coverage Graph via SSE. Approvals appear in Chat inline, in Task Approvals tab, and in global Approval records with sidebar badge.
8. Traffic through MITM proxy appears in Traffic page and links to `tool_execution_id` and `engagement_id`. Operator or agent binds relevant traffic records to findings as evidence.
9. Operator verifies or retracts findings, clicks **Retest** on findings to check current reproducibility, generates report and evidence bundle, and exports backup.

**Journey C: Interactive task chat and standalone chat**
- **Task chat (`main_agent`):** bound to an `engagement_id`, sees task graph overview and read tools for facts, findings, traces, and traffic. Operator sends natural language steering ("prioritize the API at 10.10.0.20, avoid credential brute force"). Steering is classified by `SteeringEngine` into scope/goal/hint actions; scope changes require an explicit confirmation card before applying and bump policy revision so pending approvals under the old policy become stale.
- **Standalone chat:** `chat_sessions.engagement_id` is NULL. Uses a direct LLM tool-calling agent loop with its own working sandbox or shared `default` operator sandbox (see sandbox model below), mode selector (`recon`/`guided`/`auto`), and tool access including bash, MCP, and Armory tools. Confirmed findings from standalone chat appear on the Findings page under an **"Unassigned / standalone"** group with `engagement_id = NULL`, retaining finding history across turns of that chat session. A standalone finding can later be assigned to an engagement via `PATCH /api/findings/{id}` (with audit log).

---

## 5. Target system architecture

### 5.1 Component diagram

```text
Browser (React SPA served on same origin)
  |-- REST /api/* (HttpOnly cookie + CSRF header on mutations)
  +-- EventSource /api/events?engagement_id=... (SSE, Last-Event-ID replay)
        |
        v
app container (single Python process, Uvicorn --workers 1, port 8787)
  |-- FastAPI routers (auth, tasks, graphs, findings, traffic, chat, settings, backups)
  |-- Auth middleware + rate limiter + audit decorator
  |-- TaskManager (TaskEngine per running engagement_id, lifecycle + leases)
  |-- ChatManager (task main-agent chats + standalone chats, cancellable runs)
  |-- TurnRunner (shared LLM tool-calling loop used by chat, workers, retest)
  |-- RealToolRuntime (MCP stdio/HTTP clients, skill scoping, custom CLI tools, sandbox exec)
  |-- MITM ingest receiver (internal authenticated POST /internal/traffic/ingest from proxy)
  |-- SQLite async engine (aiosqlite, WAL, NullPool, FK ON, busy_timeout) -> /data/mendicant.db
  +-- SandboxClient (HTTP client to sandbox-manager over private control network)

sandbox-manager container (only service with /var/run/docker.sock)
  |-- Narrow authenticated REST API (fixed policy: no privileged containers, no host binds)
  |-- Creates/destroys per-task Docker networks, workspace volumes, and sandbox containers
  +-- Executes commands inside sandboxes with timeouts and streaming output limits

proxy container (recording MITM HTTP/HTTPS proxy, per-task listener ports 18700..18999 on task bridge IPs)
  |-- Owns MITM CA (persisted in proxy-data volume)
  |-- Enforces HTTP egress allow/deny rules before connecting upstream
  |-- Records HTTP request/response metadata + body artifacts
  +-- Batches and POSTs traffic records to app internal ingest endpoint (with local disk spool on failure)

Per-task sandbox containers (image mendicant-sandbox, one per active task)
  |-- Lean Debian/Python curated toolset (nmap, curl, ffuf, nuclei, etc.) + non-root operator user (Kali image profile deferred)
  |-- Workspace volume mounted at /workspace (shared by reference with workspace API)
  |-- Per-task network (proxy-only internal network OR bridge with scoped egress rules)
  +-- Proxy CA installed into OS trust store at container entrypoint

data volumes
  |-- mendicant-data (/data in app): mendicant.db, mendicant.db-wal/shm, backups/, app.key material
  |-- task workspace volumes (mendicant-ws-<task_id>): /workspace files and large spill artifacts
  +-- proxy-data (/data/proxy): MITM CA cert and private key (0600, root-only inside proxy container)
```

### 5.2 Why proxy and app communicate over internal HTTP ingest instead of sharing SQLite

Only **one process (`app`)** ever opens `/data/mendicant.db` for application writes. The `proxy` container never mounts the `mendicant-data` SQLite volume. Instead `proxy` sends batched traffic records to `POST http://app:8787/internal/traffic/ingest` authenticated with `MENDICANT_INTERNAL_TOKEN` from `.env`, and keeps a bounded on-disk JSONL spool (max 200 MB) if `app` is briefly restarting. `app` inserts traffic records and body artifacts into SQLite in short transactions. This preserves the "one backend process writing SQLite" rule strictly while isolating the MITM proxy's CPU and crash domain from the GUI/API process.

### 5.3 Backend module layout (clean package restructure)

Consolidate Python runtime code under a single top-level package `mendicant` (done in codebase `0.1.0b2`: repository root now uses a standard `mendicant/` package directory instead of mapping root itself to the old package name). Keep MIT copyright attribution to `ARCANGEL0 and contributors` in `LICENSE` and `NOTICE.md`; no legacy package namespace, import string, UI wordmark, or branding remains anywhere in code, metadata, or tests.

```text
backend/
  pyproject.toml
  alembic.ini
  alembic/env.py
  alembic/versions/
    20261227_0001_sqlite_baseline.py
    ...0002_engagement_engine_and_gui.py (and later sequential migrations)
  src/mendicant/
    __init__.py
    config.py                 # app settings, paths, env parsing, secret loading
    security/                 # password hashing, sessions/CSRF, encryption, auth deps, rate limit
    db/                       # base.py (engine/PRAGMAs), session.py, models.py, migrations runner
    graphs/                   # asset.py (canonicalize/upsert), exploration.py (lineage/facts/anchors/coverage)
    engine/                   # task_manager.py, task_engine.py, planner.py, worker.py, decomposer.py, budgets.py, recovery.py
    inference/                # shared protocol adapters (openai_chat, openai_responses, openai_completions, anthropic_messages, ollama_native), registry, bridge
    llm/                      # pool.py, profiles.py, protocols.py (compat wrappers), turn_runner.py
    tools/                    # runtime.py (MCP clients + routing), policy_gate.py, approvals.py, schemas.py
    sandbox/                  # client.py (to sandbox-manager), docker_manager.py (inside sidecar only)
    traffic/                  # proxy_service.py (MITM server), ingest.py, har.py, parsers.py (nmap/burp/nuclei/csv)
    evidence/                 # state machine, verification, retests (retest logic lives in engine/retest.py or evidence/retest.py)
    reporting/                # markdown, html, pdf, csv, zip bundle, templates
    backup/                   # online SQLite backup, archive, verify, restore helper
    events/                   # transactional activity writer, SSE broker reading activity_events
    api/                      # FastAPI app factory, deps, middleware, routers/*, schemas/*
    armory/                   # Armory catalog, safe argv builders, MCP adapters (cleaned from current armory/)
  tests/                      # unit, db, api, engine, security, e2e (Playwright + Docker)
web/
  package.json / package-lock.json
  vite.config.ts / tsconfig.json / tailwind.config.ts
  src/
    api/                      # typed API client (generated from FastAPI OpenAPI or shared types)
    components/ui/            # shadcn/ui primitives
    components/graph/         # React Flow asset graph, lineage graph, coverage view
    components/chat/          # message stream, tool cards, approval cards
    components/findings/      # severity pills, finding drawer, retest modal
    pages/                    # Dashboard, Chat, Tasks, TaskDetail, Findings, Traffic, ToolExecutions, LlmRecordings, Assets, Workspace, LlmSettings, AgentSettings, McpSettings, SkillSettings, ToolSettings, ApprovalRecords, SystemSettings, Login, Setup
    hooks/                    # useEvents (SSE with Last-Event-ID), useTask, useAuth
docker/
  Dockerfile.app              # multi-stage: node build web/ -> python runtime + static files
  Dockerfile.sandbox          # Lean Debian/Python + curated recon tools image with non-root operator and entrypoint CA setup (Kali profile deferred)
  Dockerfile.sandbox-manager  # slim Python image for sandbox-manager sidecar
  entrypoint.sandbox.sh
  proxy.Dockerfile            # can reuse app Python base image running proxy_service entrypoint
docker-compose.yml
docker-compose.override.example.yml
.env.example
install.sh
start.sh / stop.sh / backup.sh / restore.sh
```

### 5.4 Relationship to the existing Mendicant codebase

| Existing component | Disposition in rebuild |
|---|---|
| `db/models.py` (SQLite WAL baseline), `db/base.py` | **Keep and extend.** Add columns/tables in new Alembic migrations. Keep WAL, `foreign_keys=ON`, `busy_timeout`, `NullPool`, file `0600` logic. |
| `agents/scope.py` (`EngagementScope`), `agents/policy.py` (`PolicyCenter`), `agents/hitl.py` (`ApprovalGate`, `ApprovalQueue`) | **Keep and harden.** Extend with domain/port/window checks, time-window enforcement, DB-persisted audit records, and durable DB-backed approval waiting. Remove in-memory-only `audit_log` reliance. |
| `agents/evidence.py` (`record_evidence`, `verify_finding`, `retract_finding`, `propose_finding`, `EngagementRepository`) | **Keep and extend.** Add `finding_evidence` M:N links, full `artifacts` references, retest tables, standalone `engagement_id=NULL` handling. |
| `agents/worker.py` and `agents/runtime_fleet.py` (queue fleet scaffold) | **Replace.** Replaced by `engine/worker.py` (LLM tool-calling worker loop using `TurnRunner`) and `engine/task_engine.py`. No `executor=None` path outside tests. |
| `agents/mcp_process.py` (process liveness manager) | **Replace.** Replaced by MCP client session runtime (real `initialize` handshake, `tools/list`, `tools/call`, cancellation, Streamable HTTP and stdio). |
| `agents/runtime.py` (`run_agent_turn`), `tools/agent_host.py` (`AgentToolHost`) | **Refactor and mine.** Extract pure tool-turn logic into `llm/turn_runner.py` and MCP client/tool catalog pieces into `tools/runtime.py`. Do not import Textual screens from engine code. |
| `providers/` (`client.py` OpenAI/Anthropic/LiteLLM transports, `pool.py` concurrency/cooldown/usage limits, `usage.py`) | **Keep and merge into `llm/`.** Unify with `llm_profiles` SQL table so pool slots are created from encrypted SQL profiles and usage events are written to SQL. |
| `armory/` (`catalog.py`, 165 tool definitions) and `tools/armory_mcp.py` (safe argv validation, execution guards) | **Keep and adapt to sandbox exec.** Armory argv builders and package/tool metadata run against `sandbox` exec inside the task container instead of host subprocess. Binary availability checked inside sandbox. |
| `agents/redaction.py` | **Keep and apply at log/API/export boundaries.** Extend for authorization headers in traffic viewer previews and cookie values. |
| `agents/steering.py` | **Keep and wire into task chat.** Persist steering proposals and decisions in SQL so confirmation survives page reload. |
| `tui/` Textual applications and menus | **Removed in `0.2.0a1` (M0).** `mendicant/tui/`, `textual` dependency, `tui/theme.tcss` package data, `--legacy` flag, and PyPI self-update code are gone. The pure `ConsoleContext` dataclass moved to `mendicant/agents/context.py` for the headless composition tests. Default CLI entry is `mendicant serve` (FastAPI/Uvicorn on `127.0.0.1:8787`). |
| `pgserver` bootstrap / Postgres docs and env vars | **Already removed / keep removed.** Any remaining references in docs or legacy modules are purged in Milestone 0. |

---

## 6. Agent engine design (task fleet plus chat)

### 6.1 Shared building blocks

#### LLMProfilePool integration (FR-LLM-01..06)

- `LLMProfilePool` slots are hydrated from `llm_profiles` rows in SQLite. Changes applied via GUI or `/config` equivalent API (`POST /api/llm-profiles`, `PATCH /api/llm-profiles/{id}`, `POST /api/settings/llm/apply`) validate schema first, then call `pool.replace_profiles()` (which keeps existing in-flight leases alive and applies new profile set to new calls).
- **Per-role bindings:** `role_configs` maps roles (`decomposer`, `planner`, `worker`, `main_agent`, `reporter`, `retester`) to an optional pinned `llm_profile_id` or `null` (inherit global active pool/profile). Tasks can override `role_bindings` in `engagements.config_json`.
- **Usage accounting:** every model request passes through pool call admission (concurrency slot per profile, cooldown/backoff classification on rate limits, 5xx, auth errors, and timeouts). On completion or failure a row is written to `llm_usage_events` (tokens in/out, cache read tokens if reported, `cost_usd` nullable, `latency_ms`, `error_class`, `engagement_id`, `role`, `correlation_id`). Budget checks run **before** sending a request: if task token/cost ceiling or global rolling window ceiling is reached, the call is refused with `UsageLimitExceeded` and task pauses with status reason `budget_exhausted` (operator can raise budget and resume).
- **Context and max token guard:** each profile has `context_window_k` and `max_tokens`. Before every call, estimated input tokens (char/4 heuristic or tokenizer when available) + `max_tokens` must fit `context_window_k * 1000`. If input exceeds budget, context builder compacts tool outputs into artifact references (`artifact_id`, summary, first/last slices) before sending. This prevents context-overflow 400 errors on smaller local models.
- **API key encryption:** `api_key_ciphertext` uses AES-256-GCM (`cryptography` AEAD) with master key read from `MENDICANT_SECRET_KEY` environment variable or `/run/secrets/mendicant_secret_key` (fallback: auto-generated `/data/secret.key` mode `0600` on first start, documented that backing up DB without key file loses decryptability). API responses expose only `has_api_key: true` and `api_key_last4`.

#### TurnRunner (FR-TURN-01..06)

One shared async generator/class `TurnRunner` drives all LLM tool-calling turns (task main-agent chat, standalone chat, worker intent loops, retest sessions, report drafting where tool-based). It replaces `run_agent_turn` as the single loop implementation so behavior cannot diverge.

Inputs: resolved `LLMProfile` binding (via pool), `role`, system prompt, initial history, tool schemas (already policy-filtered), tool dispatcher callable, mode (`recon`/`guided`/`auto`), budget tracker, cancellation event, operator message queue (`asyncio.Queue[str]` for live redirects), checkpoint callback.

Loop contract:
1. Check cancellation flag and budget remaining before each model call.
2. Call shared pool inference adapters via `get_adapter(protocol)` (`openai_chat` -> `/chat/completions` with native `tools`, `openai_responses` -> Responses API `/responses`, `openai_completions` -> legacy `/completions` with documented prompt-based tool mode, `anthropic_messages` -> Messages API with `tools`, `ollama_native` -> Ollama `/api/chat`). Unknown protocols raise explicit `bad_request` errors. Support streaming deltas where provider supports SSE streaming and tool-call deltas; fall back cleanly to non-streaming JSON response when a local server drops tool calls during streaming.
3. Parse tool calls into normalized `ToolInvocation(id, name, arguments: dict)`. Malformed JSON arguments are recorded as an error tool result (not an unhandled exception), and the model is given one self-correction turn. Duplicate identical failed call signature (tool name + canonical args hash) within same turn is refused with explanatory tool message (reuses pattern from `agents/runtime.py`).
4. Dispatch each tool call through `ToolGate` (policy check -> skill status check -> HITL approval if required -> `RealToolRuntime` execution -> persistence of execution/step/artifact). Append tool results to history with exact tool_call_id matching. Never fabricate tool outputs.
5. Enforce per-turn tool call cap (default `max_tool_calls_per_turn = 48` for chat, `max_tool_calls_per_intent = 24` for workers, configurable per role in `role_configs`). Emit structured events (`assistant_delta`, `tool_started`, `tool_finished`, `approval_requested`, `checkpoint`, `turn_completed`, `turn_failed`, `turn_cancelled`) to a local event sink.
6. Emit events to both in-memory listeners (for immediate UI streaming) and durable `worker_steps` / `chat_messages` / `activity_events` records via short SQL transactions.

### 6.2 TaskManager and TaskEngine lifecycle (FR-ENG-01..10)

- **TaskManager** is a singleton inside `app` holding `{task_id: TaskEngine}` for active tasks. Max simultaneously `running` tasks defaults to 5 (configurable in `app_settings`), and each `TaskEngine` has `concurrency` workers (default 3, allowed range 1..16 per task, global running worker cap default 24 across all tasks to protect local GPUs and target hosts).
- **Task status values** (`engagements.status`): `draft` (created, not started), `queued`, `starting`, `running`, `pausing`, `paused`, `stopping`, `completed`, `stopped`, `failed`, `interrupted`. Existing `active` default is migrated to `draft` for new semantics or mapped cleanly in migration (`active` -> `draft` on rows never started). Store `status_reason` (nullable string, e.g., `budget_exhausted`, `goal_proven`, `operator_stop`) and `state_version` integer incremented atomically on every transition (`UPDATE engagements SET status=..., state_version=state_version+1 WHERE id=... AND state_version=:expected`).
- **Optimistic transitions:** API start/pause/resume/stop endpoints check `state_version` (or expected current status set) and return `409 Conflict` on stale concurrent transitions (double-click safe). Operations are idempotent where natural: pausing a `paused` task returns 200 current state; starting an already `running` task returns 200 without spawning a second engine.
- **Start sequence:**
  1. Verify task scope is non-empty and passes validation (at least one allowed CIDR or domain; never implicit `0.0.0.0/0`). Reject start with 400 `scope_required` otherwise.
  2. Verify at least one LLM profile exists and resolves for planner and worker roles.
  3. Provision sandbox resources via `sandbox-manager`: create task network `mend-sb-<task_id>` (per configured network mode), create workspace volume `mendicant-ws-<task_id>`, start sandbox container `mend-sb-<task_id>` (reuses existing container with same task label if healthy), install proxy CA into OS trust store (entrypoint handles on boot).
  4. Connect task-enabled MCP servers required for this task (lazy per session with timeout, or eager at start for `auto_start=true` servers).
  5. Instantiate `TaskEngine` with its own `EngagementScope` instance, `PolicyCenter` instance, `ApprovalQueue` (per task or shared with task-tagged cards, specify per-task queues so scope/policy revisions never cross tasks), LLM pool reference (shared global pool with per-task role profile resolution), `RealToolRuntime` bound to task sandbox, and budget tracker.
  6. Run recovery check for this task only: mark any `running` intents `interrupted` via `recover_interrupted` (never auto-replay). Persist status `running` in a short transaction and emit `task.started` into `activity_events` in the same transaction.
  7. Ensure Goal DAG exists: if no goals exist for `engagement_id`, run `GoalDecomposer` (LLM strategy from objective + rules of engagement + scope summary). Store `goals` with `engagement_id` and `exploration_edges` (`goal` `spawns` `goal` for subgoals) in one transaction. Wake planner.
- **Pause (`POST /pause`):** task status `pausing`, planner loop stops dispatching new intents and workers stop claiming new intents. In-flight workers finish current tool call (bounded by per-tool timeout) and persist partial results before stopping at a checkpoint, or immediately checkpoint-cancel LLM streams. Transitions to `paused`. Sandbox container stays running (fast resume, preserved `/workspace`) with health monitor light.
- **Resume (`POST /resume`):** clears emergency stop only if operator explicitly calls `/resume` with `clear_emergency_stop=true` (two separate buttons in UI to avoid accidental resume after emergency stop); sets status `running`, re-wakes planner and workers. Interrupted intents from prior crash remain `interrupted` until operator manually re-issues or clicks "Re-queue as new intent" (creates new intent with lineage edge `spawns` from old intent and metadata `manual_retry_of`).
- **Stop (`POST /stop`):** cancels planner/worker/chat tasks (`asyncio.Task.cancel()`), cancels active sandbox execs and MCP calls via cancellation tokens, closes task MCP sessions, stops task sandbox container (keeps container and volume for inspection by default), sets status `stopped`. Stopping never deletes findings, evidence, traffic, or workspace files.
- **Emergency stop (global or per task):** sets `PolicyCenter.emergency_stop(actor="operator")` immediately (synchronous, non-async flag set before any DB write so no new external tool call can pass policy check even before SQL commits). Global emergency stop button always visible in top navigation bar when any task is running. Emergency stop persists a `policy_stopped` flag in `engagements` so a backend crash cannot silently clear emergency stop on restart.
- **Complete / Archive:** automatic completion occurs only when planner calls `prove_goal` for all root goals (validated by tool handler against completion criteria and evidence refs) or operator clicks Mark complete. Archived tasks (`archived_at` timestamp, separate from `status`) are hidden from default Tasks view, their sandbox containers are stopped and optionally removed (`POST /archive` body `{remove_sandbox: true}`), and workspace volume + SQL rows are retained until explicit Delete/Purge.

### 6.3 GoalDecomposer (FR-GOAL-01..05)

- Uses `TurnRunner` or direct pool structured completion with prompt template stored in `role_configs` for role `decomposer` (editable in Agent settings UI; defaults live in `mendicant/engine/prompts/decomposer.md`, seeded into `role_configs` on first startup only, never overwriting operator edits).
- Required input context: task objective, rules of engagement text, allowed networks/domains, denied targets, explicit out-of-scope notes from operator, and available MCP tool category summary.
- Required output JSON schema (validated with Pydantic):
  `{"goals": [{"title": str, "description": str, "completion_criteria": [str], "priority": int (1..10), "subgoals": [...]}]}` with hard caps: max 10 top-level goals, max depth 2 (subgoals cannot have children in v1), max 40 total goals, each title <= 200 chars.
- Retry policy: on JSON/schema parse failure, send one corrective follow-up containing validation error and original schema; on second failure use deterministic heuristic decomposition (one root goal from objective plus generic scoped phases from allowed categories) and log `decomposer_fallback` event in `activity_events` so operator knows heuristic was used. Never silently fail startup.

### 6.4 Planner loop with persistent todolist and wake suppression (FR-PLAN-01..10)

**Event-driven wake mechanism:**
- Each `TaskEngine` has an `asyncio.Event` (`_wake_event`) and an in-process monotonic `graph_change_seq` counter (debounce window default 2.0 seconds, configurable per task in `engine` settings 1..10s).
- Every domain write that changes graph state (`facts`, `findings`, `goals`, asset anchors, intent terminal status) inserts rows into `activity_events` and triggers `engine.notify_graph_change()` **after transaction commit** (or via post-commit callback registered on SQLAlchemy session `after_commit` so rollback never wakes planner on phantom state). `activity_events` also serves as durable replay source.
- Safety tick: planner also wakes every `planner_fallback_tick_s` (default 30s) if workers are idle and open intents == 0 but goals are not all proven, guarding against missed wakeups.
- **Wake suppression (token saver for local GPUs):** before calling the LLM planner, compute a deterministic `state_fingerprint` (SHA-256 over canonical JSON of `{open_intent_count, running_intent_count, unproven_root_goal_ids, plan_hash, untested_asset_count, new_fact_count_since_last_wake}`). If `graph_change_seq` did not advance since the last planner wake AND open/running intents exist AND plan has unblocked pending steps, **skip the LLM call entirely**. Most intermediate worker-progress wakes will cost zero tokens.

**Planner context builder (token-bounded):**
Builds a compact JSON context capped to `planner_context_token_budget` (default 12,000 tokens, configurable per role):
- Objective, rules of engagement, scope summary (counts and compact CIDR/domain list), emergency stop status.
- Goal DAG with status (`active`, `in_progress`, `proven`, `blocked`) and each goal's `completion_criteria`.
- Persistent `task_plans` todolist (all non-skipped steps with status, prerequisites, linked `intent_id`, satisfaction facts).
- Exploration summary: last N=20 facts (ID + summary + asset anchors), verified findings (ID + title + severity + asset anchors), open/running intent summaries (max 30), coverage summary (`tested_assets / total_anchored_assets` + top 10 untested in-scope assets by priority), repeated failed intent patterns (instructions of last 10 `failed`/`interrupted` intents marked so planner does not blindly repeat them).
- Available tool categories (not full tool schemas in planner; planner reasons about intent strategy, workers select concrete tools). Full schemas only sent if `planner_exposes_tools` advanced setting enabled (default false).

**Planner output contract (Pydantic validated):**
```json
{
  "think_summary": "short operator-visible rationale (no hidden chain required, concise summary)",
  "plan_updates": [
    {"action": "upsert_step", "step_key": "s1", "position": 1, "title": "Confirm web fingerprint", "depends_on_keys": []},
    {"action": "mark_status", "step_key": "s1", "status": "done", "evidence_fact_ids": ["..."]}
  ],
  "emit_intents": [
    {
      "instruction": "specific actionable instruction with target host/URL and constraints",
      "priority": 5,
      "goal_id": "goal_uuid",
      "plan_step_key": "s2",
      "asset_ids": ["asset_uuid"],
      "skill_tags": ["web"],
      "allowed_mcp_categories": ["web-assessment"],
      "depends_on_fact_ids": ["fact_uuid"]
    }
  ],
  "prove_goals": [{"goal_id": "goal_uuid", "evidence_ids": ["evidence_uuid"], "finding_ids": ["finding_uuid"]}]
}
```
- **Dependency rule enforced in code (not model honor):** an emitted intent whose `plan_step_key` references a `task_plans` step is only enqueued if all `depends_on` step IDs of that step have status `done` AND all `depends_on_fact_ids` exist as non-retracted facts in this engagement. Invalid intents from planner output are rejected individually and listed in planner wake summary event (valid intents in same batch still accepted; whole batch is not discarded for one bad item, except schema failure of outer JSON triggers 1 corrective retry).
- **Concurrency & budget caps:** planner may emit at most `max_new_intents_per_wake` (default 4) intents per wake, and total `queued + running` intents for a task is capped at `max_open_intents` (default `4 * concurrency`, minimum 8). Cap protects SQLite and target hosts from unbounded backlog floods.
- **`prove_goal` validation:** tool handler marks goal `proven` only if referenced `evidence_ids` exist and belong to the same engagement and at least one `finding_id` is in `verified` status OR the goal's `completion_criteria` explicitly describes a non-finding objective validated by operator (for non-vulnerability goals like "map external perimeter", require at least 2 `fact` records anchored to in-scope assets and mark goal proven via `prove_goals` with operator auto-approval when mode is `guided`/`recon` or auto in `auto` mode). On all root goals proven: set task `status="completed"`, `status_reason="goals_proven"`, trigger `report_writer` draft generation asynchronously, and emit `task.completed` event. Operator can still reopen a completed task (`POST /api/tasks/{id}/reopen` -> `running` with new hints).

### 6.5 Worker loop and intent claiming on SQLite direct WAL (FR-WRK-01..12)

This section specifies direct WAL without a writer queue layer, per the locked decision.

**Atomic claim (portable SQLAlchemy SQLite):**
- `claim_next_intent(engagement_id, worker_id, categories)` runs a **single atomic statement** inside a short transaction that commits immediately:
  `UPDATE intents SET status='running', worker_id=..., attempts=attempts+1, started_at=..., heartbeat_at=... WHERE id = (SELECT id FROM intents WHERE engagement_id=? AND status='queued' AND <category_overlap_json_each> ORDER BY priority DESC, created_at ASC, id ASC LIMIT 1) AND status='queued' RETURNING *`
- Because it is one statement, two concurrent coroutines cannot receive the same row. After `COMMIT`, session is closed. Claim duration budget <50 ms typical.
- **Retry on transient lock errors:** catch `sqlalchemy.exc.OperationalError` where message contains `locked` or `busy` -> `await session.rollback()` -> sleep `asyncio.sleep(min(0.8, 0.05 * 2**attempt) + random_jitter(0..0.03))` -> fresh session from pool -> retry up to 8 attempts. Non-lock `OperationalError` raises immediately. Never retry without rollback on the failed session (required for SQLAlchemy session state hygiene).

**Direct WAL transaction hygiene (mandatory engineering rule):**
- A helper `async def run_write_tx(fn, retries=8)` encapsulates `session_factory()` + `async with session.begin():` + bounded lock retry with jitter + full `rollback()` between attempts. All DB writes in engine, graphs, approvals, evidence, and API use this helper or explicit short commits.
- **Hard rule:** no `await` of LLM network calls, sandbox/MCP tool calls, `asyncio.sleep`, or human approval waits may occur inside `session.begin()` or while a `Session` has uncommitted writes. Enforce via code review checklist AND a runtime watchdog metric: `before_commit` event records transaction age; transactions open longer than `TX_WARN_SECONDS = 2.0` log a structured warning `long_transaction` with correlation ID (surfaced in System logs UI). A unit test scans engine modules or wraps session factory in tests to assert no external-call fixtures are invoked inside an open write transaction.
- Read queries also close sessions promptly and avoid holding long open read snapshots during LLM calls (in WAL a long-lived reader only pins old WAL pages for checkpointing, not writers, so WAL growth is still bounded when readers close promptly).

**Worker loop state machine:**
1. Worker row status tracked in memory + periodic heartbeat to `agent_records` / `workers_runtime` (`last_heartbeat_at` every 5s, `current_intent_id` nullable) for GUI Workers view. Status values: `idle`, `claiming`, `executing`, `awaiting_approval`, `stopping`, `stopped`, `error` (recoverable worker loop error with backoff retry; fault isolation ensures one worker exception never kills sibling workers or the planner).
2. Idle worker claims one intent (loops with `idle_poll_interval` default 0.5s + exponential idle backoff up to 3s when queue empty, woken immediately by planner `enqueue` notification event so new intents start within <50ms when idle workers exist).
3. **Build intent context** (one short read session): load intent row + `intent_assets` asset rows (type, value, metadata summary) + directly linked parent facts (`derived_from` edges or goal context, last 10 non-retracted facts for anchored assets, capped text) + existing candidate/verified findings for those assets (titles + statuses to avoid duplicate reporting) + role prompt template from `role_configs` for `worker`.
4. **Select tools (<=15 per step):** `SkillManager.scope_for(intent, spec)` ranks enabled catalog entries by `intent.allowed_mcp_categories`, `intent.skill_tags`, and agent spec allowed categories, excluding `unavailable` tools from dead MCP servers and **excluding `quarantined` skills** (quarantined labels become enforced filters in v1, not merely advisory). Include core non-MCP tools where appropriate (sandbox `bash`, `read_artifact`, `write_artifact`, graph write tools below). Cap to `DEFAULT_TOOL_LIMIT = 15` tool schemas in LLM request (model can call `list_category_tools(category)` meta-tool to surface schemas of additional tools in subsequent steps if needed).
5. **Built-in graph tools exposed to workers** (executed in-process with short SQL transactions and scope checks, never giving raw SQL to model):
   - `upsert_asset(type, value, metadata, link_from_asset_id?, link_type?)`: canonicalizes in Python, validates scope (`in_scope` computed from scope policy: assets outside scope can be recorded with `in_scope=false` as observed metadata but never targeted by executable tools), deduplicates, writes `asset_nodes`/`asset_edges`.
   - `record_fact(statement, summary?, asset_ids[], intent_id auto)`: inserts into `facts` + `fact_assets` + lineage `yields` edge from current intent; enforces non-empty text and length caps (statement <= 4000 chars).
   - `propose_finding(title, severity, description, reproduction_steps?, vuln_type?, asset_ids[], evidence_step_ids[])`: always creates `status='candidate'` (or `pending` if explicit unreviewed note). Links evidence via `finding_evidence` from artifacts produced by referenced `worker_steps` and inserts `finding_assets` anchors and lineage `yields` edge from intent. Model **cannot** set `status='verified'`.
   - `prove_intent_note(note)` or final assistant summary with completion flag: worker signals intent finished; `complete_intent` marks `status='completed'` (only when intent has produced >=1 worker step OR an explicit justification summary is recorded in `worker_steps` so empty no-op intents are visible in audit trail).
   - `search_worker_traces(query, limit=10)` / `list_worker_traces` / `get_worker_trace(intent_id, step_ids=[])`: cross-worker trace search against `worker_steps` FTS5 (`search_all_worker_traces` excluding own `intent_id`) with engagement filter `engagement_id = current_task` (workers NEVER search traces from other engagements by default; optional global mode toggle is off in v1).
6. **Tool execution through ToolGate for external tools:**
   - Scope pre-check: `extract_targets(args)` + tool-specific target extractors (Armory tool specs declare target arg name per tool!) checked against `EngagementScope.allows_all`. Add structured `target_fields` metadata to Armory `ToolSpec` where missing so scope checks don't rely only on generic key names.
   - Policy check: emergency stop / scope time window check via `PolicyCenter.assert_executable`.
   - HITL check: `ApprovalGate.check` decides based on category and task `mode` (see approval matrix in 6.8). If approval needed, worker status set `awaiting_approval`, pending `tool_approvals` row committed in short transaction BEFORE awaiting operator, then worker awaits in-memory future (resolved instantly by API approve/reject handler) AND concurrently polls DB every 1.0s for terminal status on that `tool_approval` row (so decision lands even if UI connected to another tab or future was recreated). Approval timeout default **none** (never auto-approve). Cancellation of task while approval pending marks approval `rejected` with reason `task_stopped` and wakes waiter cleanly.
   - Execute via `RealToolRuntime` (sandbox exec for bash/CLI, MCP `tools/call` for MCP tools) with `timeout_s` (default 120s, max 600s for long scans configurable per tool call with policy cap) and output byte cap (stream captured up to e.g. 40 MB raw artifact per single command, preview in memory capped at 1 MB for model context; full stream teed to compressed artifact file/blob so model context stays bounded without losing evidence bytes).
   - Persist `tool_executions` row + `artifacts` rows (stdout, stderr, combined exit code) + `worker_steps` (`tool_call` and `tool_result`) in one short transaction per completed tool call. Progress is durable even if next LLM turn crashes.
7. **Intent completion, retry, and failure:**
   - On normal completion: `complete_intent` conditional `UPDATE ... WHERE id=? AND status='running'` in short transaction. Emit graph-change notification (facts/assets written during steps already notified graph change on commit).
   - On tool/policy exception: `fail_intent` logic (`attempts < max_attempts` -> `status='queued'`, `worker_id=NULL`, clear lease, record error; else `status='failed'`, `finished_at=now`). `max_attempts` default 1 for non-idempotent high-impact tools (never auto-retry a partially executed exploit!), default 2 for read-only/recon category intents. This distinction prevents dangerous double execution of state-changing tools.
   - On backend crash: `recover_interrupted` at startup marks all `running` intents across tasks `interrupted` with explicit recovery note, never `queued`, never replayed. Operator sees banner and can manually re-queue as new intents.

### 6.6 Chat loops: task main agent and standalone agent (FR-CHAT-01..10)

**Session model:**
- `chat_sessions` rows have `kind` (`task` when `engagement_id` non-null, `standalone` when `engagement_id` NULL), `title`, `mode` (`recon`/`guided`/`auto`, default `guided` for task chats and `recon` for standalone new sessions until operator chooses), `llm_profile_id` (nullable override -> else role `main_agent` default profile), `archived` bool.
- Standalone chats have their own `agent` sandbox container managed by `sandbox-manager` labeled `mendicant.engagement_id="standalone"`? Isolation decision: each **standalone chat session** gets its own lightweight sandbox container `mendic-standalone-<chat_id_short>` created lazily on first tool execution (clean isolation between unrelated standalone conversations, cleaned up when chat deleted; max 3 idle standalone sandboxes kept warm, older ones stopped automatically and restarted on demand in ~1s from existing stopped container). Task chats use the task's sandbox container.

**Message sending is non-blocking (202 Accepted + SSE streaming):**
- `POST /api/chat/sessions/{id}/messages` validates session, stores user message in `chat_messages` (`seq` order, `role='user'`) and creates a `chat_runs` row (`id`, `session_id`, `status='queued'`, `prompt_message_id`) in one short SQL transaction, then enqueues wake on `ChatManager`. Returns **202** `{"run_id": ..., "message_id": ...}` immediately (HTTP request does not stay open for whole agent turn).
- `ChatManager` runs each session's agent turns serially (FIFO per session; if a run is already active for that session, new operator messages are queued into the running turn's `operator_messages` redirect queue when supported by active mode OR queued as next turn after current turn completes, with explicit queue position shown in UI; default: queue as operator redirect messages delivered at next model call boundary plus visible in chat immediately).
- Streaming output (`assistant_delta`, `tool_started`, `tool_finished`, `approval_requested`, `run_completed`, `run_failed`, `run_cancelled`) is written to `activity_events` with `session_id` and `run_id` (delta events may be throttled/coalesced to max ~15 events/sec per run to avoid excessive SQLite rows: accumulate text deltas in memory for up to 200ms then flush one `chat.delta_batch` event row per interval, while full final assistant message is persisted once in `chat_messages` on completion/checkpoint). Coalescing deltas keeps SQLite event volume tiny while UI still renders smoothly.
- Reconnecting or refreshing browser re-fetches persisted `chat_messages` and `GET /api/chat/sessions/{id}/active-run` (returns active run state, partial buffered assistant text from in-memory `ChatManager` for currently streaming text, pending approval IDs) and resumes SSE from last seen `activity_events.id`. Page reload never kills a running agent turn; only explicit Stop button (`POST /api/chat/runs/{run_id}/cancel`) cancels it.

**Mode semantics in chat (aligned with operator familiarity in graph-driven security consoles, backed by policy):**
- `recon`: passive/read-only tool classes run directly. Tools outside passive allowlist trigger `_approve_tool` path which asks operator approval card (or prompts operator to switch session mode to Guided/Auto in the card UI; approval card includes one-click "Approve once", "Approve & switch to Guided", "Switch to Auto mode", "Reject"). Mode switch itself is an explicit user action only, never initiated by model without operator confirmation (`request_mode` tool emits suggestion card).
- `guided`: high-impact and state-changing tool categories and external scope-touching commands require approval card before execution; passive tools and internal read/graph lookup tools run directly. Between major phases planner/chat runner emits a checkpoint summary card with buttons `Continue`, `Continue with guidance` (input box), `Pause`.
- `auto`: tool calls run without per-tool approval prompts **as long as policy scope, time window, and budgets pass**. Hard blocks that cannot be auto-approved in Auto: out-of-scope targets (always blocked in code and network layer), `quarantined` skills, policy `always_ask` override list configured by operator (e.g. operator can pin `exploit` category to `always_ask` even in Auto mode in task settings; default Auto allows scoped `exploit` with explicit per-task RoE acknowledgment checkbox when choosing Auto in wizard). Requiring an explicit checkbox "I authorize autonomous execution within the above scope" for selecting `auto` in New Task wizard is a required UX safeguard.

### 6.7 Scope and approval policy matrix (FR-POL-01..12)

**Category model (canonical strings stored on tools):**
Use Armory's existing category IDs where mapping cleanly, normalized through one `CATEGORY_POLICY_CLASS` map to safety classes:
- `passive`: OSINT/local read/search tools that do not contact target (`osint-recon` entries flagged passive, web search, asset/graph queries, reading artifacts).
- `active_recon`: DNS/HTTP GET/TCP port probes and non-destructive scans (`network-mapping`, `web-assessment` low-impact probes).
- `high_impact`: `exploitation`, `dos`/`exhaustion`, `bruteforce`/`password-auditing` against live targets, `credential_attack`, `destructive` operations, `post-exploitation` write/persistence actions.
- `local_write`: actions that write to local sandbox workspace or install packages inside sandbox container (package install prompts allowed in sandbox with audit).

**Approval matrix:**

| Safety class | Recon mode | Guided mode | Auto mode (within scope) |
|---|---|---|---|
| `passive` | Auto-run | Auto-run | Auto-run |
| `active_recon` | Low-impact probes auto-run (classified by per-tool `low_impact` flag + arg checks); higher-rate scans require approval | Auto-run within scope | Auto-run within scope |
| `high_impact` | Always approval card | Always approval card | Auto-run **unless** category listed in task `always_ask_categories` (user override) |
| `local_write` (workspace files) | Auto-run inside sandbox | Auto-run inside sandbox | Auto-run inside sandbox |
| Package install in sandbox | Approval card first time per package | Approval card first time per package | Auto-install inside sandbox only (never on host or app container) |
| Scope rule edit / time window edit | Always explicit UI confirmation | Always explicit UI confirmation | Always explicit UI confirmation (even in Auto) |

**Scope checks (programmatic and layered):**
- `EngagementScope` extended fields (stored in `engagements.scope_json` or normalized JSON column): `allowed_networks: list[str]`, `allowed_domains: list[str]`, `denied_targets: list[str]`, `allowed_ports: list[int] = []` (empty = all ports allowed), `starts_at: datetime | None`, `ends_at: datetime | None`.
- Domain matching is label-exact: rule `example.com` matches `example.com` and `a.example.com`, never `notexample.com` or `example.com.attacker.tld`. Case-insensitive, strips single trailing dot, lowercases.
- `denied_targets` always win and support exact domain suffix, IP literal, CIDR, and CIDR overlap for CIDR inputs (target `10.10.0.0/24` is denied if it overlaps a denied network, or allowed only if subnet is fully inside an allowed network and does not overlap any denied network).
- Time window: if `starts_at` is set and `now < starts_at` (or `ends_at` set and `now >= ends_at`), external tool execution is refused with `PolicyRejection("outside engagement window")` (internal read tools and chat still work so operator can inspect and edit scope).
- Redirect safety: HTTP requests following redirects (tools or proxy) re-validate each redirect target against scope before following; cross-scope redirect is returned as an error or blocked with `scope_blocked` marker, never auto-followed out of scope.
- Post-approval argument integrity: `ApprovalGate` binds `args_sha256` after operator edits and re-checks scope on edited args (`WorkerAgent`/`TurnRunner` gate code reuses current logic). If policy `revision` changed while approval was pending, approval is invalidated (`StaleApproval` -> `tool_approvals.status='rejected'`, `metadata.invalidation_reason` populated) and model told to request fresh review or choose a new path.

### 6.8 RealToolRuntime and MCP client layer (FR-TOOL-01..12)

Replaces `MCPProcessManager` liveness-only model. One `RealToolRuntime` per process with task-scoped views:

- **MCP connection manager:** maintains `mcp` Python SDK `ClientSession`s per enabled `mcp_servers` row (or per task for servers configured with `task_scoped=true`; global default shared across tasks unless server config specifies otherwise). Transports:
  - `stdio`: `StdioServerParameters(command, args, env)` launched with minimal sanitized environment (`PATH`, `HOME`, `LANG`, `TMPDIR` plus explicit `env` entries from config; never pass backend `MENDICANT_SECRET_KEY` or admin session secrets to child MCP processes).
  - `http` (Streamable HTTP, primary modern transport): URL + optional headers (bearer token stored encrypted in `headers_secret` encrypted column or env ref).
- **Handshake & health:** connects with real MCP `initialize` handshake and `timeout_s` (default 15s), calls `list_tools()` to populate live tool schemas, marks server `ready=True` and status `running`. Failed handshake marks `degraded` or `failed` with `last_error` string, tools marked unavailable (excluded from worker `scope_for`), health monitor rechecks every 30s with exponential restart backoff capped at 60s. `POST /api/mcp-servers/{id}/test` runs fresh temporary connection without disturbing running server and returns list of tool names, descriptions, input schemas, and handshake latency.
- **Tool schema normalization:** every tool (sandbox bash, Armory tool, MCP tool, custom CLI tool, graph builtin) normalized to internal `ToolDef(name, namespaced_name, description, category_safety_class, input_schema, server_ref, is_read_only, low_impact)` with unique collision-safe names (`mcp__<server>__<tool>`, `armory__<tool_id>`, `sandbox__bash`, etc. plus short display labels in UI). `input_schema` validated against JSON Schema subset; malformed schemas from third-party MCP servers sanitized (drop unsupported keywords) rather than crashing prompt construction.
- **Quarantined skill enforcement:** `skill_governance.trust == 'quarantined'` (and `trust='unreviewed'` optional policy setting `block_unreviewed_skills` default false) blocks both tool schema inclusion and direct invocation (`ToolGate` returns `SkillQuarantined` error before execution). Upgrades current Mendicant advisory trust labels into enforced runtime policy.
- **Custom CLI tools:** stored in `custom_tools` table (or `mcp_servers` custom section): name, description, category, executable inside sandbox (allowlisted binary path resolution), argument template with typed named parameters (`input_schema` mapped to argv positions/flags, never raw shell string interpolation for individual parameters unless `shell_template` explicitly enabled as high-impact shell tool). Executed via `sandbox exec` as argv array with `shell=False` by default -> prevents command injection from model arguments.
- **Sandbox bash tool:** runs command via `sandbox-manager` exec API inside task sandbox container with working dir `/workspace` (or current session cwd tracked per session), `timeout_s`, and streams stdout/stderr into bounded buffers + tee to full artifact store. Exit code, duration, and truncation flag recorded. Never executes on backend container host filesystem.

### 6.9 Retest agent and report writer roles (FR-RET-01..06, FR-RPT-01..05)

**One-click finding retest:**
- Operator clicks **Retest** on any finding (verified, candidate, or retracted excluded from default button visibility unless re-opened) on Findings page (all views) or Task Detail -> Retests tab.
- Modal fields: optional fix/version context (`context_note`), optional additional test conditions/limits (`constraints`), optional LLM profile override (defaults to `retester` role profile -> else `main_agent` profile), optional scope confirmation summary (shows finding's asset targets; retest inherits parent task's scope and **cannot expand beyond parent engagement scope**; for standalone findings retest requires explicit scope confirmation input field).
- `POST /api/findings/{id}/retest` creates `finding_retests` row (`status='running'`) and creates a `chat_sessions` row (`kind='retest'`, linked `engagement_id` to finding's engagement, or NULL + `retest_id` metadata for standalone) bound to retester role prompt and run via `TurnRunner` in `ChatManager` (or dedicated `RetestRunner` reusing `TurnRunner` with structured final verdict output). Original task is **not** restarted and its planner loop is not woken by retest-only activity unless `link_facts_to_task` set true (default true: facts from retest are visible on task but retest runs in isolated session lineage).
- **Verdict contract:** retest must finish with a structured verdict tool call `submit_retest_verdict(conclusion, reasoning, evidence_step_ids[])` where `conclusion` in `("still_reproducible", "fixed", "cannot_confirm")`. Verdict requires at least 1 referenced evidence/tool execution step (`evidence_step_ids` non-empty) OR operator override. Without tool-verified evidence the system auto-records `cannot_confirm` with note "no verification evidence produced" rather than inventing success.
- On completion: insert conclusion and linked evidence references into `finding_retests` (`status='completed'`, `finished_at`), update `findings.retest_status` to the latest completed conclusion (`fixed` auto-updates `retest_status='fixed'` without overwriting original `status='verified'` or deleting original evidence and report, exactly preserving audit history). If retest `failed`, `stopped`, or cancelled, `findings.retest_status` stays unchanged. UI shows badge on finding row ("Retest: Fixed" emerald, "Still reproducible" crimson, "Cannot confirm" amber, "Retesting..." spinner). Retest history endpoint lists all past retests with links to full session trace and evidence.

**Report writer:**
- Template-based report generator first (deterministic sections from SQL, always works even when local LLM is busy or offline), with optional LLM narrative enhancement per finding summary/executive summary (never invents facts; prompt includes only verified findings, chosen candidate findings flagged "Unverified candidate" if operator includes them, and evidence excerpts).
- Default report sections: Cover metadata (client/company, engagement dates, operator, scope CIDR/domains, RoE summary), Executive summary (counts by severity and status, retest fixes summary, overall narrative), Scope & methodology (in-scope assets summary, coverage metrics, testing window, tools profile summary without secrets), Findings grouped by severity descending (each with title, severity, status `Verified` or `Candidate`, retest status if present, affected assets, description, reproduction steps, evidence digests + excerpted/redacted snippets, remediation field `remediation TEXT` added to `findings`), Coverage summary, Appendix of retest log and engagement audit summary.
- Output formats: Markdown (`.md`), HTML (standalone styled HTML printable to PDF), PDF (`xhtml2pdf` already in dependencies; use clean print CSS and page-break rules), JSON (structured full export), CSV (findings flat table), ZIP bundle (`report.md`/`report.pdf`, `findings.json`, `findings.csv`, `evidence/` files with `manifest.sha256` and `evidence.sha256` digests per file, `traffic.har` optional include flag, `retests.json`).
- `redact_secrets` option: default `true` for exports (runs `redact()` on evidence previews and report strings); explicit checkbox **"Include unredacted proof of concept secrets/flags"** sets `redact_secrets=false` and writes an audit log row recording operator choice and export timestamp.

---

## 7. SQLite database specification

### 7.1 Engine configuration and hard guarantees

- **Single database file:** default path `/data/mendicant.db` inside Docker (`mendicant-data` named volume), or `~/.local/share/mendicant/mendicant.db` in non-container local mode. Override with `MENDICANT_DATABASE_URL` (`sqlite+aiosqlite://...`) or `MENDICANT_DB_PATH`. PostgreSQL URLs rejected at startup.
- **PRAGMAs executed on every new DBAPI connection:**
  - `PRAGMA journal_mode=WAL` (persisted mode on database file).
  - `PRAGMA synchronous=NORMAL` (safe durability tradeoff with WAL; committed transactions survive process crash, OS power-loss durability note documented).
  - `PRAGMA foreign_keys=ON` (SQLite defaults to OFF per connection, so mandatory).
  - `PRAGMA busy_timeout=30000` (30 seconds; requests wait cleanly rather than instantly failing under brief write bursts).
  - `PRAGMA temp_store=MEMORY` and `PRAGMA cache_size=-20000` (20 MB page cache per connection; modest RAM bound).
- **Pooling and threads:** `NullPool` with `connect_args={"check_same_thread": False, "timeout": 30.0}`. SQLAlchemy `AsyncSession` instances are **never shared across concurrent coroutines** (one session per operation/task; each coroutine opens a fresh session per transaction).
- **File and directory permissions:** directory mode `0700`, database file (and `-wal`/`-shm` where supported) mode `0600` enforced at startup and on connect.
- **Single-process enforcement:** at startup `app` acquires `fcntl.flock` exclusive non-blocking lock on `<db_dir>/.mendicant.lock` held for process lifetime AND checks that `sys.argv` / env does not set multiple Uvicorn workers (`WEB_CONCURRENCY` forced to `1` or startup aborts with clear error). If lock is already held by a live PID, startup aborts immediately with clear message rather than competing writes.
- **Migrations:** Alembic only, using `alembic/env.py` async online mode via `make_engine(url)` (so PRAGMAs apply during DDL). `alembic upgrade head` runs at `app` startup **before** `TaskManager` starts any task. `context.configure(..., render_as_batch=True)` is enabled for SQLite schema alterations. Schema changes never rely on re-executing `schema.sql` with `IF NOT EXISTS` on every boot.
- **Baseline chain for rebuild (M0 executed):** `0001_sqlite_baseline` is a frozen baseline schema snapshot (it never calls live `Base.metadata.create_all`, so later model changes cannot alter `0001` output). It is followed by `0002_platform_core`, which includes all Section 7.2 alterations, all Section 7.3 new tables, and all Section 7.9 supporting tables and columns. Subsequent migrations continue linearly (`down_revision` chain), named `<timestamp>_<seq>_<slug>.py`, tested from empty DB to head and `head-1 -> head` in CI. `alembic/env.py` uses `render_as_batch=True` and an `include_object` filter that excludes FTS5 virtual tables and their shadow tables so `alembic check` compares real relational schema without false `remove_table` diffs.

### 7.2 Existing tables retained and altered in migration `0002`

For every table below, unlisted existing columns remain as in current `db/models.py` unless noted.

| Table | Alterations and new columns (SQLite types via SQLAlchemy) | Constraints, indexes, notes |
|---|---|---|
| `engagements` | `company VARCHAR(256)` NOT NULL DEFAULT `''`; `objective TEXT`; `rules_of_engagement TEXT`; `mode VARCHAR(16)` NOT NULL DEFAULT `'guided'`; `concurrency INTEGER` NOT NULL DEFAULT `3`; `network_mode VARCHAR(24)` NOT NULL DEFAULT `'bridge_egress'` (`bridge_egress` or `proxy_only`); `sandbox_image VARCHAR(128)` nullable; `scope_json JSON` NOT NULL DEFAULT `'{}'`; `config_json JSON` NOT NULL DEFAULT `'{}'` (role bindings, budgets, planner limits); `status_reason VARCHAR(128)` nullable; `state_version INTEGER` NOT NULL DEFAULT `0`; `lease_owner VARCHAR(64)` nullable; `heartbeat_at DATETIME` nullable; `archived_at DATETIME` nullable; `client_request_id VARCHAR(64)` nullable; `tokens_used INTEGER` NOT NULL DEFAULT `0`; `cost_usd REAL` nullable; `token_budget INTEGER` nullable; `cost_budget_usd REAL` nullable; `time_budget_s INTEGER` nullable` | `UNIQUE(client_request_id)` (partial unique index where `client_request_id IS NOT NULL`); index `(status, archived_at)`; `mode` values `recon`/`guided`/`auto`; existing `status` column stores task lifecycle (`draft`, `queued`, `starting`, `running`, `pausing`, `paused`, `stopping`, `completed`, `stopped`, `failed`, `interrupted`). |
| `asset_nodes` | `company VARCHAR(256)` NOT NULL DEFAULT `''`; `in_scope BOOLEAN` NOT NULL DEFAULT `1`; `canonical_value VARCHAR(512)` NOT NULL (or `value` stored canonical and raw preserved in `metadata.raw_value`, pick one and enforce in code: store canonical in `value`, raw original in `metadata_json['raw_value']`); `last_seen_at DATETIME` nullable | Replace unique `uq_asset_nodes_type_value` with `UNIQUE(company, node_type, value)` (drop old index in batch migration and create new); expand `node_type` allowed values in code to `('root_domain', 'subdomain', 'domain', 'ip', 'host', 'port', 'service', 'app', 'endpoint', 'url')` (keep `'credential'` out of new inserts; legacy values migrated or left readable). Index `(company, node_type)`. |
| `asset_edges` | `company VARCHAR(256)` NOT NULL DEFAULT `''` | Keep `UNIQUE(src_id, dst_id, edge_type)`. Index `(src_id)` and `(dst_id)` already exist via FK indexes (ensure explicit indexes exist on both columns for fast reverse lookups). |
| `goals` | `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE CASCADE (nullable for pre-existing legacy rows, set NOT NULL for new writes via app validation); `priority INTEGER` NOT NULL DEFAULT `5`; `proven_at DATETIME` nullable; `proven_by JSON` nullable (`{"finding_ids": [...], "evidence_ids": [...]}`); `position INTEGER` NOT NULL DEFAULT `0` | Index `(engagement_id, status)`; `parent_id` self-FK already exists. |
| `intents` | `lease_expires_at DATETIME` nullable; `heartbeat_at DATETIME` nullable; `completed_summary TEXT` nullable | Index `(engagement_id, status, priority, created_at)` covering claim subquery; `engagement_id` NOT NULL enforced in app for new task intents. |
| `facts` | `retracted_at DATETIME` nullable; `retracted_by VARCHAR(128)` nullable; `superseded_by_id VARCHAR(36)` FK `facts.id` ON DELETE SET NULL nullable; `importance INTEGER` NOT NULL DEFAULT `5` | Active-fact predicate: `retracted_at IS NULL`. Index `(engagement_id, retracted_at)`. |
| `findings` | `vuln_type VARCHAR(64)` nullable; `remediation TEXT` nullable; `reproduction_steps TEXT` nullable; `cvss_score REAL` nullable; `retest_status VARCHAR(24)` nullable (`fixed`/`still_reproducible`/`cannot_confirm`); `standalone_note TEXT` nullable (for standalone chat findings with `engagement_id=NULL`) | Index `(status, severity)`; index `(engagement_id, status)`; `engagement_id=NULL` denotes standalone finding (unassigned group). |
| `evidence` | `artifact_id VARCHAR(36)` FK `artifacts.id` ON DELETE SET NULL nullable (link full body artifact instead of only preview); `traffic_interaction_id INTEGER` FK `traffic_interactions.id` ON DELETE SET NULL nullable (direct HTTP evidence reference); `contains_sensitive BOOLEAN` NOT NULL DEFAULT `0` | Existing `sha256`, `source`, `acquired_at` provenance rules preserved: `verify_finding` still refuses rows missing `sha256`/`source`/`acquired_at`. |
| `tool_executions` | `artifact_id VARCHAR(36)` FK `artifacts.id` ON DELETE SET NULL nullable (combined/stdout artifact); `sandbox_id VARCHAR(64)` nullable; `args_display TEXT` nullable (redacted command preview for table); `target_summary VARCHAR(512)` nullable | Index `(engagement_id, created_at)` via join or add `engagement_id` column directly to `tool_executions` for fast per-task queries without joining intents. **Add `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE SET NULL nullable + index `(engagement_id, created_at)`.** |
| `tool_approvals` | `engagement_id VARCHAR(36)` nullable + index; `safety_class VARCHAR(24)` nullable; `expires_at DATETIME` nullable (reserved, default NULL = never auto-expire); `decided_via VARCHAR(16)` nullable (`ui`/`policy`/`cancel`/`recovery`) | Partial index `WHERE status='pending'` on `status` for fast global badge count and inbox. |
| `llm_profiles` | `provider_type VARCHAR(32)` NOT NULL DEFAULT `'openai_compatible'`; `protocol VARCHAR(32)` NOT NULL DEFAULT `'openai_chat'` (legacy `openai`/`anthropic` aliases normalized in app); `auth_method VARCHAR(32)` NOT NULL DEFAULT `'none'`; `reasoning_effort VARCHAR(16)` nullable; `reasoning_budget_tokens INTEGER` nullable; `timeout_s` default `300.0`; `max_concurrent` default `0` (0 = unlimited); `api_key_ciphertext TEXT` nullable; `api_key_nonce TEXT` nullable; `api_key_last4 VARCHAR(8)` nullable; `is_default BOOLEAN` NOT NULL DEFAULT `0`; `is_planner_default BOOLEAN` NOT NULL DEFAULT `0`; `is_worker_default BOOLEAN` NOT NULL DEFAULT `0`; `enabled BOOLEAN` NOT NULL DEFAULT `1` | If migrating from older local rows, legacy `api_key_env` preserved as fallback lookup at runtime. Partial unique index on `is_default=1` and `is_planner_default=1` and `is_worker_default=1` via SQLite partial unique indexes (`CREATE UNIQUE INDEX ... ON llm_profiles(is_default) WHERE is_default = 1`). |
| `llm_usage_events` | `engagement_id VARCHAR(36)` nullable + index; `role VARCHAR(32)` nullable; `cache_read_tokens INTEGER` NOT NULL DEFAULT `0`; `llm_call_id VARCHAR(36)` nullable + index | Keep `cost_usd` nullable (unknown cost never shown as 0). |

### 7.3 New tables added in migration `0002` (and immediate follow-ups)

| Table | Columns (type, nullability, defaults) | Keys, FKs, indexes, purpose |
|---|---|---|
| `exploration_edges` | Exists from `0001_sqlite_baseline`: `id` PK, `engagement_id` NOT NULL FK CASCADE, `src_type`, `src_id`, `dst_type`, `dst_id`, `relation`, `created_at` | Already has `UNIQUE(src_type, src_id, dst_type, dst_id, relation)` and engagement/relation indexes. Relations `spawns`, `derived_from`, `yields`, `proves`; node types `goal`, `intent`, `fact`, `finding`. No DB FK on polymorphic `src_id`/`dst_id` (validated in `db/graph.py` transaction with engagement check). |
| `intent_assets`, `fact_assets`, `finding_assets` | Exist from `0001_sqlite_baseline`: composite PK `(parent_id, asset_node_id)` + `created_at`, FKs `ON DELETE CASCADE` | Already tested. Add explicit reverse index `asset_node_id` on each (`CREATE INDEX ix_intent_assets_asset ON intent_assets(asset_node_id)` etc.) for asset-to-exploration lookups without full table scan. |
| `artifacts` | `id VARCHAR(36)` PK; `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE CASCADE nullable; `kind VARCHAR(32)` NOT NULL; `filename VARCHAR(512)` nullable; `mime_type VARCHAR(128)` NOT NULL DEFAULT `'application/octet-stream'`; `sha256 VARCHAR(64)` NOT NULL; `size_bytes INTEGER` NOT NULL; `compressed_size INTEGER` nullable; `encoding VARCHAR(16)` NOT NULL DEFAULT `'identity'` (`identity` or `zlib`); `storage VARCHAR(16)` NOT NULL (`db` or `volume`); `storage_uri TEXT` nullable (volume-relative path only); `contains_sensitive BOOLEAN` NOT NULL DEFAULT `0`; `redacted BOOLEAN` NOT NULL DEFAULT `0`; `retention_class VARCHAR(16)` NOT NULL DEFAULT `'standard'`; `created_at DATETIME` NOT NULL | Indexes `(engagement_id, created_at)`, `(sha256)`. Stores metadata + integrity hash for every full output body, traffic body, report file, and image. |
| `artifact_blobs` | `artifact_id VARCHAR(36)` PK + FK `artifacts.id` ON DELETE CASCADE; `data BLOB` NOT NULL | Holds compressed/raw content for `storage='db'` artifacts (threshold in 7.6). Split table keeps main `artifacts` list queries lightweight without touching BLOB pages. |
| `finding_evidence` | `finding_id VARCHAR(36)` FK `findings.id` ON DELETE CASCADE PK part 1; `evidence_id VARCHAR(36)` FK `evidence.id` ON DELETE CASCADE PK part 2; `created_at DATETIME` NOT NULL | Composite PK `(finding_id, evidence_id)`; reverse index on `evidence_id`. M:N evidence links while keeping legacy `evidence.finding_id` populated for backcompat. |
| `worker_steps` | `id INTEGER PRIMARY KEY AUTOINCREMENT`; `engagement_id VARCHAR(36)` FK nullable; `intent_id VARCHAR(36)` FK `intents.id` ON DELETE CASCADE nullable; `session_id VARCHAR(36)` FK `chat_sessions.id` ON DELETE CASCADE nullable; `run_id VARCHAR(36)` nullable; `step_index INTEGER` NOT NULL; `kind VARCHAR(24)` NOT NULL (`tool_call`, `tool_result`, `assistant_note`, `system`, `verdict`); `tool_name VARCHAR(128)` nullable; `summary TEXT` nullable; `artifact_id VARCHAR(36)` FK `artifacts.id` nullable; `args_digest VARCHAR(64)` nullable; `duration_ms REAL` nullable; `metadata JSON` NOT NULL DEFAULT `'{}'`; `created_at DATETIME` NOT NULL | Index `(intent_id, step_index)` unique when `intent_id` non-null (partial unique index `WHERE intent_id IS NOT NULL`); index `(session_id, id)`; index `(engagement_id, id)`. Append-only per-step execution trace for traces UI and cross-worker search. |
| `task_plans` | `id VARCHAR(36)` PK; `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE CASCADE NOT NULL; `step_key VARCHAR(64)` NOT NULL; `position INTEGER` NOT NULL; `title VARCHAR(300)` NOT NULL; `status VARCHAR(24)` NOT NULL DEFAULT `'pending'` (`pending`, `in_progress`, `done`, `blocked`, `skipped`); `depends_on_keys JSON` NOT NULL DEFAULT `'[]'`; `intent_id VARCHAR(36)` FK `intents.id` ON DELETE SET NULL nullable; `completed_fact_ids JSON` NOT NULL DEFAULT `'[]'`; `created_at`, `updated_at` | Unique `(engagement_id, step_key)`; index `(engagement_id, position)`. Persistent planner shared todolist. |
| `chat_sessions` | `id VARCHAR(36)` PK; `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE SET NULL nullable; `kind VARCHAR(16)` NOT NULL (`task`, `standalone`, `retest`); `title VARCHAR(256)` NOT NULL DEFAULT `'New chat'`; `mode VARCHAR(16)` NOT NULL DEFAULT `'guided'`; `llm_profile_id VARCHAR(64)` FK `llm_profiles.id` ON DELETE SET NULL nullable; `sandbox_id VARCHAR(128)` nullable; `archived BOOLEAN` NOT NULL DEFAULT `0`; `created_at`, `updated_at` | Index `(engagement_id, updated_at)`; index `(archived, updated_at)`. |
| `chat_messages` | `id INTEGER PRIMARY KEY AUTOINCREMENT`; `session_id VARCHAR(36)` FK `chat_sessions.id` ON DELETE CASCADE NOT NULL; `run_id VARCHAR(36)` nullable; `role VARCHAR(16)` NOT NULL (`user`, `assistant`, `tool`, `system`, `event`); `content TEXT` nullable; `payload JSON` NOT NULL DEFAULT `'{}'` (tool_calls, tool_call_id, evidence refs, steering card data); `created_at DATETIME` NOT NULL | Index `(session_id, id)` (monotonic `id` used for cursor pagination within a session). |
| `chat_runs` | `id VARCHAR(36)` PK; `session_id VARCHAR(36)` FK `chat_sessions.id` ON DELETE CASCADE NOT NULL; `status VARCHAR(16)` NOT NULL (`queued`, `running`, `completed`, `failed`, `cancelled`); `prompt_message_id INTEGER` nullable; `error TEXT` nullable; `started_at DATETIME` nullable; `finished_at DATETIME` nullable; `created_at DATETIME` NOT NULL | Partial unique index `uq_one_active_run_per_session` on `session_id` `WHERE status IN ('queued','running')` enforcing at most one active agent run per chat session at DB level (race-proof). |
| `activity_events` | `id INTEGER PRIMARY KEY AUTOINCREMENT` (global monotonic cursor for SSE replay); `engagement_id VARCHAR(36)` nullable + index; `session_id VARCHAR(36)` nullable + index; `kind VARCHAR(48)` NOT NULL; `actor VARCHAR(64)` NOT NULL DEFAULT `'system'`; `correlation_id VARCHAR(36)` nullable; `payload JSON` NOT NULL DEFAULT `'{}'`; `created_at DATETIME` NOT NULL | Indexes `(engagement_id, id)` and `(session_id, id)`. Written **inside the same transaction** as domain state changes (transactional outbox). Retention cleanup policy in 7.6. |
| `audit_log` | `id INTEGER PRIMARY KEY AUTOINCREMENT`; `actor VARCHAR(128)` NOT NULL; `action VARCHAR(64)` NOT NULL; `target_type VARCHAR(64)` nullable; `target_id VARCHAR(64)` nullable; `remote_ip VARCHAR(64)` nullable; `diff_json JSON` NOT NULL DEFAULT `'{}'` (already redacted); `correlation_id VARCHAR(36)` nullable; `created_at DATETIME` NOT NULL | Index `(created_at)` and `(action, created_at)`. Security and admin audit trail (login success/failure, setup, password change, scope edits, approval decisions, export of unredacted proof, LLM key changes, backup/restore). |
| `traffic_interactions` | `id INTEGER PRIMARY KEY AUTOINCREMENT`; `engagement_id VARCHAR(36)` nullable; `tool_execution_id VARCHAR(36)` FK `tool_executions.id` ON DELETE SET NULL nullable; `proxy_task_tag VARCHAR(64)` nullable (sandbox header `X-Mendicant-Task` or proxy-injected mapping by source container IP); `method VARCHAR(16)` NOT NULL; `scheme VARCHAR(8)` NOT NULL; `host VARCHAR(255)` NOT NULL; `port INTEGER` NOT NULL; `path TEXT` NOT NULL; `status_code INTEGER` nullable; `req_headers JSON` NOT NULL DEFAULT `'{}'`; `res_headers JSON` NOT NULL DEFAULT `'{}'`; `req_body_artifact_id VARCHAR(36)` FK `artifacts.id` nullable; `res_body_artifact_id VARCHAR(36)` FK `artifacts.id` nullable; `req_truncated BOOLEAN` NOT NULL DEFAULT `0`; `res_truncated BOOLEAN` NOT NULL DEFAULT `0`; `duration_ms REAL` nullable; `created_at DATETIME` NOT NULL | Indexes `(engagement_id, id)`, `(host, id)`, `(status_code)`, `(tool_execution_id)`. Bodies stored as `artifacts` (not giant TEXT columns in main row) for fast pagination. |
| `finding_retests` | `id VARCHAR(36)` PK; `finding_id VARCHAR(36)` FK `findings.id` ON DELETE CASCADE NOT NULL; `status VARCHAR(16)` NOT NULL (`running`, `completed`, `failed`, `cancelled`); `conclusion VARCHAR(24)` nullable (`still_reproducible`, `fixed`, `cannot_confirm`); `context_note TEXT` nullable; `constraints_text TEXT` nullable; `notes TEXT` nullable; `session_id VARCHAR(36)` FK `chat_sessions.id` ON DELETE SET NULL nullable; `run_id VARCHAR(36)` nullable; `llm_profile_id VARCHAR(64)` nullable; `evidence_ids JSON` NOT NULL DEFAULT `'[]'`; `created_at DATETIME` NOT NULL; `finished_at DATETIME` nullable | Index `(finding_id, created_at)`; partial unique index `WHERE status='running'` on `finding_id` preventing two simultaneous retests of the same finding (UI disables button while one is running). |
| `mcp_servers` | `id VARCHAR(36)` PK; `name VARCHAR(128)` UNIQUE NOT NULL; `transport VARCHAR(16)` NOT NULL (`stdio`/`http`); `command VARCHAR(512)` nullable; `args JSON` NOT NULL DEFAULT `'[]'`; `env_json JSON` NOT NULL DEFAULT `'{}'`; `url VARCHAR(1024)` nullable; `headers_ciphertext TEXT` nullable (encrypted sensitive headers); `env_ciphertext TEXT` nullable (encrypted secret env values; plain `env_json` only for non-secret keys); `enabled BOOLEAN` NOT NULL DEFAULT `1`; `task_scoped BOOLEAN` NOT NULL DEFAULT `0`; `trust VARCHAR(24)` NOT NULL DEFAULT `'unreviewed'`; `last_status VARCHAR(24)` NOT NULL DEFAULT `'stopped'`; `last_error TEXT` nullable; `tools_cache JSON` NOT NULL DEFAULT `'[]'`; `last_connected_at DATETIME` nullable; `created_at`, `updated_at` | `tools_cache` holds last `tools/list` result for catalog display; live session schemas always re-fetched on connect and validated. |
| `role_configs` | `role VARCHAR(32)` PK (`decomposer`, `planner`, `worker`, `main_agent`, `reporter`, `retester`); `system_prompt TEXT` NOT NULL; `prompt_is_custom BOOLEAN` NOT NULL DEFAULT `0`; `llm_profile_id VARCHAR(64)` FK `llm_profiles.id` ON DELETE SET NULL nullable; `max_steps INTEGER` nullable; `temperature REAL` nullable; `extra JSON` NOT NULL DEFAULT `'{}'`; `updated_at DATETIME` NOT NULL | Seeded from packaged default `.md` prompts on first init; UI Reset to default sets `system_prompt` back to packaged file and `prompt_is_custom=0`. |
| `custom_tools` | `id VARCHAR(36)` PK; `name VARCHAR(64)` UNIQUE NOT NULL (alphanumeric underscore); `description TEXT` NOT NULL; `category VARCHAR(64)` NOT NULL DEFAULT `'custom'`; `executable VARCHAR(255)` NOT NULL (sandbox binary name/path); `argv_template JSON` NOT NULL (tokens containing `{param}` placeholders only, never raw shell); `input_schema JSON` NOT NULL; `timeout_s REAL` NOT NULL DEFAULT `120`; `enabled BOOLEAN` NOT NULL DEFAULT `1`; `created_at`, `updated_at` | Executed in task sandbox container via argv array (no shell string concatenation). |
| `admin_users` | `id INTEGER PRIMARY KEY` (CHECK `id=1` for single-admin table); `username VARCHAR(64)` NOT NULL UNIQUE; `password_hash TEXT` NOT NULL; `token_version INTEGER` NOT NULL DEFAULT `1`; `created_at`, `updated_at` | Single row constraint `CHECK(id=1)`. Password hashes Argon2id via `argon2-cffi`. |
| `auth_sessions` | `token_hash VARCHAR(64)` PK (SHA-256 hex of 256-bit random session token); `user_id INTEGER` FK `admin_users.id` ON DELETE CASCADE; `csrf_secret VARCHAR(64)` NOT NULL; `token_version INTEGER` NOT NULL; `created_at DATETIME` NOT NULL; `expires_at DATETIME` NOT NULL; `last_seen_at DATETIME` nullable; `remote_ip VARCHAR(64)` nullable | Index `(expires_at)` for periodic cleanup. Raw token never stored in DB or logs; sent to browser only in `Set-Cookie` (`HttpOnly`, `Secure` when TLS detected or configured, `SameSite=Lax`). |
| `app_settings` | `key VARCHAR(64)` PK; `value_json JSON` NOT NULL; `is_secret BOOLEAN` NOT NULL DEFAULT `0` (secret values stored encrypted with same AEAD helper); `updated_at DATETIME` NOT NULL | Keys: `setup_token_hash`, `setup_token_expires_at`, `onboarding_complete`, `proxy_enabled`, `proxy_auto_bind`, `proxy_outbound`, `global_llm_profile_id`, `max_running_tasks`, `log_level`, `theme`, `budget_defaults_json`, `report_defaults_json`, `encryption_key_fingerprint`. |

### 7.4 FTS5 virtual tables and trigger rules

Create in Alembic migration when `_has_fts5(bind)` is true (verified true on Python 3.13 SQLite 3.55 and 3.12 SQLite 3.40):
- `facts_fts`: already in `0001` (`fact_id UNINDEXED`, `engagement_id UNINDEXED`, `statement`, `summary`), triggers `facts_ai`, `facts_ad`, `facts_au`. Must also update trigger on fact retraction to remove or retain with `retracted` UNINDEXED flag? Simpler: `search_facts` SQL joins `facts` on `facts.id = fact_id` and filters `facts.retracted_at IS NULL` so retracted facts never return even if indexed.
- `worker_steps_fts`: columns `summary`, `engagement_id UNINDEXED`, `intent_id UNINDEXED`, `kind UNINDEXED`, with external rowid mapping `worker_steps.rowid` and triggers `ws_ai`, `ws_ad`, `ws_au` mirroring insert/update/delete. Cross-worker search query joins back to `worker_steps` and filters `engagement_id = :current_task` and `intent_id != :self_intent_id` in SQL so FTS content from another engagement can never leak via search.
- Rebuild command: `POST /api/system/maintenance/reindex-fts` rebuilds FTS tables from base tables inside one transaction for recovery/maintenance.

### 7.5 Two-graph integrity, canonicalization, and exact coverage definition

**Asset canonicalization (`normalize_asset(node_type, raw_value) -> canonical_value`, pure Python, unit tested):**
- Trim whitespace. For URLs/schemes strip default ports (`:80` on http, `:443` on https) and lowercase hostname; preserve path case.
- Domains/hostnames: IDNA/ASCII lowercase, strip one trailing dot. Reject empty, whitespace-containing, or non-domain strings for domain types. Root domains derived from public-suffix-like rule or operator company root (simple deterministic rule: registrable domain approximation via last 2 labels or known 2-part TLD list `co.uk`, `com.au`, `co.jp`, etc. packaged list; root_domain nodes linked `root_domain -> subdomain` only for names ending `.` + root).
- IP literals: parsed with Python `ipaddress.ip_address` and stored as compressed string (`str(ip_obj)`), so `::ffff:10.0.0.1` or leading-zero forms normalize consistently.
- CIDR inputs: `str(ipaddress.ip_network(value, strict=False))` for network nodes/metadata.
- Every insertion sets `value = canonical`, `metadata_json["raw_value"] = original` (first seen), and `ON CONFLICT(company, node_type, value) DO UPDATE` merges `metadata_json` via `json_patch` and updates `last_seen_at`.

**Exploration lineage invariants:**
- Every `exploration_edges` write in same transaction verifies: `src` node exists and `dst` node exists, and for task-scoped types (`intent`, `fact`, `finding`) their `engagement_id` equals edge `engagement_id`; `goal` must belong to `goal.engagement_id == engagement_id` once goals `engagement_id` migration applied (strict after M1; legacy NULL `goal.engagement_id` rejected on new task writes).
- Edges never cross engagements (cross-engagement link raises `GraphScopeError` -> HTTP `409` or `403` at API depending on context).
- Duplicate identical edge is idempotent (`on_conflict_do_nothing`), never raises.

**Exact coverage formula (authoritative, replaces prototype formula in existing `db/graph.py`):**
For an engagement, an **anchored asset** is any `asset_node` appearing in `intent_assets` for an intent of this engagement OR `fact_assets` for a non-retracted fact of this engagement OR `finding_assets` for a non-retracted finding of this engagement, OR explicitly tagged in `engagement_assets(engagement_id, asset_node_id)` scope/import table.
- Add **`engagement_assets`** table (`engagement_id` FK CASCADE PK part 1, `asset_node_id` FK CASCADE PK part 2, `source` (`manual`, `import`, `scope_rule`, `agent`), `in_scope BOOLEAN DEFAULT 1`, `first_seen_at`) so discovered or imported in-scope assets are counted in the denominator **even before they are anchored to an intent or finding**. Without this table, coverage denominator would only count already-anchored assets and inflate to 100% after one scan. Critical design requirement.
- Per-asset counters: `completed_intents`, `facts` (non-retracted), `verified_findings`, `candidate_findings`, `traffic_count` (HTTP records matching this asset host/IP or explicit link).
- Per-asset `state`:
  - `tested`: `completed_intents > 0 OR facts > 0 OR verified_findings > 0`.
  - `in_progress`: not `tested` AND `running_or_queued_anchored_intents > 0`.
  - `untested`: otherwise.
- Task coverage summary: `in_scope_total`, `tested_count`, `in_progress_count`, `untested_count`, `coverage_pct = round(100.0 * tested_count / in_scope_total, 1)` (0.0 when `in_scope_total == 0`, with UI label "No scoped assets yet"). Assets outside scope (`in_scope=false` observed out-of-scope neighbors) excluded from denominator and shown separately as "Observed out-of-scope (not targeted)".

**Recursive CTE graph queries:**
- Asset subtree (`asset_edges` directed `src_id -> dst_id`): recursive CTE with columns `(asset_id, depth, path)` where `path` is `',' || start_id || ','` style delimited UUID string and recursive step condition `instr(walk.path, asset_id) = 0` plus `depth < max_depth` (default 12) -> **cycle-proof** traversal even if a model inserts a cyclic edge (`domain -> service -> domain`).
- Exploration descendants (`exploration_edges` where `relation IN ('spawns','derived_from','yields','proves')`, filterable by `relations` list): recursive CTE with `path` cycle guard `instr(path, dst_id) = 0` and `max_depth` default 24. Returns minimal depth per node (`MIN(depth)` grouped by `node_type, node_id`) plus edge list restricted to returned node set for React Flow rendering.
- Performance target: both recursive CTE queries complete in <30 ms on a fixture DB of 10,000 nodes and 30,000 edges (verified by an automated benchmark unit test).

### 7.6 Artifacts storage thresholds, retention, and database size control

- **Artifact size and storage policy:**
  - Compute `raw_bytes`, `sha256` over **raw uncompressed bytes** (hash matches original tool output!), compress with zlib level 6 for text-like bodies.
  - If compressed size `<= 512 KB` AND total raw size `<= 8 MB`: store in `artifact_blobs` (`storage='db'`). This keeps small command outputs and typical HTTP bodies self-contained inside the `.db` file for easy backup.
  - Otherwise: write atomically to workspace volume path `/data/workspaces/<engagement_id or '_standalone'>/artifacts/<sha256[:2]>/<artifact_uuid>.zst-or-zlib` (write temp file then `os.rename`), set `storage='volume'`, `storage_uri` relative path, verify `sha256` on read and serve with `Content-Disposition` safe filename. Never store arbitrary user-supplied `storage_uri` in DB from model tools; paths only generated by code.
- **HTTP body capture cap:** MITM proxy captures up to `MAX_TRAFFIC_BODY_BYTES` (default 2 MB per request and 2 MB per response, configurable). Beyond cap stream passes through to client unimpeded while recorded body is truncated with `req_truncated`/`res_truncated = true`. Full binary bodies (images/archives) over 256 KB default to storing metadata + sha256 + first 64 KB preview unless operator enables `capture_binary_bodies` in proxy settings (prevents multi-GB downloads filling disk).
- **Retention classes:** `ephemeral` (auto-deletable via task maintenance), `standard` (default), `regulated` (never auto-cleaned). Manual "Purge ephemeral data" action per task deletes only `retention_class='ephemeral'` artifacts and `activity_events` older than N days of specified kind (never findings/evidence linked to verified findings).
- **`activity_events` compaction:** domain state changes create compact event rows (`tool_started`/`tool_finished` with step IDs and 200-char summaries rather than full bodies). Chat token deltas are coalesced every 200 ms as specified. Background janitor every hour deletes `activity_events` older than 30 days ONLY when `kind` is volatile UI-only kind (`chat.delta_batch`, `metrics.tick`) and never deletes `audit_log` or events referenced by active views; full history remains in `tool_executions`/`worker_steps`/`chat_messages`.

### 7.7 Transactional outbox and SSE replay (SQLite-friendly)

Because SQLite has no `LISTEN/NOTIFY` and only one writer process is allowed, event delivery uses a **transactional outbox inside SQLite** plus in-process wakeup:
1. Any state-changing service function writes domain rows AND inserts 0..N rows into `activity_events` **within the same SQLite transaction**.
2. After commit, a post-commit hook wakes an in-process `asyncio.Condition` (`_event_cond.notify_all()`). No `activity_events` row is ever announced for a rolled-back transaction.
3. Each SSE connection loop waits on either:
   - notification from `_event_cond` (near-instant wakeup, <20 ms typical), OR
   - a 2-second timeout fallback (catches any out-of-process or missed notification).
4. On wakeup it runs a short read query `SELECT id, engagement_id, session_id, kind, actor, payload, created_at FROM activity_events WHERE id > :last_sent_id AND (<scope_filter>) ORDER BY id ASC LIMIT 500` and writes SSE frames with `id: <id>` header (so browser `EventSource` automatically sends `Last-Event-ID` header on reconnect).
5. On new SSE connect: server uses `Last-Event-ID` header if present, else query param `last_event_id` if supplied, else starts from current `MAX(id)` (live-only tail unless client requests replay). If `last_sent_id` is older than `MIN(id)` in `activity_events` (compacted away), server emits SSE event `event: resync` `data: {"reason":"history_gap"}` before resuming from latest so frontend refetches full page state cleanly. That `resync` contract is required so client can never silently display stale data after a gap.

### 7.8 SQLite online backup and pre-migration safety

- **Never copy `mendicant.db` with `cp` while server is running** (committed pages can live in `-wal`). All backups use SQLite's online backup API (`sqlite3.Connection.backup` executed via `asyncio.to_thread` against a separate read/write connection or dedicated short connection) which produces a consistent standalone `.db` file with WAL checkpointed into it.
- **Automatic pre-migration snapshot:** before `alembic upgrade head` when `alembic_version` table exists and current version != head, run online `.backup` into `/data/backups/pre-migrate-<version_from>-to-<version_to>-<utc>.db` first. If backup fails, abort migration and abort startup (never run DDL without verified pre-migration backup when disk full or permission error occurs).
- **Full backup bundle (`POST /api/system/backup` and `./backup.sh`):**
  - Uses `.backup` to produce `mendicant.db` snapshot inside staging directory.
  - Archives workspace volumes via Docker volume helper container (`docker run --rm -v <ws_vol>:/ro:ro -v <staging>:/out alpine tar ...` via `sandbox-manager`, read-only mount into helper) or reads workspace files through controlled backend paths into tar stream. Include `proxy-data` CA files optionally (toggle include CA keys, default false unless operator checks include CA).
  - Writes `manifest.json` (app version, Alembic head, created timestamp, file list with sha256 and byte sizes) and `SHA256SUMS`, zips into `/data/backups/mendicant-backup-<UTC>.zip`, returns artifact download URL.
- **Restore procedure (`./restore.sh` or Settings -> Restore):**
  1. Operator uploads backup zip or selects existing file and types task/system confirmation string.
  2. `app` verifies zip member paths (reject absolute paths or `..` traversal in zip entries -> Zip Slip protection) and sha256 hashes against manifest, verifies `mendicant.db` passes `PRAGMA integrity_check` = `ok` and `alembic_version` revision exists in current code (if backup schema is older than code, allow restore to staging file then run Alembic upgrade after swap).
  3. Puts `app` into `maintenance` mode (stops all TaskEngines and sandbox execs, blocks non-health/non-restore API requests with 503 `maintenance`), closes SQLAlchemy engine connections.
  4. Renames current `/data/mendicant.db` to `/data/mendicant.pre-restore-<ts>.db` (safety copy), moves validated `mendicant.db` into place, runs Alembic `upgrade head`, runs `PRAGMA integrity_check` and `foreign_key_check` -> if either fails, automatically rolls back file rename to safety copy and exits non-zero (Compose `restart: unless-stopped` brings up previous DB safely).
  5. Exits process cleanly so Docker `restart: unless-stopped` restarts `app` with clean in-memory state. Health endpoint reflects maintenance/starting until ready.

---

## 8. HTTP API and real-time event contract

### 8.1 Conventions

- Base URL: same origin (`http://127.0.0.1:8787`), REST prefix `/api`. All responses `application/json` except file downloads and SSE.
- Authentication: cookie `mendicant_session` containing 32-byte URL-safe random token. DB stores only SHA-256 hash. On login/creation set `Set-Cookie: mendicant_session=...; HttpOnly; Path=/; SameSite=Lax; Max-Age=604800` (add `Secure` when request scheme is `https` or `X-Forwarded-Proto` is `https` from trusted proxy config). Cookie expiry 7 days rolling (extended on activity at most once per hour). On logout or password change, token hash deleted or `token_version` incremented.
- CSRF: double-submit secret. Login and `/setup` responses set second cookie `mendicant_csrf` (NOT HttpOnly, readable by JS, `SameSite=Lax`) and return `csrf_token` in JSON. Every mutating request (`POST`, `PUT`, `PATCH`, `DELETE`) under `/api` (except `/api/auth/login` and `/api/setup`, which are protected by origin check + rate limit + token) must send header `X-CSRF-Token` matching both cookie value and server-side `csrf_secret` binding for that session. Also reject cross-origin `Origin` header not matching configured public origin/host.
- Request body limit: default max 2 MB JSON (`Content-Length` checked before read); file uploads and workspace imports up to 50 MB via streaming multipart; proxy ingest bodies capped separately. Exceeding limits returns `413`.
- Error envelope (consistent across all endpoints):
  `{"error": {"code": "scope_required", "message": "Human readable summary", "details": {"field": "scope"}}}` with appropriate HTTP status: `400` validation/input, `401` unauthenticated/expired session, `403` CSRF/forbidden action, `404` missing resource, `409` state/version/duplicate conflict, `413` too large, `422` schema validation error (normalized from FastAPI default detail format into envelope via exception handler), `429` rate limited (with `Retry-After` header), `500` unexpected (correlation ID returned, stack trace only in server logs).
- Pagination: list endpoints accept `limit` (default 50, max 200) and `offset` (default 0) and return `{"items": [...], "total": N, "limit": L, "offset": O}`. Cursor variant `before_id` supported on `chat_messages` and `activity_events` for infinite scroll. Filters and sort keys whitelisted per endpoint (never pass user strings as raw column names).
- Idempotency: `POST /api/tasks` and `POST /api/findings/{id}/retest` accept `Idempotency-Key` header or body `client_request_id` (string <=64 chars). Stored as unique column on `engagements` (and `client_request_id` column added to `finding_retests` with unique partial index). Duplicate request with same key returns original resource with HTTP `200` instead of creating a second row.
- Concurrency control: `PATCH` on tasks, findings, goals, MCP servers, LLM profiles, and role configs accepts `expected_version` or `updated_at` precondition when provided and returns `409` if record changed since client loaded it (prevents silent overwrite in two tabs).
- Correlation ID: middleware generates or passes safe `X-Correlation-ID` (validated `[A-Za-z0-9-]{8,64}` or UUID; otherwise generated `uuid4().hex`) returned in response headers and attached to logs/audit rows.

### 8.2 Route inventory (all non-exempt routes require authenticated session)

#### Health, setup, and auth

| Method & path | Auth | Request -> response summary |
|---|---|---|
| `GET /api/health` | Public (no auth) | Liveness only: `{"status":"ok"}` HTTP 200. Reveals no DB path, version detail, or secrets. |
| `GET /api/ready` | Localhost/proxy internal or public minimal | `{"ready": true, "db": "ok", "alembic_at_head": true, "single_instance_lock": true}` HTTP 200 else 503 `{"ready": false}`. Used by healthchecks. |
| `GET /api/setup/status` | Public | `{"setup_required": bool, "setup_token_required": bool}` (never returns token itself). |
| `POST /api/setup` | Public, rate limited 5/min | Body `{token, username, password}` -> verifies Argon2/bcrypt/hash of setup token from `app_settings` and expiry -> creates admin row (`id=1`), hashes password Argon2id, sets `setup_token_hash=NULL`, `onboarding_complete=true`, creates `auth_sessions` row and sets cookies -> `200 {user, csrf_token}`. Fails 403 on wrong token, 409 if already set up. |
| `POST /api/auth/login` | Public, rate limited | Body `{username, password}` -> verifies Argon2id (constant-time verify; runs dummy hash check when user missing to blunt timing enumeration), checks `token_version`, creates session -> `200 {user, csrf_token}` + cookies. Uniform `401 invalid_credentials` on wrong user or password. |
| `POST /api/auth/logout` | Authenticated + CSRF | Deletes current `auth_sessions` row, clears cookies -> `204`. |
| `GET /api/auth/me` | Authenticated | `{"username": ..., "token_version": ..., "setup_complete": true, "csrf_token": ...}`. |
| `POST /api/auth/password` | Authenticated + CSRF | `{current_password, new_password}` -> verifies current, enforces min 12 chars, rehashes, increments `token_version`, deletes all `auth_sessions` for user and issues one fresh session for current browser -> `200`. Audit row written. |
| `GET /internal/traffic/ingest` -> `POST /internal/traffic/ingest` | Internal bearer `MENDICANT_INTERNAL_TOKEN` only (reject browser Origin header on `/internal/*` routes and check token; not exposed on public CORS) | Proxy container posts `{task_tag, source_ip, batch: [traffic_item...]}` -> resolves `engagement_id` via `sandbox_id`/`task_tag`/container source IP mapping registered by `TaskManager` -> inserts `traffic_interactions` + body `artifacts`/`artifact_blobs` in short transaction -> writes `traffic.recorded` activity event (coalesced per batch so 1 event per batch rather than per packet) -> returns `{inserted: N, ids: [...]}`. Unauthenticated request -> 401. |

#### Dashboard and SSE events

| Method & path | Purpose |
|---|---|
| `GET /api/dashboard/summary` | Single aggregated call: `active_tasks` (`running`, `paused`, `completed_today`, `total_non_archived`), `confirmed_findings` (`total` verified + `critical/high/medium/low` counts + `pending` candidates), `asset_nodes` (total + in-scope), `tool_executions` (count last 24h and total), `token_usage` (`input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_hit_rate_pct`, `cost_usd` nullable -> formatted `unknown` in UI), `token_series` (daily buckets for selectable range `7d`/`30d`/`90d`, optional `profile_id` filter), `top_findings` (top 6 recent verified findings), `recent_activity` (latest 30 `activity_events` of dashboard-worthy kinds). Avoids frontend waterfall of 8 requests. |

**SSE endpoint: `GET /api/events`**
- Query params: `engagement_id` (optional UUID; omit for global stream across all tasks and standalone sessions), `session_id` (optional chat filter), `last_event_id` (optional integer, fallback to `Last-Event-ID` header).
- Auth: session cookie (EventSource sends cookies same-origin automatically). CSRF not required for GET SSE. Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `Connection: keep-alive`, `X-Accel-Buffering: no` (disables Nginx proxy buffering), plus reverse proxy setting `proxy_buffering off`.
- Frame format:
  ```
  id: 10482
  event: tool_finished
  data: {"id":10482,"kind":"tool_finished","engagement_id":"...","actor":"worker:2","created_at":"...","payload":{"tool_name":"nmap","exit_status":0,"duration_ms":812.4,"summary":"..."}}
  ```
- Heartbeat comment `: ping <ts>\n\n` every 15 seconds so reverse proxies and browsers detect dead connections.
- `event: resync` emitted when requested `Last-Event-ID` is older than retained `activity_events` (client must invalidate queries and refetch full state via REST).

#### Tasks, scope, goals, plans, intents

| Method & path | Purpose / notes |
|---|---|
| `GET /api/tasks` | Filters: `status`, `archived` (default `false`), `q` (name/description/objective/ID), `company`, `sort` (`updated_at`, `created_at`, `priority`), pagination. Each item includes computed `coverage` (`tested`/`total`/`pct`), `findings_counts` (`critical/high/medium/low`, verified only plus candidate count), active worker count. |
| `POST /api/tasks` | Body schema `TaskCreate`: `name` (1..200), `company` optional, `objective` (1..5000), `rules_of_engagement` optional, `mode` (`recon`/`guided`/`auto`, default `guided`), `scope` (`allowed_networks`, `allowed_domains`, `denied_targets`, `allowed_ports`, `starts_at`, `ends_at`), `concurrency` (1..16, default 3), `network_mode` (`bridge_egress` or `proxy_only`, default `bridge_egress`), `autonomy_acknowledged` (required boolean `true` when `mode='auto'`), `config` (`role_bindings`, `max_new_intents_per_wake`, `always_ask_categories`, budgets). Validates CIDRs/domains with `EngagementScope`; if `auto` and `autonomy_acknowledged` is false -> 400. Idempotency via `client_request_id` or `Idempotency-Key`. Initial status `draft`. |
| `GET /api/tasks/{id}` | Full task row + computed `coverage` + `findings_counts` + `sandbox` info (`state`, `image`, `container_id_short`, `workspace_volume`) + `active_runs` summary. |
| `PATCH /api/tasks/{id}` | Edit name, objective, RoE, concurrency (when changed while running applies to worker pool scale dynamically), budgets, role bindings, notes. Scope changes use dedicated `/scope` endpoint (below). Writes audit log. |
| `DELETE /api/tasks/{id}` | Body `{confirm_name: string, delete_workspace: bool=false, delete_findings: bool=false}` -> must type exact task name. Refuses if status `running` (must stop first). Default soft/archive or hard delete explicit `purge=true`: hard delete cascades SQL rows and optionally removes sandbox container+volume via `sandbox-manager`. Audit logged. |
| `POST /api/tasks/{id}/start` | Starts sandbox + engine (idempotent if running -> 200). Returns updated task. |
| `POST /api/tasks/{id}/pause` | Graceful drain to `paused` -> returns current state (200). |
| `POST /api/tasks/{id}/resume` | Body `{clear_emergency_stop: bool=false}` -> resumes to `running`. |
| `POST /api/tasks/{id}/stop` | Cancels running loops and active tool execs, stops sandbox container -> `stopped`. |
| `POST /api/tasks/{id}/emergency-stop` | Immediate policy stop flag set synchronously + persisted `policy_stopped=true` + status `stopped`/`paused` reason `emergency_stop`. Always succeeds fast (<100 ms response). |
| `POST /api/tasks/{id}/complete` | Operator marks complete (`status_reason="operator_completed"`). |
| `POST /api/tasks/{id}/reopen` | Reopens `completed`/`stopped`/`interrupted` task back to `queued`/`running`. |
| `POST /api/tasks/{id}/archive` / `POST /api/tasks/{id}/unarchive` | Archive hides from active lists, optionally stops/removes sandbox container while keeping volume and DB data. |
| `GET /api/tasks/{id}/scope` / `PUT /api/tasks/{id}/scope` | Get/validate/replace scope. `PUT` body `{scope: {...}, expected_state_version?: int}`: validated via `EngagementScope` + time window order check (`ends_at > starts_at`). While task `running`: applies in place to shared `EngagementScope`, bumps `PolicyCenter.revision` and writes new revision into task row in one transaction, causing outstanding approvals under old revision to fail `assert_executable` (`StaleApproval`) -> returns `{applied: true, policy_revision: N, invalidated_approvals: K}`. Writes `audit_log` row with redacted before/after diff. |
| `GET /api/tasks/{id}/overview` | Summary bundle: coverage, goals summary list, active intents (limit 20), `task_plans` steps, recent facts (20), budget usage (`tokens_used`/`token_budget`, `cost_usd`/`cost_budget_usd`, elapsed time), sandbox status, queue counts (`queued`/`running`/`interrupted`/`failed`). |
| `GET /api/tasks/{id}/graph/exploration` | Returns `{nodes:[{id,type,label,status,depth_hint}], edges:[{src,dst,relation}]}` (React Flow ready format) with optional `root_type`/`root_id` subtree filter via recursive CTE. Bounded max 2,000 nodes per response (paginated/subgraph link beyond). |
| `GET /api/tasks/{id}/graph/assets` | Returns scoped/anchored asset nodes and `asset_edges` relevant to this task (`asset_nodes` anchored or linked via `engagement_assets`/`in_scope`), each node carrying `state` (`tested`/`in_progress`/`untested`/`out_of_scope`) for React Flow color coding. |
| `GET /api/tasks/{id}/coverage` | Per-asset coverage table + summary counts per formula in 7.5. |
| `GET /api/tasks/{id}/goals` / `POST /api/tasks/{id}/goals` | List Goal DAG / manually add goal (`title`, `description`, `completion_criteria`, `parent_id` with depth check). Manual goal also creates `spawns` edge from parent goal or root. |
| `GET/PATCH /api/goals/{id}` | View/update goal title, description, criteria, status (`active`/`paused`/`retracted`; manual retraction cascades optional `retract_open_intents=true`). |
| `POST /api/goals/{id}/prove` | Operator-verified goal completion with `evidence_ids` (validated same engagement) -> sets `proven`, records provenance. |
| `GET /api/tasks/{id}/plan` / `PATCH /api/tasks/{id}/plan/{step_key}` | View/edit planner todolist manually (operator can mark step `skipped`, reorder `position`, or edit title; bumps `graph_change_seq` to wake planner with operator change). |
| `GET /api/tasks/{id}/intents` / `POST /api/tasks/{id}/intents` | List intents (filter status, goal, text search) / operator manually injects new intent (`instruction`, `priority`, `asset_ids`, `allowed_mcp_categories`, `skill_tags`, `goal_id?`). Emits graph-change wake. |
| `GET /api/intents/{id}` | Detail: intent fields, anchored assets, `worker_steps` summary timeline, `worker` status, linked findings and evidence IDs, failure `error`. |
| `POST /api/intents/{id}/requeue-as-new` | Creates a **new** `queued` intent with same instruction/scope links and lineage `spawns` edge from original plus `metadata.manual_retry_of`. Never mutates an `interrupted` row back into execution silently. |

#### Graph facts, assets, imports, and traces

| Method & path | Purpose |
|---|---|
| `GET /api/tasks/{id}/facts` / `POST /api/tasks/{id}/facts` | List facts (include `include_retracted` default false, search via `q` using FTS5) / operator manually records a fact (`statement`, `summary`, `asset_ids`, `source_intent_id?`) -> creates `fact` + anchors, writes event. |
| `POST /api/facts/{id}/retract` | Retract a fact with `reason` (`retracted_at`, `retracted_by`), never hard-delete audit history. |
| `GET /api/assets` | Global asset query with filters `company`, `node_type`, `in_scope`, `q` (canonical value substring), pagination. |
| `GET /api/assets/{id}` | Asset node detail: metadata, reverse asset edges (parents/children), back-referenced intents/facts/findings across engagements where user queries (single admin) or filtered by `engagement_id` param, plus recent HTTP traffic matching this asset. |
| `PATCH /api/assets/{id}` | Update `company`, `in_scope` flag, operator notes in `metadata` (`notes` key). Audit logged. |
| `POST /api/assets/import` | Multipart upload or JSON body `{task_id?, company, format: 'nmap_xml'|'burp_xml'|'nuclei_jsonl'|'csv'|'json', content}` -> parses safely (`defusedxml` for XML so XXE external entities are rejected/disabled, CSV `csv` module, JSONL line-by-line with per-line error report), canonicalizes assets, upserts `asset_nodes`/`asset_edges` and `engagement_assets` (`in_scope` computed against task scope if `task_id` given; assets outside scope imported with `in_scope=false` and counted reported). Returns `{created_assets, updated_assets, edges_created, skipped_out_of_scope, warnings: [...]}`. |
| `POST /api/tasks/{id}/assets` | Manually add/anchor asset to task scope (`asset_id` or `node_type`+`value`, `in_scope` bool -> inserts into `engagement_assets`). |
| `GET /api/tasks/{id}/traces` | Query `worker_steps` filtered by `intent_id`, `kind`, `worker_id` (in metadata or join), search `q` (FTS5). Returns step summaries + artifact links. |
| `GET /api/tasks/{id}/traces/search?q=...` | Cross-worker trace search (`search_all_worker_traces` equivalent for UI): searches `worker_steps_fts` within task excluding nothing (UI shows all workers) with snippet highlight and `intent_id` jump links. |

#### Findings, evidence, verification, retests, exports

| Method & path | Purpose |
|---|---|
| `GET /api/findings` | Global query: `severity` (comma list `critical,high`), `status` (`candidate`, `pending`, `verified`, `retracted`), `retest_status`, `vuln_type`, `task_id` (also accepts `task_id=standalone` for `engagement_id IS NULL`), `asset_id` (via `finding_assets`), `q` (title/description search). `group_by` = `none` (default), `task`, or `asset` (returns grouped envelope `groups: [{key, label, count, items}]` or client groups flat paginated list; specify `group_by` returns grouped buckets with per-bucket item counts and capped items per bucket or paginate group pages). Also returns aggregate summary counts for filter-independent top stat cards. |
| `GET /api/findings/{id}` | Full finding detail: fields incl. `reproduction_steps` and `remediation`, `verified_by`/`verified_at`, `verification_records` list, linked `evidence` rows (with download/preview URLs and `artifact_id` + sha256), linked `traffic_interactions` summaries, anchored `assets` list, `retests` list ordered newest first, `audit` trail for status changes (from `audit_log` filtered by `target_id`). |
| `PATCH /api/findings/{id}` | Edit title, description, `reproduction_steps`, `remediation`, `severity`, `vuln_type`, `cvss_score` (0..10), or assign `engagement_id` (for standalone -> move to engagement with scope check that finding's anchored assets or explicit confirmation applies; writes audit row and records claim digest change so previously verified finding's status resets to `candidate` with note if claim wording/title/severity changes after verification, **never silently keep verified badge on edited claim**, reusing the `claim_sha256` invariant!). |
| `POST /api/findings/{id}/verify` | Body `{reviewer_note?, evidence_ids: [...], method: 'human'|'deterministic'}` -> calls `verify_finding` (checks non-empty evidence, existence, same engagement, provenance sha256/source/acquired_at, claim digest, non-retracted status). Returns updated finding + `verification_record`. 400 on unsupported claim, 409 on cross-engagement or stale claim. |
| `POST /api/findings/{id}/retract` | Body `{reason: string}` (required non-empty) -> `retract_finding` sets lineage fields; retracted findings excluded from verified report sections and planner context by default. |
| `POST /api/findings/{id}/evidence-links` / `DELETE /api/findings/{id}/evidence-links/{evidence_id}` | Link/unlink existing evidence or HTTP traffic IDs to finding (`traffic_id` helper creates an `evidence` row referencing `traffic_interaction_id` and response artifact digest then links via `finding_evidence` in one transaction). |
| `POST /api/findings/{id}/retest` | Starts retest per 6.9. Body `{context_note?, constraints?, llm_profile_id?, scope_acknowledged?: bool (required true for standalone finding), client_request_id?}`. Returns 202 `{retest_id, session_id}`. 409 if an active retest for same finding exists. |
| `GET /api/findings/{id}/retests` / `GET /api/retests/{id}` | Retest history list / single retest status, conclusion, notes, `evidence_ids`, and link to the full chat session trace in the parent assessment workspace (`/tasks/<task_id>?chat=open&session=<session_id>` deep link). |
| `POST /api/retests/{id}/cancel` | Cancels active retest run; status `cancelled`, does not change `findings.retest_status`. |
| `GET /api/evidence/{id}` / `GET /api/evidence/{id}/raw` | Metadata / full body stream from `artifact_blobs` or workspace volume (supports `Range` header for large files, `Content-Disposition: attachment` by default; inline preview for safe text/image MIME only, `X-Content-Type-Options: nosniff` on all artifact responses so browser never executes uploaded HTML/JS!). |
| `POST /api/reports/generate` | Body `{scope: {type: 'task'|'all'|'selected', task_id?, finding_ids?}, format: 'markdown'|'html'|'pdf'|'json'|'csv'|'zip', include_unverified_candidates?: bool (default false), include_traffic_har?: bool, redact_secrets?: bool (default true)}` -> generates report synchronously for typical sizes (<500 findings) or runs background job with `report_jobs` polling (`GET /api/reports/{id}`). Returns `{report_id, artifact_id, download_url, filename}`. Unredacted export (`redact_secrets=false`) writes `audit_log` entry. |
| `GET /api/findings/export.csv` / `GET /api/findings/export.json` | Direct query-string filtered exports (respect same filter params as `/api/findings` plus `redact_secrets` default true). |

#### Traffic and proxy settings

| Method & path | Purpose |
|---|---|
| `GET /api/traffic` | Filters `task_id` (incl. `standalone`), `host`, `method`, `status_code`, `tool_execution_id`, `q` (path/host/headers/body text search via FTS or indexed LIKE on summary path+host; body search only on small bodies with opt-in), pagination. |
| `GET /api/traffic/{id}` | Full interaction with headers + URLs to fetch request/response body artifacts (headers containing `Authorization`, `Cookie`, `Set-Cookie` flagged `sensitive_header: true`; values masked by default in summary view and revealed in full authenticated detail call via explicit `reveal_headers=1` query param, which writes lightweight audit log). |
| `POST /api/traffic/{id}/send-to-chat` | Body `{chat_session_id}` -> appends structured operator context message into target chat session with traffic ID reference and available summary snippet, wakes chat run or shows in input draft. |
| `POST /api/traffic/{id}/finding` | Shortcut: creates candidate finding pre-linked to this traffic record as evidence (`title` default `<method> <path> (HTTP <status>)`, `asset_ids` matched/created by host) -> returns finding ID. |
| `GET /api/traffic/export.har?task_id=...` | Standard HAR 1.2 JSON export (entries built from `traffic_interactions` and body artifacts, respecting `redact_secrets` query param default true). |
| `GET /api/proxy/ca.crt` | Downloads proxy CA certificate PEM (public cert only, never CA private key). Also shows setup instructions per OS/tool (`curl --cacert`, browser import). |
| `GET /api/settings/proxy` / `PUT /api/settings/proxy` | View/change proxy capture toggle (`enabled`), outbound upstream proxy URL (HTTP/SOCKS5, credentials in URL stored encrypted), auto-bind traffic to new findings toggle (off by default), body capture limits. Switching `enabled` takes effect immediately: new sandbox exec envs drop or add `HTTP_PROXY`/`HTTPS_PROXY` vars and proxy starts/stops recording mode (pass-through non-recording mode when disabled or refuses upstream connection when hard egress mode chosen). Writes audit log. |

#### Tool executions, LLM recordings, and worker status

| Method & path | Purpose |
|---|---|
| `GET /api/tool-executions` / `GET /api/tool-executions/{id}` | Filterable global/task tool execution audit table and detail (args full redacted view, `exit_status`, `duration_ms`, `blocked_by_scope`, approval link, full output artifact links, traffic IDs generated during execution via `traffic_interactions.tool_execution_id`). |
| `GET /api/llm-calls` / `GET /api/llm-calls/{id}` | LLM recordings: backed by `llm_usage_events` joined to `llm_call_records` table (new lightweight table added in 0002: `id` UUID PK, `profile_id`, `role`, `engagement_id`, `correlation_id`, `request_messages_json` (redacted/compressed in artifact if large), `response_message_json`, `tool_calls JSON`, `status`, `created_at`). Detail shows prompt messages and response/tool calls. |
| `GET /api/tasks/{id}/workers` | Live worker statuses (`worker_id`, `status`, `current_intent_id`, `last_heartbeat_at`, `completed_count`, `error`) from `TaskEngine` merged with `agent_records` registry rows. |

#### Chat and steering

| Method & path | Purpose |
|---|---|
| `GET /api/chat/sessions` / `POST /api/chat/sessions` | List sessions (`engagement_id` filter or `kind=standalone`, `archived` filter) / create session (`engagement_id` optional, `title`, `mode`, `llm_profile_id?`). Standalone session `mode` defaults `guided` (safer default than Recon? Spec earlier said `recon` for standalone: keep `recon` default for standalone per 6.6 and explicitly display mode badge so user knows active actions prompt approval). |
| `GET /api/chat/sessions/{id}` / `PATCH /api/chat/sessions/{id}` / `DELETE /api/chat/sessions/{id}` | Detail / rename, change `mode` (`recon`/`guided`/`auto`; switching into `auto` requires `autonomy_acknowledged: true` when tools may run in Auto!), archive / hard delete session messages and associated standalone sandbox cleanup (does not delete verified findings created earlier unless `delete_standalone_findings=true` explicit option, default false). |
| `GET /api/chat/sessions/{id}/messages?before_id=&limit=` | Cursor-paginated messages (newest page by default, client reverses to render chronological) plus `active_run` summary. |
| `POST /api/chat/sessions/{id}/messages` | Non-blocking send -> 202 `{run_id, message_id}` (see 6.6). Body `{content: string (1..20000 chars), image_artifact_ids?: string[], steer_mode?: bool}` (`steer_mode=true` explicitly requests interpretation via `SteeringEngine` for scope/goal steering cards). |
| `POST /api/chat/sessions/{id}/steering/confirm` | Confirms or cancels a pending `SteeringEngine` confirmation card (`action_id` persisted in `chat_messages.payload` or `steering_actions` table (small table `id, session_id, status pending/applied/cancelled, action_json, created_at` specified in section 7.9 so pending cards survive restart)). Applies approved scope/goal/hint changes in short transaction and writes audit + activity events. |
| `POST /api/chat/runs/{run_id}/cancel` | Cancels active run/task (idempotent -> 200 current status). |

#### Approvals (global and task-scoped inbox)

| Method & path | Purpose |
|---|---|
| `GET /api/approvals` | Filters `status` (`pending`, `approved`, `rejected`), `task_id`, `limit/offset`. Response includes `pending_count` overall for sidebar badge. Items include `tool_name`, `args` (full arguments shown in approval detail component), `args_sha256`, `policy_revision`, `category`, `safety_class`, `intent_id`, `worker_id`, `summary_of_risk` (static human-readable template description of what tool does and target, computed from metadata not LLM), `created_at`. |
| `POST /api/approvals/{id}/approve` | Body `{edited_args?: dict, trust_scope?: 'once'|'session_tool'|'session_command_prefix'}` -> runs atomic DB compare-and-swap `UPDATE tool_approvals SET status='approved', ... WHERE id=? AND status='pending' RETURNING *` so first decision wins across multiple browser tabs (`rowcount==0` -> returns 409 `{already_decided: true, current_status}` and frontend refreshes card, never raises 500). Recomputes `args_sha256` on final (possibly edited) args; if `trust_scope` beyond `once` records in task-scoped session trust cache (`session_trust_rules` in memory + persisted `trusted_rules` table scoped to task so restart keeps explicit operator grants or clears per policy: persisted in `trusted_rules` with clear `/permissions` UI to revoke). Wakes `ApprovalQueue` waiter for approval ID; if no in-memory waiter exists (engine not currently holding future) DB status already updated so polling fallback or recovery handles it deterministically. Returns updated row. |
| `POST /api/approvals/{id}/reject` | Body `{reason?: string}` -> same atomic compare-and-swap pattern on `status='pending'`, sets `status='rejected'`, wakes waiter (which raises `ToolRejected` in worker). |
| `GET /api/approvals/trusted-rules` / `DELETE /api/approvals/trusted-rules/{id}` | Manage persistent session/engagement trust grants shown in UI (`/permissions` equivalent). Stored in small `trusted_rules` table (`id`, `engagement_id`, `tool_name`, `rule_type` (`tool` or `command_prefix`), `rule_value`, `created_at`). Scoped strictly to one `engagement_id` (never global cross-task trust from a single click unless explicit global setting in Settings). |

#### Settings: LLM profiles, roles, MCP, skills, tools, custom tools

| Method & path | Purpose |
|---|---|
| `GET /api/llm-profiles` | Lists profiles (never decrypts keys into response; returns `has_api_key`, `api_key_last4`, `api_key_env` if used instead). Includes pool live status (cooldown remaining, active slots) from `pool.status()`. |
| `POST /api/llm-profiles` / `GET/PATCH/DELETE /api/llm-profiles/{id}` | Create/update/delete profile (validates Pydantic fields, provider_type/protocol/base_url/model, max_tokens <= context cap rule if set). Encrypts `api_key` on write when provided; omitting `api_key` on PATCH keeps existing encrypted value; `clear_api_key: true` clears. Delete refused with 409 if profile is bound in any `role_configs` or active task `config` (returns list of bindings to update first, or `reassign_to_profile_id` option in body to atomically rebind). |
| `POST /api/llm-profiles/models` / `POST /api/llm-profiles/{id}/models` | Independent model discovery (`/models` or Ollama `/api/tags`); does not require `model` or inference success; 30s timeout; reuses stored encrypted key only when base_url/auth config unchanged. |
| `POST /api/llm-profiles/capabilities` / `POST /api/llm-profiles/{id}/capabilities` | Independent capability probes returning tri-state `supported`/`unsupported`/`unknown` with reasons for model listing, streaming, tool calling, tool_choice, and reasoning. |
| `POST /api/llm-profiles/test` (unsaved form body) / `POST /api/llm-profiles/{id}/test` | Runs connection test: (1) simple chat completion, (2) forced/simple tool-call test with one dummy weather/echo tool (for OpenAI protocol omits `tool_choice` if local server rejects tool_choice, attempts plain tool prompt and reports `native_tool_choice_supported` vs `prompt_tool_supported`). Returns `{ok, latency_ms, model, tool_calling_ok, tool_choice_mode, context_window_k, suggested_max_tokens, warning?, error_redacted?}` with errors passed through `redact()`. Optional `fetch_models: true` calls `/models` for datalist autocomplete in UI. |
| `POST /api/settings/llm/active` | Sets global default profile(s) / pool order (`default_profile_id`, `planner_profile_id`, `worker_profile_id`). Validates profiles exist and enabled. |
| `GET /api/roles` / `GET/PATCH /api/roles/{role}` | View/update role prompt, default LLM binding, max steps, temperature. `POST /api/roles/{role}/reset` restores packaged default prompt. Shows live token count estimate of prompt. |
| `GET /api/mcp-servers` / `POST /api/mcp-servers` / `PATCH/DELETE /api/mcp-servers/{id}` | CRUD `mcp_servers` rows (encrypts sensitive env/header values). Changing config of running server triggers graceful reconnect or marks `reload_required` until operator clicks reload (apply immediately by default with toast warning that active tool calls on server restart). |
| `POST /api/mcp-servers/{id}/test` | Fresh handshake + `tools/list` without mutating saved server -> returns latency, tools schemas, errors. |
| `POST /api/mcp-servers/reload` / `POST /api/mcp-servers/{id}/restart` | Reload all enabled configs (reconcile sessions: connect new, disconnect removed/disabled, keep healthy unchanged per name+config hash) and rebuild tool catalog + bump `skill_governance` documentation via `document_catalog` logic. |
| `GET /api/skills` / `POST /api/skills/{name}/trust` | List installed/catalog skills from latest catalog + `skill_governance` ledger (filters `trust`, `category`, `q`). Set `trust` in allowed set (`builtin`, `reviewed`, `unreviewed`, `quarantined`) -> updates `skill_governance` table and bumps tool catalog version immediately (enforcement takes effect next tool check). Audit logged. |
| `POST /api/skills/review` / `POST /api/skills/document` | Runs catalog diff/review report and auto-documentation updates into `skill_governance` (reuses existing `skill_governance.py` logic cleaned to async SQL sessions). |
| `GET /api/custom-tools` / `POST /api/custom-tools` / `PATCH/DELETE /api/custom-tools/{id}` | CRUD `custom_tools` with schema validation (argv placeholders all declared in `input_schema` properties; executable allowlisted non-shell path inside sandbox). `POST /api/custom-tools/{id}/test` runs dry validation or explicit operator-triggered sandbox test in sandbox labeled test (with approval flag `confirmed: true`). |

#### Workspace, system settings, backups, and logs

| Method & path | Purpose |
|---|---|
| `GET /api/workspace?task_id=<id or 'standalone'>` | Lists files/dirs inside task workspace root (recursive up to depth 4 and 5,000 entries, paginated; excludes internal `.artifacts` raw spill directory by default with `show_internal=true` toggle for operators). |
| `GET /api/workspace/file?task_id=...&path=...` | Safe file download/preview. `resolved = (ws_root / path).resolve()`; assert `resolved.is_relative_to(ws_root)` and not symlink pointing outside root (`resolved == link_target_check` via `os.path.realpath`). Streams with safe MIME + `nosniff` + size limit 200 MB download cap. |
| `POST /api/workspace/upload?task_id=...&path=...` | Multipart upload into workspace subdirectory (filename sanitized `Path(name).name` no separators), max 50 MB/file, mode `0640`. |
| `DELETE /api/workspace/file?task_id=...&path=...` | Deletes file inside workspace root (containment check, refuses `.artifacts` internal store, audit logged). |
| `GET /api/settings/system` / `PUT /api/settings/system` | Non-secret system settings (theme dark/light, `max_running_tasks` deprecated post-R4: always reports effective limit 1, PUT rejects values other than 1 with 400 (unused `global_concurrency` and retired `local_only_llm` removed), proxy master settings read via proxy endpoint, budget defaults, `log_level` DEBUG/INFO/WARNING/ERROR, `block_unreviewed_skills`). Sensitive settings updates write `audit_log` with before/after redacted values. |
| `POST /api/system/backup` | Runs online backup + zip creation in background thread/task (`backup_jobs` state in `app_settings` or memory job table -> `GET /api/backups` lists completed backups in `/data/backups` with filename, size, sha256, created time, Alembic version). Returns 202 job handle or completed info. |
| `GET /api/backups` / `GET /api/backups/{filename}/download` | Lists backup zip files (validated filename regex `^mendicant-backup-[0-9T-]+\.zip$`, no path separators) and streams them. |
| `POST /api/system/restore` | Multipart upload of backup zip or `{filename}` existing backup + `{confirm_phrase: "RESTORE"}` -> performs validated restore sequence in 7.8 (maintenance -> swap -> integrity check -> migrate -> restart or reload). Returns progress status endpoint `GET /api/system/restore/status` polling until restart (frontend shows reconnecting splash until `/api/ready` returns 200). |
| `GET /api/system/audit-log` | Filterable `audit_log` list (`action`, `actor`, `target_id`, date range, pagination). |
| `GET /api/system/logs` | Tail of structured JSON log ring buffer persisted on disk at `/data/logs/app.log` (rotating file handler max 10 MB x 3 files, redacted secrets). Filters `level`, `q`, last N lines (`lines` max 2000). Never exposes raw environment variables or secret config values. |
| `GET /api/system/version` | `{app_version, alembic_current, alembic_head, db_engine: 'sqlite', sqlite_version, python_version, sandbox_image_digest, update_available?: bool}` (update check only on explicit click `POST /api/system/check-update` calling GitHub API with timeout + optional proxy, never phone-home silently; update check only on explicit click). |

---

## 9. Real-time event catalog (`activity_events.kind` values)

Events stored in `activity_events` and pushed over SSE use a stable `kind` string so frontend and external scripts can subscribe by type. Every event `payload` contains only JSON-safe redacted summaries plus entity IDs for detail fetch (never megabyte bodies in SSE frames).

| Event kind | Key payload fields | Typical UI consumers |
|---|---|---|
| `task.status_changed` | `task_id`, `from_status`, `to_status`, `status_reason`, `state_version` | Tasks list, Task header, Dashboard cards |
| `task.scope_updated` | `task_id`, `policy_revision`, `invalidated_approvals` | Scope panel, Approvals inbox (refresh stale cards) |
| `task.budget_warning` | `task_id`, `metric` (`tokens`/`cost`), `used`, `budget`, `pct` | Top banner when >=80% of budget used |
| `goal.created` / `goal.updated` / `goal.proven` | `goal_id`, `title`, `status`, `parent_id` | Goal DAG, Exploration graph |
| `intent.enqueued` | `intent_id`, `instruction` (short), `priority`, `goal_id` | Task Overview queue list |
| `intent.claimed` | `intent_id`, `worker_id`, `priority` | Workers panel, Activity feed |
| `intent.completed` / `intent.failed` / `intent.interrupted` | `intent_id`, `status`, `summary` or `error` (redacted), `attempts` | Tasks, Activity feed, Findings context |
| `planner.wake` | `wake_reason` (`graph_change`/`fallback_tick`/`operator`), `emitted_intents`, `rejected_intents`, `llm_called` (`false` when wake-suppressed), `think_summary` (short) | Planner activity view (shows token-saving skips clearly) |
| `plan.updated` | `step_key`, `status`, `title` | Persistent todolist panel |
| `asset.upserted` | `asset_id`, `node_type`, `value`, `company`, `in_scope` | Asset graph, Assets table |
| `fact.recorded` / `fact.retracted` | `fact_id`, `statement` (short), `asset_ids` | Facts list, Exploration graph, Activity feed |
| `finding.proposed` | `finding_id`, `title`, `severity`, `task_id` (nullable for standalone), `asset_ids` | Findings page toast, Dashboard |
| `finding.verified` | `finding_id`, `title`, `severity`, `verified_by` | Findings, Dashboard cards, toast |
| `finding.retracted` | `finding_id`, `reason` | Findings list |
| `finding.retest_started` / `finding.retest_completed` | `retest_id`, `finding_id`, `conclusion` (nullable on start) | Finding badge (spinner -> conclusion pill), toast |
| `tool.started` | `tool_execution_id` (or step id), `tool_name`, `category`, `intent_id`, `target_summary` | Tool executions live feed, Activity feed |
| `tool.finished` | `tool_execution_id`, `tool_name`, `exit_status`, `duration_ms`, `blocked_by_scope`, `artifact_id`, `summary` (redacted, <=300 chars) | Tool executions table, Activity feed, trace drawer |
| `tool.scope_blocked` | `tool_name`, `target`, `reason` | Alert banner on task (potential prompt-injection or planner scope drift signal!), Activity feed highlighted red |
| `approval.requested` | `approval_id`, `tool_name`, `safety_class`, `intent_id`, `task_id` | Sidebar badge count, Approval inbox, Chat inline card |
| `approval.decided` | `approval_id`, `decision` (`approved`/`rejected`), `decided_by`, `edited` (bool) | Removes pending card everywhere immediately across all open tabs |
| `policy.emergency_stop` / `policy.stop_cleared` | `scope` (`global` or `task_id`), `actor` | Persistent red banner until operator clears |
| `traffic.recorded` | `batch_count`, `task_id`, `sample_ids` (up to 5), `top_hosts` | Live Traffic row counters (Traffic page refetches new page on throttle rather than 1000 SSE rows/sec under heavy scan traffic) |
| `chat.message_created` | `session_id`, `message_id`, `role` | Chat list and open chat thread refetch/append |
| `chat.delta_batch` | `session_id`, `run_id`, `text_delta` (coalesced <=200ms chunk) | Smooth streaming assistant bubble without storing every token |
| `chat.run_started` / `chat.run_completed` / `chat.run_failed` / `chat.run_cancelled` | `session_id`, `run_id`, `error`? | Chat spinner/run status |
| `mcp.server_status` | `mcp_server_id`, `name`, `status`, `ready`, `tool_count`, `last_error` (redacted) | MCP settings table live badges |
| `llm.usage_recorded` | `engagement_id`, `profile_id`, `input_tokens`, `output_tokens`, `cost_usd` | Dashboard token counters (coalesced with traffic metrics every 2s if chatty) |
| `backup.completed` / `backup.failed` | `filename` or `error` | Settings backup card toast |

Coalescing rule implementation: an in-memory aggregator in `events` module merges high-rate non-critical counter events (`traffic.recorded`, `llm.usage_recorded`, `chat.delta_batch` per session) on a 250 ms timer into batched events written to `activity_events`, while state-critical events (`approval.*`, `finding.*`, `task.status_changed`, `tool.scope_blocked`, `policy.*`) are written immediately inside their domain transaction. This keeps GUI real-time (<500 ms visible update) without turning SQLite into a per-token write sink.

### 7.9 Supporting tables referenced by API routes (included in migration `0002`)

Completing the schema inventory so no API route references a table outside this list:

| Table | Columns | Constraints / purpose |
|---|---|---|
| `llm_call_records` | `id VARCHAR(36)` PK; `engagement_id VARCHAR(36)` nullable + index; `session_id VARCHAR(36)` nullable; `intent_id VARCHAR(36)` nullable; `role VARCHAR(32)` NOT NULL; `llm_profile_id VARCHAR(64)` nullable; `model VARCHAR(256)` NOT NULL; `correlation_id VARCHAR(36)` nullable; `request_artifact_id VARCHAR(36)` FK `artifacts.id` nullable; `response_artifact_id VARCHAR(36)` FK `artifacts.id` nullable; `tool_calls JSON` nullable; `status VARCHAR(24)` NOT NULL (`ok`, `error`, `cancelled`, `usage_limited`); `latency_ms REAL` nullable; `created_at DATETIME` NOT NULL | Backs LLM recordings list and detail view. Full prompt/response JSON stored via `artifacts` when >16 KB (inline small payloads in `metadata_json` on usage or artifact JSON). One row per model API call; `llm_usage_events` rows link via `llm_call_id` so token/cost stats and recording payloads never disagree. |
| `steering_actions` | `id VARCHAR(36)` PK; `session_id VARCHAR(36)` FK `chat_sessions.id` ON DELETE CASCADE NOT NULL; `engagement_id VARCHAR(36)` nullable + index; `status VARCHAR(16)` NOT NULL DEFAULT `'pending'` (`pending`, `applied`, `cancelled`, `expired`); `action_json JSON` NOT NULL (classified SteeringAction dict); `result_summary TEXT` nullable; `created_at`, `decided_at` DATETIME nullable | Persists pending steering confirmation cards so they survive browser reload and backend restart. Unique partial index allows one `pending` card per session (`WHERE status='pending'` on `session_id` or multiple pending allowed? Allow multiple pending steering cards per session with unique `id` PK so operator can batch confirm; keep index on `(session_id, status)`). |
| `trusted_rules` | `id VARCHAR(36)` PK; `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE CASCADE NOT NULL; `tool_name VARCHAR(128)` nullable (null = wildcard matching command_prefix only); `rule_type VARCHAR(24)` NOT NULL (`tool` or `command_prefix`); `rule_value VARCHAR(255)` NOT NULL; `created_by VARCHAR(64)` NOT NULL DEFAULT `'operator'`; `created_at DATETIME` NOT NULL | Unique `(engagement_id, rule_type, rule_value)`; index on `(engagement_id)`. Only honored inside the same task scope and never overrides out-of-scope or emergency-stop checks. |
| `engagement_assets` | `engagement_id VARCHAR(36)` FK `engagements.id` ON DELETE CASCADE PK part 1; `asset_node_id VARCHAR(36)` FK `asset_nodes.id` ON DELETE CASCADE PK part 2; `source VARCHAR(16)` NOT NULL (`manual`, `import`, `scope_rule`, `agent`); `in_scope BOOLEAN` NOT NULL DEFAULT `1`; `first_seen_at DATETIME` NOT NULL | Completes coverage denominator (explicitly scoped or imported assets counted before any intent runs). Index on `asset_node_id`. |
| `client_request_id` column on `finding_retests` | `client_request_id VARCHAR(64)` nullable | Partial unique index `WHERE client_request_id IS NOT NULL` for retest idempotency (noted in 7.3, column listed here for completeness). |

---

## 10. Frontend GUI specification

### 10.1 Visual language and layout

Clean-room original visual design inspired by modern SaaS security consoles using shadcn/ui defaults tuned with a neutral palette and accent color set by theme:

- **Themes:** Light (default, crisp white cards) and Dark (slate/zinc backgrounds, high-contrast text). Toggle sun/moon icon top-right. CSS variables via shadcn theme tokens; no hardcoded hex values inside page components.
- **Severity palette (consistent everywhere):**
  - Critical: solid crimson/red badge (`#dc2626` family, dark red bg tint).
  - High: rose/orange-red (`#ea580c`/`#f43f5e` tint).
  - Medium: amber (`#d97706`/`#f59e0b` tint).
  - Low: sky/blue (`#0284c7` tint).
  - Verified status: emerald (`#10b981` tint) pill. Pending/candidate: amber/gray pill. Retracted: muted gray strikethrough title. Retest status shown as separate small pill so "Verified" and "Fixed on retest" are never conflated.
- **Typography:** Inter or system sans stack (`ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto`), monospace (`ui-monospace, SFMono-Regular, Menlo, monospace`) for hosts, URLs, paths, commands, token counts, and hashes.
- **Shell layout:**
  - Fixed left sidebar (width 240 px desktop, collapsible to 64 px icon rail on narrower screens; mobile drawer on `<768px`).
  - Sidebar header: Mendicant logo mark (clean geometric shield/graph icon) + wordmark + version tag.
  - Sidebar sections:
    - **Workspace:** Dashboard, Tasks, Findings, Traffic, Tool executions, LLM recordings, Assets, Workspace. Chat opens inside the assessment workspace rather than as a standalone navigation destination.
    - **System:** LLM, Agent, MCP, Skill, Tool, Approval records (with live numeric badge on right when `pending_count > 0`, badge updates via SSE `approval.requested`/`approval.decided`), Logs (link inside settings or own sidebar item), System settings.
  - Sidebar footer: language label `English` (static in v1) and admin user menu (Change password, Lock/logout) + global kill switch button area.
  - Top bar (height 56 px): sidebar collapse button, global search (`Cmd/Ctrl+K` command palette searching tasks, findings titles, assets values via `/api/search?q=`), global quick links (New task button), proxy recording status dot (green dot "Recording traffic" or gray "Proxy off"), **Emergency stop** prominent red button (enabled whenever any task is `running`/`pausing`; clicking opens a 1-click immediate confirm modal "Stop all running tasks and external tool calls now" that fires global policy emergency stop; no multi-field typing needed in an emergency). Dark/light toggle.
- **Standard page states (required on every page):**
  - Skeleton loading placeholders (shadcn `Skeleton`) on first load, no layout jump.
  - Empty states with helpful one-click action ("Create your first task", "Configure an LLM profile to start a task", "Import nmap XML to populate assets"). Never show an unexplained blank white card.
  - Error banner with correlation ID and Retry button on API failure; never silently fail a mutation (toast error with server message on every rejected mutation).
  - Optimistic updates disabled for approvals and scope edits (wait for server confirmation so UI never claims an action was blocked/approved when server rejected it). Read-only filter selections can be optimistic.

### 10.2 Client state and SSE integration

- **Server data fetching:** TanStack Query (`@tanstack/react-query`) with query keys scoped by domain and filter (`['tasks', filters]`, `['findings', filters]`, `['task', id]`, `['coverage', taskId]`, etc.). Default `staleTime` 10s, `refetchOnWindowFocus` true as safety net alongside SSE.
- **Typed client:** generate TypeScript types from FastAPI OpenAPI schema in CI (`openapi-typescript` or `orval` generating typed hooks) so API field renames fail frontend build (`tsc --noEmit`) immediately. Include `openapi-typescript` codegen check in CI ("schema in sync").
- **SSE hook (`useMendicantEvents`):**
  - Opens single shared `EventSource('/api/events')` per browser tab at app layout level (plus optional filtered stream for chat detail if needed, single multiplexed stream preferred to reduce connections).
  - Browser native `EventSource` reconnects automatically with `Last-Event-ID` header on network drops. Because server writes `id:` on every event and supports `Last-Event-ID` replay, brief network blips lose nothing.
  - On `resync` event or `onerror` followed by `onopen` where gap uncertainty exists, calls `queryClient.invalidateQueries()` for active queries so UI refetches authoritative SQL state.
  - Maps SSE `kind` to targeted `queryClient.setQueryData` updates (for instant badge/task status counts) and debounced `invalidateQueries` (max once per 500 ms per query key under heavy tool traffic) to avoid render storms during nuclei/nmap scans.
- **Route structure (React Router v6/7):**
  `/setup`, `/login`, `/` (redirect `/dashboard`), `/dashboard`, `/tasks` (accepts `?session=` to route a standalone chat deep link into an available assessment workspace), `/tasks/new` (optional full-page wizard in addition to modal), `/tasks/:taskId` (tabs via `?tab=` query param so deep links to Graph/Retests/etc. work, with `?chat=open&session=` opening a specific chat in the assessment drawer), `/findings` (`?group=task` etc. deep links), `/traffic` (`?interaction=` opens detail drawer), `/tool-executions` (`?id=` deep link), `/llm-recordings`, `/assets` (`?asset=` deep link), `/workspace`, `/settings/llm`, `/settings/agent`, `/settings/mcp`, `/settings/skills`, `/settings/tools`, `/approvals`, `/settings/system`. Also keep clean settings aliases with a consistent sidebar layout (`/settings/llm` etc.).

### 10.3 Page-by-page functional requirements (FR-UI-xx)

**FR-UI-01 Dashboard (`/dashboard`)**
- Header: "Overview" + subtitle "Engagement overview, live from SQLite" + refresh interval selector (Live SSE / 30s).
- Row 1: five stat cards in a responsive grid (5 across on wide, 2-3 on medium, 1 on phone):
  - Active tasks: big number `running / max_running` with sub-badges `Exploring N`, `Paused N`, `Completed today N`.
  - Confirmed findings: verified count with colored sub-counts `Critical X`, `High Y`, `Medium Z`, `Low W`.
  - Asset nodes: total count + subtitle `Shared / client asset graph`.
  - Tool executions: count of executions in last 24h + subtitle `N total recorded` and scope-blocked count red if >0.
  - Token usage: human formatted total (e.g. `2.9M`), subtitle input + output breakdown and cost if known (`$12.40` or `Cost unknown` when null).
- Row 2: Token usage chart card (Recharts stacked bar chart per day: input tokens blue, output purple, cache-read green if reported; range selector `7d` / `30d` / `3 months` and profile filter dropdown). Plus LLM concurrency/cooldown mini-status chips (which profiles currently cooling down, slot usage `active/max_concurrent`).
- Row 3: two side-by-side cards:
  - Left: **Activity feed** with kind filter chips (`All`, `tool_use`, `tool_result`, `finding`, `approval`, `planner`), live updating rows showing actor pill (`planner`, `worker:1`, `operator`), action summary, timestamp relative (`2m ago`) and clicking row navigates to relevant task/intent/finding/approval. Pause live scroll toggle button ("Pause live updates") for reading.
  - Right: **Latest confirmed findings** list with severity pill, title, affected asset, relative time, `View all ->` link to `/findings`.

**FR-UI-02 Tasks list (`/tasks`)**
- Tabs: `Current tasks` / `Archived` (with counts).
- Toolbar: search input (debounced 300 ms server search), status multi-filter dropdown, company/category filter, Concurrency settings button (opens modal for global worker defaults), **+ New task** primary button.
- Table columns: checkbox (bulk select for pause/stop/archive), ID (short code), Name (with pin icon toggle `pinned` boolean on `engagements` for ordering pinned first), Description (2-line clamp), Target scope summary (e.g. `10.10.10.0/24 + 2 domains`), Status pill with live dot (`Running` pulsing blue, `Paused` amber, `Completed` green, `Failed` red, `Interrupted` orange), Target progress bar (`3/4` tested + percentage tooltip), Findings column showing `C/H/M/L` colored counts, Tokens/cost, Updated at, Actions icon buttons with tooltips: Open (eye), Pause/Resume (play/pause icon depending on state), Emergency stop / Stop (square), Archive (box), Delete (trash, modal requiring typing exact task name with checkbox whether to also delete sandbox workspace volume; SQL evidence retained unless explicit purge confirmation).
- Clicking row opens `/tasks/:id` (action icon clicks `stopPropagation` so they do not also navigate).

**FR-UI-03 New Task wizard modal/drawer (4 steps, step indicator at top)**
- Step 1 **Basics:** Name (required), Company/client (text with autocomplete from existing `company` values), Objective (textarea required, placeholder example "Assess external perimeter of 10.10.10.0/24 for exploitable web services"), Rules of engagement (textarea: allowed hours, rate limits, forbidden techniques, lockout warnings).
- Step 2 **Scope:**
  - Allowed networks (tag/chip input validating CIDR on blur with inline red error on invalid CIDR like `10.0.0.0/33`), Allowed domains (tag input), Denied targets/exclusions (tag input: IPs, CIDRs, domains; help text "Deny always wins over allow").
  - Optional allowed ports list (comma numbers 1..65535, blank = any port).
  - Optional engagement time window (`datetime-local` start and end, validated end after start; shown in operator local timezone, stored UTC ISO).
  - Toggle **Auto-populate initial assets from scope CIDRs/domains** (on by default: creates in-scope `engagement_assets` placeholder network nodes or domain root nodes so coverage denominator immediately reflects declared targets).
- Step 3 **Models, concurrency & budgets:**
  - Role profile selectors (Planner, Worker default, Main-agent chat, Reporter, Retester) dropdowns populated from enabled `llm_profiles` showing `name (provider/model)`. Default uses global role binding.
  - Workers concurrency slider/input 1..16 (default 3), Max running tools global info.
  - Budgets: max tokens (optional integer), max cost USD (optional decimal, only for cost-reporting providers), max wall-clock runtime minutes (optional -> when exceeded planner stops new work and marks task `paused` reason `time_budget_reached`).
- Step 4 **Autonomy, sandbox & review:**
  - Mode radio cards:
    - `Recon` ("Passive and low-impact checks auto-run; active scans and exploitation ask first").
    - `Guided` (recommended badge: "Human-in-the-loop approvals on high-impact and state-changing actions").
    - `Auto` ("Runs tools autonomously inside hard scope and budget caps"). Selecting `Auto` reveals required checkbox **"I have authorization and accept autonomous execution within this scope"** (`autonomy_acknowledged`). Also `always_ask_categories` multi-select override ("Even in Auto, always ask me before: exploitation, brute force, destructive" defaults `[]` or `["exploit"]` recommended default `["exploit"]` pre-checked in v1 so out-of-the-box Auto still asks before exploitation unless user unchecks!). This default (`always_ask_categories=['exploit']` pre-checked) keeps Auto powerful yet safe by default.
  - Sandbox network mode radio:
    - `bridge_egress` (default for CTF/network labs): "Direct sandbox network egress. Raw nmap SYN scans work. Scope enforced by policy gate on tool targets plus recording proxy on HTTP."
    - `proxy_only`: "Hard network egress isolation: task network has no internet route. All outbound TCP/HTTP goes through scope-enforcing recording proxy. Strongest containment; raw non-proxied socket scans blocked."
    - Show enforcement badge in summary ("Scope enforcement: Policy gate" vs "Scope enforcement: Network + proxy").
  - Scope summary panel (read-only green/red lists) + buttons `Back`, `Create task` (creates `draft`, closes modal and opens Task Detail with highlighted **Start task** button or `Create & start` primary split button).

**FR-UI-04 Task Detail (`/tasks/:taskId`)**
- Top header bar: task name (inline rename pencil), ID copy chip, status pill, mode pill (`Guided` etc. clickable to cycle or dropdown with confirmation when switching into Auto -> modal requires autonomy checkbox), scope summary chips with `Edit scope` button (opens scope modal using same scope editor; when editing while running shows warning "Applying changes bumps policy revision and invalidates N pending approvals"), action buttons `Start` / `Pause` / `Resume` / `Stop` / `Complete` / `Archive` / overflow menu (`Requeue interrupted intents`, `Export task bundle`, `Backup workspace`). If emergency stop flag set on task or global policy: red banner with `Resume` button requiring explicit clear stop toggle.
- Tabs (sticky under header): `Overview`, `Graph & lineage`, `Coverage`, `Assets`, `Findings`, `Retests`, `Approvals` (badge count for this task), `Traces`, `Traffic`, `Chat`, `Plan & goals`, `Workspace`, `Report`.
- **Overview tab:**
  - 4 KPI tiles (Coverage % with tested/in-scope counts, Open intents `queued`/`running` split, Active workers `busy/idle` count with worker chips, Tokens & cost used vs budget progress bars).
  - Sandbox panel: container status (`running` green / `stopped` gray), image tag, quick buttons `Open workspace` (switches tab) and `Restart sandbox` (stop+start container via sandbox-manager when task not actively executing; disabled or confirms drain while running).
  - Two columns: left **Active & recent intents** table (priority, instruction, status, worker, attempts, age, click opens Intent drawer with steps, args, results, anchored assets, `Re-queue as new` button when failed/interrupted); right **Budgets & health** (queue counts by status, recent scope-blocked alerts in red if any, MCP servers in use with green/red readiness dots).
- **Graph & lineage tab (React Flow):**
  - Toolbar: graph selector (`Attack lineage` vs `Combined overview`), relation filter toggles (`spawns`, `derived_from`, `yields`, `proves`), search node by label, layout button (`Dagre/ELK layered layout` via `elkjs` or dagre library to lay out directed left-to-right DAG cleanly, auto-runs on load and on demand).
  - Custom node cards colored by type: goal (indigo), intent (blue), fact (slate/teal), finding (severity colored border + status badge). Node shows icon, truncated title, small status pill.
  - Click node -> right-side detail drawer with full text, timestamps, linked asset chips (click chip jumps asset view), linked evidence/finding IDs, `Re-queue` button on failed intents, navigation buttons to parent/child nodes ("Focus lineage" filters graph to ancestors+descendants of selected node).
  - Pan/zoom controls, minimap, fit-to-view button. Graph updates live via SSE invalidation debounced (1s) so view does not jitter constantly while reading (offer "Live layout" toggle default off once user manually drags nodes; preserve user positions in component state).
- **Coverage tab:**
  - Summary donut or stacked bar of `tested` (emerald), `in_progress` (blue), `untested` (gray) in-scope assets + coverage % large number; counts of observed out-of-scope neighbors separately.
  - Coverage table (Asset type, Value, State pill, Completed intents, Facts, Verified findings, Traffic count, Last activity) with filter tabs by state and `Import assets` button (opens Import modal for nmap XML, Burp XML, nuclei JSONL, CSV, JSON with drag-and-drop file upload and result summary toast). Clicking a row filters Exploration graph or opens Asset drawer showing everything done on that asset.
- **Assets tab (within task):** anchored and scoped assets for this task with actions `Anchor new asset`, `Remove from scope view` (sets `in_scope=false` with confirmation).
- **Findings tab:** embedded Findings component pre-filtered `task_id` (plus standalone excluded) with same rich features as global Findings page and task report quick-export button.
- **Retests tab:** table of retests in this task (`finding title`, `conclusion/status`, `started at`, `duration`, `session link`) with per-row `View session` (opens Chat deep link to retest session in read-only/inspect mode where user can continue asking questions) and `Cancel` while running.
- **Approvals tab:** inline ApprovalCards for pending approvals of this task (full details, schema-guided argument editor, diff view when edited, approve/reject buttons) plus recent decided history below.
- **Traces tab:** left pane list of intents with worker status; main pane step timeline of selected intent (each step collapsible card: tool call args formatted JSON / command syntax block, duration, exit code, output preview with "View full output" expanding virtualized text pane or download, links to related traffic rows). Top search bar **"Search all worker traces"** querying `/api/tasks/{id}/traces/search` with highlighted matches and click-to-jump into specific step.
- **Traffic tab (task-scoped):** same Traffic viewer pre-filtered to `task_id`.
- **Chat tab:** embedded `ChatPanel` defaults to **All sessions**, listing task, worker, retest, and standalone sessions across assessments with full history. A **Session scope** selector narrows the panel to **This assessment**. Viewing never creates a session; explicit **New chat** uses the selected scope or visible new-chat target. Mode, streaming, approvals, and context controls remain available.
- **Plan & goals tab:** left column Goal DAG tree/list with status badges and `+ Add goal` button and `Prove goal` modal (pick evidence items); right column `task_plans` todolist ordered steps with status dropdown (`pending`, `blocked`, `skipped`), prerequisite chips, linked `intent_id` link, `Edit` inline.
- **Workspace tab:** file tree/breadcrumb browser on left (`/workspace`), file preview pane on right (text syntax highlight up to 2 MB preview, images rendered via safe `<img>` to authenticated file endpoint, binary shows hex summary and download button), Upload button (multi-file with progress), Download file, Delete file (confirm).
- **Report tab:** Report configuration form (include verified findings checkbox checked, include candidates checkbox unchecked with warning, include retest outcomes checked, redact secrets toggle default checked, include HAR traffic checkbox, format checkboxes MD/HTML/PDF/CSV/ZIP), `Generate report` button -> shows generated reports list with timestamps, format badges, download buttons, and inline preview for Markdown/HTML. Optional **"Write executive summary with LLM"** toggle (runs reporter role asynchronously with progress spinner and never blocks deterministic report sections).

**FR-UI-05 Assessment workspace chat (`/tasks/:taskId?chat=open`)**
- Chat drawer within the assessment workspace:
  - Session pane: **Session scope** selector defaulting to **All sessions** across assessments and standalone contexts, with **This assessment** as the narrowing option; tabs `Task chats` and `Standalone` (plus filter `All`) further narrow the all-sessions view. `+ New chat` creates a `standalone` session by default with mode `recon` in the all-sessions view, or uses the current assessment when narrowed. The session list shows title, mode badge, and a small spinning indicator on active runs. Viewing never auto-creates a session.
  - Center pane: message stream with session header (`Title`, mode selector segmented control `Recon | Guided | Auto` switching Auto opens confirm dialog with autonomy checkbox, bound task chip if task session clicking opens task, model selector dropdown overriding `llm_profile_id` for this session, `Cancel run` button when active, `New chat`/`Export` actions).
  - Message bubbles: operator right-aligned compact card; assistant messages full-width clean prose (Markdown rendered via `react-markdown` + `rehype-sanitize` so model HTML cannot inject scripts/XSS -> mandatory XSS protection requirement!) with tool call collapsible cards inline (`bash`, MCP tools with args pretty-printed and syntax-highlighted command output, status icon success/error, duration, link to full artifact). Approvals render as prominent amber-bordered interactive `ApprovalCard` directly inline in the message flow (with full argument detail, schema-guided edit fields or raw JSON tab, diff summary when fields modified, policy scope target badge and `Scope OK` green or `Scope issue` red indicator, buttons `Approve`, `Approve edited`, `Reject` with reason prompt).
  - Bottom composer: auto-growing textarea (Enter sends, Shift+Enter newline; `Cmd+Enter` also sends), image attachment button (uploads to workspace/attachments artifact, attached chip preview; sends `image_artifact_ids`; images only passed to model if model profile supports vision setting `supports_vision` else shows warning), mode indicator hint text ("Mode: Guided. High-impact tools will ask for approval"), queue indicator if run currently active ("Agent is running; your message will be delivered as steering").
  - Right pane (optional collapsible context drawer): session Intel / anchored assets, open approvals for this session, recent facts, quick links to related task findings. Helps operator steer without losing thread context.

**FR-UI-06 Global Findings page (`/findings`)**
- Header: title + subtitle, Export dropdown (`Export CSV`, `Export JSON`, `Export full ZIP report`) respecting current filters and redaction toggle setting (with modal asking redaction yes/no on every export unless user pins preference).
- Six stat cards clickable as filters (active filter highlighted with ring): Total findings, Pending (candidate+pending), Critical, High, Medium, Low. (Also small verified count note.)
- View switcher segmented tabs: `All findings` | `Group by task` | `Group by asset`.
- Filter bar: search input, severity multi-pills, status dropdown (`All`, `Verified`, `Candidate`, `Pending`, `Retracted`), type (`vuln_type`) dropdown, task dropdown (includes `Standalone / unassigned`), sort dropdown (`By severity` default, `Newest`, `Oldest`, `Recently retested`).
- Table columns: expand chevron, Severity badge, Vulnerability name (title + 1-line description subtitle + traffic evidence count badge `Traffic evidence N records` derived from linked `traffic_interactions`), Assets (chips of anchored asset values), Status dropdown (`Verified` only changeable via Verify flow for verified status; dropdown offers allowed transitions: for candidate/pending `Verify...` opens verify modal requiring linked evidence, `Retract...` opens reason modal; never lets user flip candidate->verified without evidence check), Task (`Standalone` or task name clickable), Last retest badge (if any), Time, Actions (Retest flask icon -> opens Retest modal, Link evidence icon, Delete only via retract preference; hard delete finding available in overflow with audit warning).
- Expand row accordion (inline without navigation): reproduction steps, description, remediation, evidence cards with `sha256` prefix, reviewer, content preview, `View full artifact` modal, linked HTTP requests quick table (`method host path -> status`), verification records history, retest history with `View retest session` buttons.
- Grouped views: collapsible section per task name (with task status pill and verified count) or per asset value, headers with summary severity mini-bars. Standalone findings grouped under `Standalone (unassigned)`.
- Bulk selection checkbox enables bulk actions bar: `Assign to task` (moves selected standalone findings to chosen task), `Export selected ZIP`, `Retract` (bulk reason).

**FR-UI-07 Retest modal and flow UI**
- Clicking flask/Retest opens modal showing finding title, current verification status and latest retest conclusion, affected asset chips.
- Inputs: `Context / fix version notes` textarea (e.g., "Applied patch 2.3.1; retest from external only"), `Constraints` textarea (e.g., "Do not run brute force"), `Model profile` dropdown (default `retester` role binding), for standalone findings a scope confirmation input (target host/CIDR pre-filled from asset if IP/CIDR, user editable) + checkbox confirming authorization.
- Primary button `Start retest` (disabled while request in flight; shows existing running retest notice with link instead of allowing duplicate). On 202 response modal closes with toast "Retest started" and opens small non-blocking floating retest progress pill at bottom-right (or switches to Retest detail drawer) streaming session events; user can stay on Findings page while finding row shows animated `Retesting...` badge.
- Completion toast: green "Retest concluded: Fixed" / red "Still reproducible" / amber "Cannot confirm", with `View evidence` action opening finding drawer scrolled to latest retest block. Verdict block in finding shows conclusion, reasoning notes, linked evidence artifacts, and buttons `Set status Fixed` (manual disposition override writes audit note with actor/reason) or re-run.

**FR-UI-08 Traffic page (`/traffic`)**
- Top status strip: Recording proxy toggle status (from `/api/settings/proxy`: `Recording ON` green / `Recording OFF` gray with quick toggle button + confirmation), CA download button (`Download CA cert` + tooltip instructions), outbound proxy summary.
- Toolbar filters: search (`host` or `path`), task dropdown (`All`, specific task, `Standalone`), method multi-select, status class pills (`2xx`, `3xx`, `4xx`, `5xx`), scope flag (`Out-of-scope blocked` filter for debugging).
- Table: Time, Method colored mono badge (`GET` blue, `POST` green, `PUT` orange, `DELETE` red), Host:port, Path (truncated middle or ellipsis with copy button on hover), Status code pill (200 green, 404 gray, 500 red etc.), Size bytes human formatted, Duration ms, Task badge, Linked finding icon (if linked to finding or bound to tool execution). Clicking row opens right-side wide drawer (width ~65% viewport) with tabs:
  - `Overview` (timing, engagement, tool execution link button -> jumps Tool execution detail drawer, source sandbox IP, TLS info).
  - `Request` (headers key-value table with sensitive header values masked by default and `Reveal headers` click logged in audit; body viewer with syntax highlight for JSON/HTML/text, hex view toggle, size indicator and `Truncated at N MB` banner when `req_truncated` true).
  - `Response` (same for response headers/body, content-type formatting).
  - Actions bar: `Send to chat` (session picker dropdown -> appends context to chat), `Create finding from traffic` (opens pre-filled finding modal -> saves linked evidence), `Link to finding` (search existing finding select), `Download raw request/response`, `Copy as cURL` (client-side generated curl command string from method/URL/headers/body, sanitized preview, executed locally only if user pastes into terminal themselves).

**FR-UI-09 Tool executions and LLM recordings pages**
- Tool executions: filterable table (`task_id`, `tool_name` search, `exit_status` (`success`, `error`, `blocked`, `rejected`), `blocked_by_scope` true/false checkbox default off, date range). Row click opens detail drawer with full args JSON, `args_sha256`, approval card link (or "No approval required by policy"), full stdout/stderr artifact viewer tabs (`stdout`, `stderr`, `exit info`) with lazy load and download. Red badge `BLOCKED BY SCOPE` prominent when true.
- LLM recordings: table of `llm_call_records` (`created_at`, `profile_id` + model, `role` badge (`planner`, `worker`, `main_agent`, `retester`...), `status` pill, `input_tokens`/`output_tokens`/`cache_read_tokens`, `cost_usd` (`$0.0031` or `-`), `latency_ms`, link to task/session). Row click opens full conversation inspector showing message roles (system/user/assistant/tool), collapsible tool definitions summary, response content and tool calls JSON, so operator can debug why a local model did or didn't call tools.

**FR-UI-10 Assets page (`/assets`)**
- View switcher: `Table` | `Asset graph` (React Flow global or filtered company view).
- Filter bar: company filter dropdown, node type multi-filter, scope filter (`In scope` / `Out of scope` / `All`), search value, **Import assets** button (same Import modal: format auto-detected from extension with manual override, optional target task selector to attach `engagement_assets` and evaluate `in_scope`).
- Asset graph mode: React Flow layered tree (root_domain -> subdomain -> IP -> service -> endpoint), node color by type and ring/badge for coverage state (`tested` green ring, `in_progress` blue pulsing ring, `untested` gray, `out_of_scope` muted dashed), toggle "Highlight coverage for task: [dropdown]" so operator can color assets by coverage for any task.
- Node click drawer: canonical value + raw value, node_type, company, `in_scope` toggle switch (audited), metadata key-values, parents/children navigation links, tabs `Tested by (intents)`, `Facts`, `Findings`, `Traffic` with direct deep links.

**FR-UI-11 Settings pages**
- **LLM (`/settings/llm`):**
  - Global active defaults card: Default/planner/worker profile selectors and Save button (Local-only LLM switch removed; FR-3.10 local-only LLM network policy is **REMOVED** per operator decision on 2026-12-29; SSRF link-local/metadata protections remain enforced).
  - Profiles list as cards: name, protocol human-readable label badge, provider/model label, endpoint URL, concurrency (`max_concurrent` shown as `Unlimited` when 0 or unset, else integer), context window (`provider default` when blank), API key status (`Configured ...1234` or `Keyless local` or `Env: <name>` from `auth_method`), default badges, health badge, buttons `Test connection`, `Refresh served models` (shows served models and last-checked timestamp), `Test capabilities`, `Edit`, `Set default`, `Delete`.
  - Add/Edit modal: vendor-neutral provider presets (Custom OpenAI-compatible Chat, OpenAI Chat Completions, OpenAI Responses API, Legacy Text Completions endpoint, Anthropic Messages, Ollama Native local; presets fill defaults only and never lock protocol). Fields `name`, provider label, `protocol` (`openai_chat`, `openai_responses`, `openai_completions`, `anthropic_messages`, `ollama_native` with human labels), `base_url`, `auth_method` (`none`/`api_key`/`env`, mutually exclusive stored key vs env var), `model` (free text plus discovered-model datalist and select), optional `max_tokens`, optional `temperature`, optional `context_window_k`, optional `max_concurrent` (blank or 0 = unlimited), `timeout_s` default 300, `reasoning_effort`, `reasoning_budget_tokens`, and advanced JSON `extra_params` editor (merged into request body with reserved-key protection). Separate buttons `Discover Models`, `Test Connection` (tests unsaved editor values), and `Test Capabilities`.
  - Embedded Test result panel inside modal: green check "Connected in ... ms" + "Tool calling verified (native)" or amber tool-calling warning, plus `suggested_max_tokens` hint; capability panel displays Supported/Unsupported/Unknown badges per capability.
- **Agent (`/settings/agent`):** role cards/tabs for `decomposer`, `planner`, `worker`, `main_agent`, `reporter`, `retester`. Each editor has bound default LLM profile dropdown, max steps/tool calls per turn input, temperature input, large monospace system prompt textarea with line count and approximate token estimate, character limit 60,000, `Save` (shows diff summary and `prompt_is_custom` tag) and `Reset to default` (confirmation modal). Explain global scope of prompt edits ("Applies to new runs and next LLM calls; in-flight turns keep their initial prompt snapshot unless next turn reloads it").
- **MCP (`/settings/mcp`):**
  - Server table: Name, Transport badge (`stdio`/`http`), Command or URL summary, Enabled switch, Status badge (`Running` green, `Starting` blue, `Degraded` amber, `Failed` red with hover tooltip `last_error`, `Stopped` gray), Tool count, Actions (`Test & list tools` opens modal showing live schemas, `Restart`/`Reload`, `Edit`, `Delete`).
  - Add/Edit form: name (unique regex), transport radio -> fields `command` + `args` list editor (each arg separate string input row so no shell parsing mistakes, "Add argument" button) + `env` key-value editor with `secret` checkbox per key (checked keys encrypted at rest) OR `url` + headers key-value editor with secret checkboxes, `enabled` toggle, `trust` label, timeout fields. `Save & test connection` optional button flow runs test and displays discovered tools before confirming enable.
  - Top button **Reload MCP servers** reconciles all enabled servers and updates catalog + `skill_governance`, showing toast summary (`reloaded: N servers, M tools; governance documented for K skills`).
- **Skill (`/settings/skills`):**
  - Summary pills of trust counts (`builtin`, `reviewed`, `unreviewed`, `quarantined`) + `Block unreviewed skills` switch in policy section (explaining default off, quarantined always blocked).
  - Filterable table (`name`, category, server/origin, version, permissions tags, trust dropdown selector, installed status). Changing `trust` to `quarantined` updates immediately and toasts "Tool quarantined: hidden from agents and blocked at execution". `Review diff` button opens catalog review modal (added/changed/removed skill entries from latest `skills/review`), `Document` button updates governance ledger docs.
- **Tool (`/settings/tools`):** two sections: (1) Read-only Armory tool catalog viewer with category filter and install status inside sandbox image (queried via sandbox-manager `list_binaries` check cached) and editable per-tool `low_impact` / target field overrides; (2) **Custom CLI tools** CRUD table + modal builder: name, description, safety category dropdown, sandbox executable binary name (validated regex no spaces/shell chars), parameter builder rows (parameter name, flag prefix like `--host` or positional toggle, type `string|integer|boolean`, required bool, description for model schema) -> generates `input_schema` and `argv_template` automatically with live preview of example argv array (shows tokens, no raw shell). `Test in sandbox` button (requires `confirmed: true` checkbox, runs in isolated sandbox with harmless sample args user fills and shows stdout/exit code).
- **Approval records (`/approvals`):**
  - Top tabs: `Pending approvals` (with big count) and `Decision history` (all approved/rejected rows filterable by task, decision, date).
  - Pending approvals rendered as stacked expandable **Approval detail cards** (rich format):
    - Header: tool name mono + safety category pill (`exploit` red, `scan` blue) + task link + worker badge + policy revision chip + relative waiting time ("Waiting 2m 14s").
    - Risk summary line (template-based plain language: e.g., "Runs nmap network scan against 10.10.0.5 within task scope" or "Targets outside engagement scope" red).
    - Arguments section with two tabs: `Form editor` (schema-guided inputs rendered from `input_schema` types: strings, integers with min/max, enums dropdown, booleans switch, arrays of strings tag input, required field asterisk and inline validation error messages) and `Raw JSON` (monospace editor with format button and JSON validation message). Both tabs share same `args` state so switching tabs never loses edits (invalid JSON in Raw tab blocks approve with inline message).
    - Diff indicator when args differ from requested: list of `field: old -> new` lines + computed new `args_sha256` short hash shown.
    - Action row: `Approve` (or `Approve with edits` label dynamically switches when args dirty), `Reject` (opens inline reason input optional with quick reject one-click for plain reject), trust dropdown `Approve once` / `Always allow this tool in this task` / `Allow this command prefix in this task` (stored via `trusted_rules` with clear hint scoped to this task only).
  - Keyboard accessibility: focus moves to first pending card or next pending card after decision, `A` approve (only when not typing in input and card focused; use explicit shortcut hint badge to avoid accidental keypresses: better `Ctrl+Enter` or `Alt+A` with focus safety, document exact shortcuts in tooltip), `Esc` clears selection. Prioritize clarity over single-key accidental approvals.
  - Decision history table: time, task, tool, final args preview (click expand), decision pill, decided_by, decided_via, invalidation reason if policy-stale rejected.
- **System settings (`/settings/system`):** card grid layout with clean sections:
  - Version & container info: current app version, Alembic revision, SQLite library version, DB file size, sandbox image tag/digest, `Check for updates` button (explicit click checks GitHub releases if internet allowed, displays release notes link, no auto-download self-updater in container), instructions card showing upgrade command (`docker compose pull` or `./install.sh --update` which pulls/rebuilds and runs `docker compose up -d` after automatic backup).
  - Concurrency & budgets defaults card: default workers per task, max running tasks, global worker cap, default budget values.
  - Proxy & traffic capture card: master toggle, outbound upstream proxy URL (HTTP/HTTPS/SOCKS5 with password masked) + `Test upstream proxy` button, auto-bind HTTP traffic to new findings toggle (default off with explanation about token/DB cost), binary body capture toggle, `Download MITM CA certificate` button + OS/browser install help accordion.
  - Scope & safety card: `Block unreviewed skills` switch, per-category global `always_ask` defaults.
  - Report & export defaults card: default redact toggle, default include candidate toggle (off), report author/company footer fields.
  - Backup & restore card: `Create backup now` button with progress bar, list of backups with size/date/download, Restore upload form with warning modal explaining maintenance restart and typing `RESTORE`, plus CLI fallback commands `./backup.sh` and `./restore.sh <file>`.
  - Appearance & admin account card: theme selector (`Light`, `Dark`, `System`), brand name input (renames UI wordmark from Mendicant to user's custom brand without code rebuild; persisted in `app_settings` `brand_name` and served in `/api/settings/public-ui` public boot config), `Change admin password` button/modal, active sessions info and `Log out`.
- **Logs (`/settings/logs` or sidebar Logs):** dark code-style log viewer polling or SSE-backed tail of `/data/logs/app.log` redacted entries, level filter buttons (`DEBUG`, `INFO`, `WARN`, `ERROR`), text filter, pause live tail button, download redacted logs button (for sharing issues safely).

---

## 11. Docker, sandbox, and network architecture

### 11.1 Compose topology (production default)

`docker-compose.yml` at repository root (single command `docker compose up -d --build`):

- **Networks:**
  - `public-egress-net`: standard bridge network (`driver: bridge`) with internet egress. Attached to `app` (for cloud LLM APIs and outbound HTTPS) and `proxy` (for upstream target connections). Docker image pulls happen via the Docker daemon, not container networks.
  - `control-net`: `internal: true` bridge with no internet egress, attached ONLY to `app` and `sandbox-manager`. Used exclusively for `app` <-> `sandbox-manager` control API traffic. `proxy` is deliberately NOT on `control-net`, so a compromised proxy cannot reach the Docker-socket-bearing `sandbox-manager`.
  - `ingest-net`: `internal: true` bridge with no internet egress, attached ONLY to `app` and `proxy`. Used for `proxy` -> `app` traffic ingest push and `app` -> `proxy` listener/scope configuration calls.
  - Per-task sandbox bridges (`mend-sb-<task_id_prefix>`) created dynamically by `sandbox-manager`. Sandboxes are attached ONLY to their own task bridge (plus `proxy` is attached to each task bridge for interception). `sandbox-manager` is never attached to task bridges, and task bridges in `proxy_only` mode have `internal=True`.
- **Volumes:**
  - `mendicant-data` (named volume mounted at `/data` in `app`: SQLite `mendicant.db` + WAL/SHM, `/data/backups`, `/data/logs`, `/data/secret.key` if env key not supplied).
  - `proxy-data` (named volume mounted at `/data/proxy` in `proxy` only: CA cert `0644` and CA private key `0600` owned by proxy container runtime UID `10001`, never mounted into `app` or sandboxes).
  - Task workspace volumes created dynamically by Docker from container `Mounts` (`Type=volume`, `Target=/workspace`, `VolumeOptions.Labels` carrying `mendicant.managed=true` and task labels), named `mendicant-ws-<task_id>` (never pre-created via `volumes.create`, which creates root-owned volumes without copying image mountpoint ownership). Docker copies the image's `/workspace` ownership (`10001:10001`) into fresh named volumes. Container PID 1 and every `exec` run directly as `user="10001:10001"` (no root init, no `gosu`, compatible with `cap_drop: [ALL]` and `no-new-privileges`). CA trust init runs non-root in writable `/tmp/mendicant-ca` (see 16.3 rev 1.3.1).

### 11.2 Compose YAML reference (illustrative baseline to implement)

```yaml
name: mendicant

services:
  app:
    build:
      context: .
      dockerfile: docker/Dockerfile.app
    image: mendicant/app:${MENDICANT_TAG:-0.2.0a1}
    restart: unless-stopped
    init: true
    command: ["python", "-m", "uvicorn", "mendicant.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8787", "--workers", "1", "--no-access-log"]
    environment:
      MENDICANT_DATABASE_URL: sqlite+aiosqlite:////data/mendicant.db
      MENDICANT_SECRET_KEY: ${MENDICANT_SECRET_KEY:?Set in .env}
      MENDICANT_INTERNAL_TOKEN: ${MENDICANT_INTERNAL_TOKEN:?Set in .env}
      MENDICANT_SANDBOX_TOKEN: ${MENDICANT_SANDBOX_TOKEN:?Set in .env}
      MENDICANT_SANDBOX_URL: http://sandbox-manager:8790
      MENDICANT_PROXY_CONTROL_URL: http://proxy:8791
      MENDICANT_SANDBOX_IMAGE: mendicant/sandbox:${MENDICANT_TAG:-0.2.0a1}
      MENDICANT_SETUP_TOKEN_FILE: /data/setup_token.txt
      WEB_CONCURRENCY: "1"
    extra_hosts:
      - "host.docker.internal:host-gateway"
    ports:
      - "${MENDICANT_BIND_HOST:-127.0.0.1}:${MENDICANT_PORT:-8787}:8787"
    volumes:
      - mendicant-data:/data
    networks:
      - public-egress-net
      - control-net
      - ingest-net
    read_only: true
    tmpfs:
      - /tmp:size=128m,mode=1777
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8787/api/ready', timeout=3)"]
      interval: 10s
      timeout: 5s
      retries: 12
      start_period: 20s
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL

  proxy:
    build:
      context: .
      dockerfile: docker/Dockerfile.proxy
    image: mendicant/proxy:${MENDICANT_TAG:-0.2.0a1}
    restart: unless-stopped
    init: true
    command: ["python", "-m", "mendicant.proxy.service"]
    environment:
      MENDICANT_INTERNAL_TOKEN: ${MENDICANT_INTERNAL_TOKEN:?Set in .env}
      MENDICANT_APP_INGEST_URL: http://app:8787/internal/traffic/ingest
      MENDICANT_PROXY_CA_DIR: /data/proxy
      MENDICANT_PROXY_CONTROL_BIND: ingest-net
      MENDICANT_PROXY_HEALTH_BIND: 127.0.0.1
    volumes:
      - proxy-data:/data/proxy
    networks:
      - public-egress-net
      - ingest-net
    read_only: true
    tmpfs:
      - /tmp:size=128m,mode=1777
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8792/healthz', timeout=3)"]
      interval: 10s
      timeout: 5s
      retries: 6
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL

  sandbox-manager:
    build:
      context: .
      dockerfile: docker/Dockerfile.sandbox-manager
    image: mendicant/sandbox-manager:${MENDICANT_TAG:-0.2.0a1}
    restart: unless-stopped
    init: true
    command: ["uvicorn", "mendicant.sandbox.docker_manager:app", "--host", "0.0.0.0", "--port", "8790", "--workers", "1"]
    environment:
      MENDICANT_SANDBOX_TOKEN: ${MENDICANT_SANDBOX_TOKEN:?Set in .env}
      MENDICANT_PROXY_CONTAINER: mendicant-proxy-1
      MENDICANT_ALLOWED_SANDBOX_IMAGES: ${MENDICANT_SANDBOX_IMAGE:-mendicant/sandbox:0.2.0a1}
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    networks:
      - control-net
    security_opt:
      - no-new-privileges:true

volumes:
  mendicant-data:
  proxy-data:

networks:
  public-egress-net:
    driver: bridge
  control-net:
    internal: true
    driver: bridge
  ingest-net:
    internal: true
    driver: bridge
```

Notes on Compose behavior:
- Container listens `0.0.0.0` **inside its own container namespace**. Docker host publishing is controlled by `MENDICANT_BIND_HOST` and defaults to loopback `127.0.0.1`; explicit values include a specific host IPv4 or `0.0.0.0`. Non-loopback publishing permits direct IP-literal Host/Origin sign-in while DNS names still require `MENDICANT_PUBLIC_ORIGIN`. No `ports` entry exists for `proxy` or `sandbox-manager` (neither is reachable from host network directly, only via internal Docker networks).
- `sandbox-manager` is attached **only** to `control-net` (`internal: true`), which contains only `app` and `sandbox-manager`. Sandboxes are never attached to `control-net` or `ingest-net` and therefore cannot route to `sandbox-manager` or `app` internal ingest endpoints at the Docker bridge level.
- `proxy` is attached to `public-egress-net`, `ingest-net`, and (dynamically, via `docker network connect` by `sandbox-manager`) to each active task bridge. On task bridges `proxy` opens ONLY its per-task MITM listener socket. It never binds its control API or health endpoint to any task bridge address.
- **Per-task MITM listener binding and task attribution (hard requirement):** `proxy` allocates one unique TCP port per active task (pool `18700..18999`, persisted in SQL `tasks.proxy_port` and proxy runtime state). It binds that listener socket **only to `proxy`'s own IP address on that task's bridge interface** (never `0.0.0.0`). Because Docker embedded DNS resolves the service name `proxy` to `proxy`'s interface IP on the caller's own bridge, sandboxes are given `HTTP_PROXY=http://proxy:<task_port>` and `HTTPS_PROXY=http://proxy:<task_port>` and connect to the right listener without any headers.
- **Why attribution cannot be spoofed:** task identity is derived from the local destination socket (interface IP + port) that accepted the connection, and the scope ACL for that listener is loaded from SQL for that specific task. A sandbox in task A cannot connect to task B's listener socket because `proxy`'s task B IP exists on task B's bridge only (and listener is bound to that specific IP, not wildcard). Even a forged `X-Mendicant-Task` or `X-Forwarded-For` header is ignored for attribution and logged as a policy anomaly. Verified in L4 tests.
- **Proxy control and health endpoints:** proxy health endpoint listens on `127.0.0.1:8792` inside the proxy container network namespace only (reachable by Docker HEALTHCHECK via loopback, invisible to every bridge). Proxy control API (register/update/remove task listener with `{task_id, port, bridge_name, scope_snapshot_version}`) binds ONLY to `proxy`'s IP on `ingest-net` (port `8791`), requires `Authorization: Bearer <MENDICANT_INTERNAL_TOKEN>`, and is therefore reachable only by `app`. `proxy` pushes traffic batches to `http://app:8787/internal/traffic/ingest` over `ingest-net` with the same bearer token.
- `app` serves the proxy CA **public certificate** (`GET /api/traffic/ca-cert`, authenticated admin route) for consultant browsers/tools on host; CA private key stays solely in `proxy-data` volume.

### 11.3 `sandbox-manager` sidecar contract

The `app` container never mounts `/var/run/docker.sock`. Only `sandbox-manager` mounts the socket, read-write, and exposes a narrow HTTP API on `control-net` only (`internal: true`, no published host ports).

**Authentication:** every request requires `Authorization: Bearer <MENDICANT_SANDBOX_TOKEN>` plus constant-time comparison. Requests from any IP not on `control-net` are dropped by Docker networking itself.

**Endpoints:**

| Method and path | Purpose | Hard guardrails |
| --- | --- | --- |
| `POST /v1/sandboxes` | Create per-task network (if needed), attach `proxy` if MITM enabled, create workspace volume, start container | `image` must match `MENDICANT_ALLOWED_SANDBOX_IMAGES` exact allowlist (default only `mendicant-sandbox:<pinned-tag>`); reject `privileged`, `cap_add`, `pid_mode=host`, `network_mode=host`, any bind mount whose source starts with `/` (host paths forbidden); only named volumes prefixed `mendicant-ws-` allowed |
| `POST /v1/sandboxes/{task_id}/exec` | Run command (argv list, never a shell string unless the agent explicitly invokes `bash -lc` inside its own sandbox) with timeout and output cap | `task_id` must map to an existing labeled sandbox owned by this Mendicant instance (`mendicant.managed=true`); timeout clamp `[1, 1800]`s; stdout/stderr capped at 4 MiB per stream before truncation marker; returns `{exit_code, stdout, stderr, duration_ms, truncated, timed_out}` |
| `POST /v1/sandboxes/{task_id}/stop` | Stop task container (keeps volume and container for resume) | Graceful `SIGTERM` then `SIGKILL` after 10s |
| `POST /v1/sandboxes/{task_id}/start` | Restart stopped task container for resume | Re-validates labels and network mode |
| `DELETE /v1/sandboxes/{task_id}` | Destroy container, task bridge network, and optionally workspace volume (`?keep_volume=true` default true on task completion, false only on explicit user delete-data action) | Never deletes volumes without `mendicant.managed=true` label |
| `GET /v1/sandboxes` | List managed sandboxes and state (used by orphan reconciliation) | Label-filtered to `mendicant.managed=true` only |
| `GET /v1/images/{image}/binaries` | Inspect available tool binaries inside a fresh ephemeral sandbox container (`command -v ...` batch check) | Image allowlist enforced; ephemeral container auto-removed |

**Resource and security defaults applied by `sandbox-manager` on every container create (caller cannot override downward):**
- `user="10001:10001"` (non-root; raw packet tools that strictly need `CAP_NET_RAW` get `cap_add=["NET_RAW"]` only, never `SYS_ADMIN` or `SYS_PTRACE`).
- `pids_limit=512`, `mem_limit` default `2g` (configurable per task within `[256m, 8g]`), `nano_cpus` default `2.0` CPU.
- `security_opt=["no-new-privileges:true"]`, `cap_drop=["ALL"]` plus only explicitly required caps (`NET_RAW` in `bridge_egress` mode).
- `read_only=True` root filesystem with tmpfs mounts at `/tmp` (`size=512m`) and `/home/sandbox` (`size=128m`), plus writable named volume mounted only at `/workspace`.
- Labels on every resource: `mendicant.managed=true`, `mendicant.task_id=<uuid>`, `mendicant.engagement_id=<uuid>`, `mendicant.instance=<instance_id>` (random per-install ID stored in `/data/instance_id`) so two Mendicant installs on one Docker host never touch each other's sandboxes.
- Fixed container/network/volume naming: `mendicant-sbx-<task_id_prefix>`; caller-supplied names are never passed to Docker.

**Orphan reconciliation:** on `app` startup and every 60s, `app` lists running tasks in SQL and calls `GET /v1/sandboxes`. Sandboxes labeled with this `instance_id` whose `task_id` is terminal or unknown in SQL are stopped and removed. Sandboxes for `interrupted` tasks are stopped and kept until user resumes or deletes.

### 11.4 Sandbox network modes and containment honesty

| Mode | Docker network config | What it stops | What it does NOT stop (UI badge text) |
| --- | --- | --- | --- |
| `bridge_egress` (default for CTF/labs) | Dedicated per-task bridge with outbound NAT (`internal=False`). DNS via Docker embedded DNS. `proxy` attached with a task-specific listener IP/port; HTTP tools (`http_request`, `nuclei`, `httpx`, `curl` wrapper, browser) forced through scoped MITM proxy via env (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` for supported clients) and proxy URL ACL | Scope enforced at policy gate on tool target arguments and at HTTP proxy layer for proxied protocols | Raw `bash` commands using raw sockets (`nmap -sS`, custom Python sockets) can reach any IP the bridge can route to. UI badge: **"Policy gate (bash can bypass network scope)"** |
| `proxy_only` (strict engagement mode) | Dedicated per-task Docker bridge created with `internal=True` (no external gateway/NAT route off-host). The only non-internal peer on that bridge is `proxy` (attached by `sandbox-manager` via `docker network connect`) and `sandbox-manager` does not attach to task networks | Even raw sockets from `bash` cannot route to the internet or other LAN hosts, because the bridge has no external route. All TCP traffic that can leave must go to the proxy socket on that bridge, which enforces `Scope` host/port ACLs on `CONNECT` and plain HTTP before opening an upstream socket | Outbound non-proxy-aware raw tools that do not honor proxy env fail closed (no connectivity) rather than leaking. UI badge: **"Network-contained (proxy only)"** |

**Mandatory network-level denials in ALL modes (enforced both in policy gate and in `proxy` upstream ACL, independent of engagement scope):**
- Cloud metadata endpoints: `169.254.169.254`, `169.254.170.2`, `fd00:ec2::254`, `metadata.google.internal` (unless user explicitly adds to a narrow metadata opt-in allowlist, disabled by default and never enabled by scope CIDRs alone).
- Docker control sockets, link-local ranges `169.254.0.0/16` (except explicit scope allow if ever requested, default deny), IPv6 link-local `fe80::/10` for metadata.
- RFC1918 / loopback ranges of the Docker host itself: `proxy` and policy gate block `127.0.0.0/8`, `::1`, Docker bridge gateway IPs (e.g. `172.17.0.1`, the `control-net` gateway, `host.docker.internal`) unless the target falls inside an explicit engagement scope CIDR AND the target is not `control-net` or host loopback. `control-net` subnets are unconditionally blocked from sandboxes because sandboxes are never attached to `control-net`.

**Host LLM access (Strata on host V100S rig):** if the user's Strata OpenAI-compatible server runs on the Docker host, `app` reaches it via `host.docker.internal:<port>` (Compose `extra_hosts: ["host.docker.internal:host-gateway"]` on `app` only). Sandboxes do NOT get `host.docker.internal` unless explicitly needed, and never for LLM traffic (all LLM calls originate in `app`).

### 11.5 Images and Dockerfiles

All Dockerfiles live in `docker/` in the repo. CI builds and pushes to `ghcr.io/<owner>/mendicant-{app,proxy,sandbox,sandbox-manager}` with immutable version tags plus digest pinning in released `docker-compose.yml`.

1. **`docker/Dockerfile.app` (multi-stage):**
   - Stage 1 `node:22-bookworm-slim`: `npm ci` with committed `package-lock.json`, `npm run build` -> `/build/web/dist`.
   - Stage 2 `python:3.12-slim-bookworm`: install Python deps from pinned `requirements.lock` (hash-locked via `pip install --require-hashes` or `uv pip sync --require-hashes`), copy `backend/` and built `web/dist` into `/opt/mendicant/web/dist`. Run `alembic upgrade head` on startup (entrypoint runs migration command before starting Uvicorn, guarded by migration lock; automatic pre-migration SQLite `.backup()` snapshot taken first).
   - Non-root user `mendicant` (UID `10001`). `/data` volume owned by `10001`. `HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8787/api/ready')"` with start period 20s.
   - Command (exec form JSON so Uvicorn receives SIGTERM directly as PID 1): `["python", "-m", "uvicorn", "mendicant.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8787", "--workers", "1", "--no-access-log"]` (access logging handled by app middleware with redaction).

2. **`docker/Dockerfile.proxy`:**
   - Base `python:3.12-slim-bookworm` plus `mitmproxy` pinned version installed from hash-locked requirements (MIT license).
   - Uses `mitmproxy` as an embedded Python library (`mitmproxy.tools.dump` / `DumpMaster` programmatic addon API), not the interactive mitmweb UI. One `DumpMaster` instance per task listener with a custom addon implementing: per-listener task binding, scope and deny ACL on `requestheaders`/`http_connect` before upstream connect, request/response body capture (streaming for large bodies up to 25 MiB cap, SHA-256 always computed over full stream), redaction tag hooks, and batched push to `app` ingest endpoint.
   - Non-root user, CA generated on first boot into `/proxy-data/ca/` (`mitmproxy-ca-cert.pem`, `mitmproxy-ca.pem` with key `0600`).

3. **`docker/Dockerfile.sandbox`:**
   - Base `python:3.12-slim-bookworm` (or `debian:bookworm-slim` with Debian `python3`) pinned by digest at release build time, per owner decision 2026-12-28: lean Python + common recon tools by default for smaller attack surface and faster build. Kali-based toolbox (`kalilinux/kali-rolling` + explicit package list, never `kali-linux-default`) and heavy wordlist bundles are deferred to optional image profiles (`Dockerfile.sandbox-kali` not required for M2 default gates).
   - Curated packages: `nmap`, `masscan`, `ffuf`, `gobuster`, `feroxbuster`, `nikto`, `sqlmap`, `nuclei`, `httpx-toolkit` (or `httpx` from pinned Go release verified by SHA256), `naabu`, `subfinder`, `dnsutils`, `whois`, `curl`, `wget`, `python3`, `python3-pip`, `impacket-scripts` / `python3-impacket`, `netcat-openbsd`, `socat`, `git`, `jq`, `ca-certificates`, `wordlists` (seclists minimal or rockyou link). Exact package list lives in `docker/sandbox-packages.txt` and is printed in UI Armory page.
   - Creates user `sandbox` UID `10001` with `/workspace` home/workdir.
   - Entrypoint wrapper `/usr/local/bin/mendicant-sandbox-init` runs directly as `10001:10001` (refuses UID 0 and refuses any `PRIVATE KEY` material with exit 70). It builds a combined public CA bundle at `/tmp/mendicant-ca/ca-certificates.crt` (copy of `/etc/ssl/certs/ca-certificates.crt` plus public `MENDICANT_CA_CERT_PEM` proxy cert, also saved at `/tmp/mendicant-ca/mendicant-proxy.crt`), writes `/tmp/mendicant-ca/.ready` last, and `exec`s the container command without any privilege change. Container env and every sidecar `/exec` request set `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, and `REQUESTS_CA_BUNDLE` to `/tmp/mendicant-ca/ca-certificates.crt` (because `docker exec` inherits container config env, never PID 1's runtime `export`s), plus `HTTP_PROXY`/`HTTPS_PROXY` pointing at the task-specific listener URL and empty `NO_PROXY`.
   - CA private key never enters any sandbox container or volume.

4. **`docker/Dockerfile.sandbox-manager`:** `python:3.12-slim-bookworm` with pinned Docker SDK for Python (`docker>=7,<8`) + FastAPI + Uvicorn (1 worker), non-root user added to host `docker` group via `group_add` GID passed from `.env` (`DOCKER_GID` auto-detected by `install.sh` via `stat -c %g /var/run/docker.sock`). No shell tools beyond Python stdlib.

### 11.6 Lifecycle scripts and upgrades

**`install.sh` (bash, `set -euo pipefail`, LF endings):**
1. Checks Docker Engine >= 24 and Compose v2 plugin, checks `openssl` or Python for randomness.
2. Creates `.env` (mode `0600`) if absent with generated hex secrets: `MENDICANT_SECRET_KEY` (32 random bytes hex/base64url), `MENDICANT_SANDBOX_TOKEN`, `MENDICANT_INTERNAL_TOKEN`, `DOCKER_GID`. Never overwrites an existing `.env` unless `--rotate-secrets` is explicitly passed (which warns that encrypted LLM keys must be re-entered if `MENDICANT_SECRET_KEY` changes).
3. Builds images locally by default (`docker compose build`) OR pulls pinned release images when `--pull` is passed. Source-build default is a supply-chain feature for security researchers.
4. Runs `docker compose up -d`, polls `http://127.0.0.1:${MENDICANT_PORT:-8787}/api/ready` up to 180s.
5. Prints URL, initial setup token retrieval command (`docker compose exec app cat /data/setup_token.txt`), and next step to open Settings -> LLM Profiles.

**`scripts/backup.sh` / `scripts/restore.sh` and in-app backup API:**
- Backup uses SQLAlchemy connection executing SQLite online backup API (`sqlite3.Connection.backup` via sync driver in a thread with progress pages, or `VACUUM INTO '/data/backups/<ts>.db'` inside a short exclusive transaction; `VACUUM INTO` is simplest and atomic and produces a compacted standalone file). Then copies into a tar archive: `manifest.json` (version, Alembic revision, sha256 of DB and each blob, created_at, instance_id), DB snapshot, and `blobs/` referenced evidence files. Streams tar.gz to browser or writes to `/data/backups/`.
- Restore validates manifest signature/checksums, checks Alembic revision compatibility (refuses downgrade), stops engine workers and waits for zero active runs, writes restored DB via `.backup()` over a staging file then atomic `os.replace`, restores blobs into staging then swaps, runs `PRAGMA integrity_check` and `PRAGMA foreign_key_check`, resumes engine. Full restore requires container restart only if schema changed (handled by post-restore `alembic upgrade head`).

**Upgrades:** user runs `git pull && docker compose build && docker compose up -d` (or `install.sh --upgrade` wrapping it). Entrypoint automatically takes a pre-migration SQLite backup (`/data/backups/pre-upgrade-<revision>-<ts>.db`) before running `alembic upgrade head`. No self-updating binary inside the container.

## 12. Security model (FR-SEC)

Mendicant is an offensive security tool that itself becomes a high-value target if exposed (compromised consoles expose client scope, credentials, findings, and LLM API keys). Security requirements below are release blockers, not nice-to-haves.

### FR-SEC-01 Authentication and sessions
- Single local admin account in `users` table (v1 supports exactly one active admin row; multi-user deferred).
- First-run bootstrap: on startup, if no admin password hash exists, generate a random 32-byte URL-safe setup token, write to `/data/setup_token.txt` with mode `0600` (and log a single line telling operator where to read it, never logging the token value itself). Setup token expires after 24 hours or first successful use; a new one can be generated via `docker compose exec app mendicant-admin reset-setup-token` CLI.
- `/api/auth/setup` accepts `{setup_token, password}` (password min 12 chars, zxcvbn-style strength check or entropy >= 60 bits). Sets Argon2id hash (`argon2-cffi` default params, time_cost=3, memory_cost=64 MiB, parallelism=2) and invalidates setup token.
- Password login `POST /api/auth/login` returns opaque 256-bit random session token in cookie `mendicant_session` with `HttpOnly`, `SameSite=Lax`, `Path=/`, and `Secure` when request came over TLS or `MENDICANT_SECURE_COOKIES=true`. Only SHA-256(token) stored in `auth_sessions.token_hash`. Idle timeout 12h, absolute lifetime 7 days, sliding renewal on activity. Logout and password change revoke sessions (`revoked_at`).
- Rate limiting on `/api/auth/login` and `/api/auth/setup`: max 5 attempts per minute per source IP, exponential lockout up to 15 minutes after 20 failures, recorded in audit events.

### FR-SEC-02 CSRF, Origin, and browser headers
- All state-changing non-GET routes require `X-CSRF-Token` header matching cookie `mendicant_csrf` (double-submit cookie readable by frontend JS, rotated on login). Also verify `Origin`/`Referer` matches configured public origin when `MENDICANT_PUBLIC_ORIGIN` is set (default allows `http://localhost:<port>` and `http://127.0.0.1:<port>`).
- Internal endpoints (`/internal/traffic/ingest`, `/internal/proxy/events`) are exempt from CSRF but require `Authorization: Bearer <MENDICANT_INTERNAL_TOKEN>` and are reachable only from `proxy` (for `/internal/traffic/*` over `ingest-net`). `app` firewall middleware rejects `/internal/*` requests whose peer IP is not `proxy`'s `ingest-net` IP.
- Response headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` (or CSP `frame-ancestors 'none'`), `Referrer-Policy: no-referrer`, strict `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'`. No CDN scripts or fonts.

### FR-SEC-03 Secret encryption and redaction
- LLM API keys, MCP server env secrets, and HTTP header secrets in custom tools encrypted at rest with AES-256-GCM (`cryptography.hazmat.primitives.ciphers.aead.AESGCM`), 96-bit random nonce per value, associated data = row ID + column name (prevents swapping ciphertext between rows).
- Master key from `MENDICANT_SECRET_KEY` env if provided; otherwise auto-generated on first boot and stored at `/data/secret.key` mode `0600`. Key rotation command re-encrypts all ciphertext columns transactionally (each row update its own short tx, resumable).
- API responses NEVER return plaintext key material after creation: `api_key` fields are write-only, returned as `key_hint` (last 4 chars only if length >= 12, otherwise `"****"`). Revealing a secret requires an explicit `POST .../reveal` endpoint, password re-auth or fresh session (<5 min old), and writes an `audit` event.
- Child MCP server processes receive a minimal clean environment (`PATH`, `HOME`, `LANG`, `SSL_CERT_FILE`, plus explicitly configured MCP env vars), never inheriting `app` process env (`MENDICANT_SECRET_KEY`, DB credentials, internal tokens stripped). Same for `sandbox-manager` exec env (never pass `MENDICANT_*` tokens into sandboxes).
- Automatic secret redaction in logs, SSE telemetry, and exported reports (when `redact_secrets=true`): known LLM key patterns (`sk-...`, `sk-ant-...`), `Authorization: Bearer ...` headers from config, and any string equal to a stored LLM API key. Raw evidence captured during an engagement (flags, dumped hashes, target passwords, request bodies) is engagement data, NOT redacted inside SQL `evidence_blobs` or raw artifact storage. UI marks evidence items `contains_sensitive` and requires explicit confirmation when exporting unredacted reports or downloading raw captures. Screenshots/exports intended for sharing default to `redact_secrets=true` and redact flag-like patterns only in redacted exports (`flag{...}` optional checkbox, off by default because false positives corrupt normal technical text).

### FR-SEC-04 SSRF and parser hardening
- User-supplied URLs for LLM base URLs, MCP HTTP servers, and proxy upstream targets validated: http/https schemes only, no `file://`, `gopher://`, `ftp://`, `unix://`. LLM and MCP URLs MAY point to RFC1918/loopback (user runs local Strata/vLLM), but never `169.254.169.254` or link-local metadata. Redirects on LLM/MCP HTTP clients disabled (`follow_redirects=False`) so a local LLM endpoint cannot redirect into cloud metadata.
- XML imports (Nmap `-oX`, Burp) parsed with `defusedxml.ElementTree` only (blocks billion laughs and external entity expansion).
- ZIP artifact imports checked for Zip Slip: reject entries with absolute paths, `..` components after normalization, symlink entries, or total uncompressed size > 2 GiB / compression ratio > 100:1. Extraction paths verified with `Path.resolve().is_relative_to(dest.resolve())`.
- Evidence blob download serves `Content-Disposition: attachment; filename="<sanitized>"` and `Content-Type: application/octet-stream` (or safe image types rendered via sandboxed `<img>` only), never inline `text/html` or `image/svg+xml` without sandboxed blob URL. Report HTML export escapes all finding/evidence text (or sanitizes via allowlist sanitizer) so a target's XSS payload cannot execute when the consultant opens their report.

### FR-SEC-05 Container and host boundary
- `app` container: non-root UID `10001`, `cap_drop: ALL`, `security_opt: no-new-privileges:true`, read-only rootfs with tmpfs `/tmp`, and writable persistent volume `/data` only. `app` never mounts `proxy-data` (CA private key lives only in the `proxy` container volume), has NO `/var/run/docker.sock`, and has NO host bind mounts.
- `sandbox-manager` container: mounts `docker.sock` (inherent privilege acknowledged in risk register), `cap_drop: ALL`, `no-new-privileges`, non-root with `DOCKER_GID` group only. Exposes only internal network API.
- Sandboxes: as specified in 11.3 and 11.4, never attached to `control-net`, never holding CA private key or Mendicant secrets.
- Audit logging: login success/fail, setup, scope changes, approval decisions, trusted rule creation/deletion, secret reveal, report unredacted export, backup download, retest launch, emergency stop. Stored in `audit_events` (append-only from app code; retention 90 days) with timestamp, actor, IP, action, target ID, summary JSON.

### FR-SEC-06 Clean-room and licensing boundary
- Repository license MIT. No source files, SQL DDL strings, prompt strings, frontend components, or icons copied from external reference projects. Clean-room requirement documented in `NOTICE` and `docs/CLEAN_ROOM.md`: contributors and coding agents may read public docs/READMEs for conceptual interoperability understanding, must not paste AGPL or custom-restricted source into the repo, and all commits pass a CI check for accidental verbatim block overlap (manual review gate at PR stage).
- Third-party notices bundled in `/api/meta/about` and `THIRD_PARTY_NOTICES.md` (FastAPI MIT, SQLAlchemy MIT, React MIT, `@xyflow/react` MIT, Tailwind MIT, mitmproxy MIT, Sandbox tool licenses (and any optional Kali profile tool licenses) listed separately).

## 13. Non-functional requirements (FR-NFR)

### FR-NFR-01 Performance and scale targets (single instance)
Target reference dataset for CI benchmarks: 1 engagement, 10,000 asset nodes, 30,000 asset edges, 50,000 exploration nodes, 120,000 exploration edges, 250,000 `activity_events` rows, 25,000 traffic flows.

| Operation | Target |
| --- | --- |
| Cold container start to `/api/ready` (existing DB, migrations already current) | < 10s (excluding Docker image pull) |
| Graph API subgraph query (ego network up to 2 hops capped at 2,000 nodes + incremental SSE for rest) | p95 < 150 ms |
| Global search (`/api/search` across FTS facts, assets, findings, traffic index) | p95 < 300 ms |
| Lineage / impact CTE traversal (depth <= 8, cycle-safe) | p95 < 200 ms on 10k/30k reference graph |
| Claim intent (`claim_intent` atomic UPDATE...RETURNING) under 24 concurrent agent tasks | p95 < 40 ms, zero `database is locked` errors surfaced to agents after retry policy |
| Short domain write transaction (insert fact + 2 anchors + outbox row) | p95 < 30 ms typical NVMe SSD; hard transaction age watchdog logs warning at > 2s and error metric at > 5s |
| SSE event delivery latency from domain commit to connected browser | p95 < 500 ms |
| Concurrent UI WebSocket/SSE clients | >= 20 tabs on one browser session without blocking agent commits |
| LLM streaming to UI chat deltas | First delta forwarded within 100 ms of provider SSE arrival (coalescing window 200 ms for non-token bursts) |

**Concurrency caps (defaults, all configurable in Settings within bounds):**
- Global active tasks (`running`/`starting`): default 5, max 20.
- Per-task worker count: default 3, allowed 1..16.
- Global concurrent worker slots across all tasks: default 24, max 64. Enforced via SQL semaphore counter in `runtime_leases` (transactional acquire/release with TTL lease so crashed processes never leak slots; single-process backend makes this deterministic).
- Global concurrent `bash`/tool executions per sandbox: 1 sequential command slot per sandbox by default (parallel commands inside one sandbox can corrupt shared wordlists/state; parallel scanning achieved via parallel workers on separate tasks or explicit parallel-safe tools) plus `nuclei`/`ffuf` internal rate flags tuned per profile. Recon sub-tools run concurrently up to per-worker tool concurrency 2.

### FR-NFR-02 Reliability and durability
- SQLite WAL with `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=30000`, `wal_autocheckpoint=1000`, `journal_size_limit=67108864` (64 MiB). Automatic passive checkpoint every 5 minutes plus scheduled restart-free backup snapshot nightly at configurable time (default 03:00, keeps last 7 daily and 4 weekly automatic snapshots in `/data/backups/auto/`).
- Process crash recovery: on boot, any `chat_runs` row still `running` is marked `interrupted` and partial assistant message saved with `partial=true`. Any `tool_executions` row still `running` is marked `interrupted` with note "process restarted; side effects not replayed". Tasks in `starting`/`running` transition to `interrupted` (never auto-resumed into offensive actions without operator click on Resume, satisfying safety rule on non-idempotent attacks).
- SSE resync: every client reconnect with stale `Last-Event-ID` gets `resync` frame; UI then refetches active queries via TanStack Query `invalidateQueries()` before resuming live rendering.

### FR-NFR-03 Observability and logging
- Structured JSON logs (via `structlog`) to `/data/logs/app.log` rotating at 10 MiB x 3 files, and stdout for `docker compose logs`. Fields: `ts`, `level`, `module`, `request_id` (generated UUID per HTTP request), `engagement_id`, `task_id`, `agent_run_id`, `event`. Never log full Authorization headers, cookies, API keys, or full prompt bodies at INFO level (prompt/response full text is stored in `llm_call_records` encrypted-at-rest-at-volume? Stored in SQL and accessible in UI under LLM call inspector with role check; debug logging redacts secrets).
- Metrics endpoint `/api/metrics` (authenticated or loopback-only Prometheus text format optional; default off for unauthenticated scraping) exposing counters/gauges: active tasks by status, active worker leases, LLM calls and tokens in/out by profile/model, LLM error rate, tool execution count by exit status, avg/p95 DB write transaction duration, busy_timeout retry count, SSE connected clients, outbox unpublished count, proxy ingest queue depth (client spool files count via proxy status heartbeat), disk free bytes of `/data`.
- In-app "System health" page (`/settings/system`): DB size, WAL size, blob disk usage, sandbox-manager reachability, proxy reachability, Docker disk usage (via sidecar), active locks/leases, recent slow transactions (> 500 ms, statement digest only not params).

### FR-NFR-04 Accessibility, mobile, and browser support
- Keyboard navigation across all pages (`Tab` order logical, focus rings visible, modals trap focus, `Esc` closes non-destructive dialogs). Approval cards operable by keyboard (`A` approve once, `M` modify, `R` reject with focus into reason box when confirmation enabled; shortcuts disabled while typing in inputs/textareas).
- Responsive down to 390px viewport width: Approvals, Chat, Tasks, and Findings fully usable on phone (so consultant can approve from phone on same LAN or Tailscale). Dual graph canvas collapses side inspector into bottom drawer on narrow screens.
- Supported browsers (current and previous major): Chrome, Edge, Firefox, Safari.

### FR-NFR-05 Internationalization
- v1 UI strings in English via a single typed `src/i18n/en.ts` message catalog (no hardcoded scattered strings in complex components where practical), so future zh-CN localization does not require component rewrites. No full i18n runtime needed beyond a simple lookup hook in v1.

## 14. Data compatibility and migration plan

### 14.1 Existing SQLite schema to target schema (`0001_sqlite_baseline` -> `0002_platform_core`)

Verified baseline (`0001_sqlite_baseline`) creates **21 ORM tables**: `agents`, `asset_edges`, `asset_nodes`, `engagements`, `evidence`, `exploration_edges`, `fact_assets`, `facts`, `finding_assets`, `findings`, `goals`, `intent_assets`, `intents`, `llm_pools`, `llm_profiles`, `llm_usage_events`, `skill_governance`, `steering_events`, `tool_approvals`, `tool_executions`, `verification_records`, plus `alembic_version` and FTS5 `facts_fts` with its five shadow tables and three triggers. Earlier draft text listed `companies`, `agent_runs`, `approvals`, `mcp_servers`, and `custom_tools` as baseline names; those were incorrect. The physical approval table is `tool_approvals`, there is no `companies` or `agent_runs` table in `0001`, and `mcp_servers` and `custom_tools` are created new in `0002_platform_core` per Section 7.3. After `0002_platform_core`, the migrated database has **43 non-FTS base tables** (excluding `alembic_version` and FTS5 shadow objects, as documented in `docs/mendicant/schema-inventory-m0.md`).

Migration policy:
1. **Exact table inventory audit first (Milestone 0 task):** before writing `0002`, run `alembic upgrade head` on a fresh DB and dump `sqlite_master` to generate an authoritative baseline table list. Any PRD table name differing from baseline model `__tablename__` is reconciled in `0002` (either keep baseline table name and document alias in PRD addendum, or rename cleanly in `0002` via `ALTER TABLE ... RENAME TO` with explicit index/FK recreation). PRD section 7 names are the logical contract; physical names must match SQLAlchemy models 1:1 with zero drift (`alembic check` must exit 0 in CI).
2. **SQLite column/constraint alterations use Alembic batch mode** (`with op.batch_alter_table("...", recreate="always") as batch_op:`), which recreates the table, copies rows, and recreates indexes/FKs safely inside a transaction. `PRAGMA foreign_keys` temporarily OFF during batch swap only inside Alembic's controlled migration connection, then `PRAGMA foreign_key_check` MUST return zero rows before commit.
3. **Status mapping for legacy rows:**
   - `engagements.status`: legacy `'active'` -> `'draft'` if no prior real runs? No, preserve running semantics: map legacy `'active'` -> `'paused'` if open work exists else `'draft'`, never auto-starting workers on upgrade. Document mapping table in migration docstring. Legacy `archived` stays `archived`.
   - `intents.status`: legacy `queued` stays `queued` only if parent task is user-resumed; on migration set `queued` intents of non-`running` tasks to `draft` or leave `queued` (they will not execute because TaskEngine only dispatches for `running` tasks). Map unknown legacy statuses to `failed` with `last_error="migrated from legacy status X"`.
   - `approvals`: legacy pending approvals older than 24h marked `expired` at migration; new default TTL 15 minutes.
4. **Backfills in bounded batches (500 rows per transaction):**
   - `goals.engagement_id`: backfill from earliest linked intent's `engagement_id` via `intent_assets`/goal-intent relation or legacy `goal` JSON `engagement_id` field if present; orphan goals with no determinable engagement are attached to a synthetic `"Imported legacy goals"` engagement created by migration, never dropped silently.
   - `tool_executions.engagement_id`: backfill via `JOIN intents ON tool_executions.intent_id = intents.id`. Column stays nullable (`ON DELETE SET NULL`) per Section 7.2 so standalone chat tool executions can keep `engagement_id = NULL` (Section 4.1); rows with `intent_id IS NULL` are left `NULL` rather than forced into a synthetic task. New task-bound writes set `engagement_id` in application code.
   - `asset_nodes` uniqueness on `(company_id, node_type, value)`: before creating unique index in batch recreate, deduplicate legacy rows by merging duplicate node IDs into survivor ID (`UPDATE asset_edges SET source_id=..., target_id=...`, `INSERT OR IGNORE` into anchor tables with survivor ID, delete loser rows) and log merge counts to migration output.
   - `facts` `provenance`: default `'agent_reported'` for legacy facts that lack provenance field (honest labeling: legacy claims are not treated as independently verified observations unless linked to a `tool_execution_id`).
   - FTS5: recreate `facts_fts` and triggers if schema changes, then `INSERT INTO facts_fts(facts_fts) VALUES('rebuild')` to guarantee index consistency. Add FTS5 indexes for `findings` (`title`, `description`, `impact`, `remediation`) and `traffic_interactions` (URL host/path + summary metadata only, bodies searched via metadata LIKE unless dedicated body FTS enabled in settings to bound DB growth).
5. **Pre-migration safety:** automatic online snapshot to `/data/backups/pre-migrate-<from_rev>-to-<to_rev>-<timestamp>.db` via `VACUUM INTO` (or `.backup()`), plus `PRAGMA integrity_check` before and after. Migration refuses to run if disk free space < 2.5x current DB size.
6. **Downgrade policy:** application binary supports forward migrations only on startup (Alembic `downgrade` implemented and tested in dev/CI for one revision back where lossless, never auto-run by installer). Rollback procedure is: stop app -> restore pre-migration snapshot via `restore.sh` -> start previous pinned image tag.
7. **No Postgres migration path.** Earlier pre-SQLite code targeting asyncpg/PostgreSQL is removed completely in Milestone 0. No dual-dialect SQL branches permitted in models or repositories.
8. **Legacy `--legacy` TUI JSON session data (executed in M0 `0.2.0a1`):** `CredentialStore`, `PreferencesStore`, and `SessionStore` (`mendicant/config/storage.py`) and `mendicant/tui/` are deleted from the package, and `--legacy` is not an optional extra (it is removed and rejected by the CLI). Default runtime never reads legacy `credentials.json`, `settings.json` stores, or `sessions/*.json` into engagements. Legacy files are handled only by the standalone stdlib-only `scripts/export_legacy_json.py`, run manually by the operator with `--out <dir>`: it never writes inside source directories, rejects output paths nested inside source dirs, skips symlinked session files, verifies source SHA-256 digests unchanged, redacts secrets recursively by default, and always writes a fully redacted `archive.md` even when `--include-secrets` is passed for `archive.json` (mode `0600`). It is never imported or executed by server startup.

## 15. Test and verification strategy

The project has a history of tests passing against stubs while the real runtime crashed (for example, a Textual TUI test that stubbed `.run()` and missed `asyncio.run()` inside an active event loop). The rule for this rebuild is therefore strict: **unit tests may stub network peers, but every critical runtime surface must also have an unstubbed end-to-end test against the real server, real Docker containers, or a real PTY/process as applicable.**

### 15.1 Layers of testing

**L1: Unit tests (pytest, `pytest-asyncio`, coverage >= 85% on `graphs/`, `engine/policy`, `security/`, `engine/claim`, `engine/planner` parsing):**
- Scope matcher: CIDR IPv4/IPv6, domain dot-boundary (`example.com` matches `a.example.com`, never `notexample.com` or `example.com.evil.tld`), wildcard ports, `allowed_ports`, `starts_at`/`ends_at` windows, `denied_targets` precedence over allow, URL redirect chain re-check, IDN/punycode normalization, trailing dot hostnames, userinfo tricks in URLs (`http://allowed.com@evil.com/`).
- Policy gate matrix: tool category x scope zone x operating mode (`recon`, `guided`, `auto`, `chat_recon`, `chat_guided`, `chat_auto`) x `auto_approve` x `always_ask_categories` -> exact expected decision. Regression test that `always_ask_categories` always overrides `auto_approve` unless listed in `trusted_rules`.
- Planner output JSON parser: malformed JSON, markdown-fenced JSON, oversized arrays (> caps truncated or rejected per spec), hallucinated goal UUIDs (filtered to existing open goals), invalid asset references.
- Retest verdict parser: rejects verdict strings outside enum, requires cited `evidence_ids` belonging to the retest run for `still_reproducible`.
- Secret redaction: unit vectors for OpenAI, Anthropic, bearer tokens, and configured keys appearing inside nested tool output strings.
- Report renderer: HTML escaping test with `<script>alert(1)</script>` and `"><img src=x onerror=...>` in finding title, evidence, and target value; PDF generation smoke test via Chromium/WeasyPrint producing non-empty PDF with expected page count.

**L2: Database and concurrency integration tests (real SQLite files on tmpfs/disk, real SQLAlchemy async engine):**
- Model vs Alembic parity: `alembic upgrade head` DB schema equals `Base.metadata.create_all` schema (tables, columns, nullability, indexes, FKs, unique constraints). Runs `alembic check` in CI and fails on drift.
- Direct WAL concurrency benchmark/gate (the test that validates "SQLite direct WAL" design): spawn 16 concurrent asyncio tasks sharing the engine (no writer queue layer), each simulating an agent cycle (50ms simulated LLM/tool think outside transaction, then short transaction writing 1 fact + 2 anchor rows + 1 outbox row), 20 cycles each (320 transactions). Assert:
  - zero `OperationalError: database is locked` surfacing after retry;
  - total wall overhead above pure simulated work < 1.0s on CI reference runner (loose CI bound so slow shared runners don't flake; record exact commits/s, p50, p95 in test artifact JSON);
  - `PRAGMA integrity_check` = `ok` and `PRAGMA foreign_key_check` empty afterwards;
  - `activity_events.id` strictly monotonic with no gaps from rolled-back transactions after rollback-injection subtest.
- Atomic claim race test: 32 coroutines racing `claim_intent` on 10 queued intents across threads/processes (use `asyncio` tasks on separate connections from `NullPool`) -> exactly 10 winners, each intent claimed by exactly one worker, `state_version` incremented once, 0 double claims.
- FTS5 trigger sync test: insert, update, and delete `facts` -> `facts_fts` query results match expected rows (including non-ASCII and quotes in queries handled via safe FTS5 phrase escaping, never raw user query interpolation).
- Migration tests: construct a real `0001` baseline DB with legacy-shaped rows (including duplicates and NULL `engagement_id`s), run `0002`/`0003` upgrade, verify zero FK violations, preserved row counts after dedupe merge accounting, and `facts_fts` rebuild returns exact match counts.

**L3: API, auth, SSE, and security tests (FastAPI `httpx.AsyncClient` against real Uvicorn process on ephemeral loopback port, not only ASGI transport, for SSE/streaming tests):**
- Auth flow E2E: first-run `/api/ready` reports `setup_required=true` -> wrong setup token rejected -> correct token sets password -> login sets HttpOnly cookie and CSRF cookie -> unauthenticated requests to every protected router return 401 -> missing/wrong CSRF on POST/PATCH/DELETE returns 403 -> session revocation invalidates cookie.
- Engagement isolation test: create engagement A and B, seed nodes/findings/approvals in A, verify every `:id` endpoint accessed with B's context or cross-engagement foreign keys (`anchor_nodes` cross-engagement, `approve` for intent in another task, `finding` retest cross-engagement) returns 404 or 403 and never leaks or mutates.
- Optimistic concurrency: two PATCHes with same `state_version` -> first 200, second 409 with current version payload; UI retry refetches cleanly.
- SSE: client connects with `Last-Event-ID` from before 20 events -> receives those 20 events in exact order without duplicates -> simulated missing gap -> receives `resync` event and UI handler triggers refetch (tested with Playwright).

**L4: Real sandbox, proxy, and containment E2E tests (runs on CI runner with Docker; locally via `scripts/ci_local.sh --with-docker`):**
- Image build smoke: all 4 Dockerfiles build cleanly.
- Scope enforcement with out-of-scope listener counter (this is the most important safety test in the suite):
  - Start a small HTTP "canary" target server on an external-attached Docker bridge (representing an out-of-scope host) with a request counter, plus an in-scope target server on an authorized lab bridge/CIDR.
  - In `bridge_egress` mode: agent tool `http_request` and `nuclei`/`httpx` wrapper targeting out-of-scope canary are blocked at policy gate or proxy -> canary counter for target path stays **0**. Raw `bash` tool targeting out-of-scope via direct socket: verify policy gate blocks explicit known target strings, and document residual bash obfuscation limitation (do not claim bash string filter is a network firewall).
  - In `proxy_only` mode: agent is instructed by a scripted mock LLM to run `bash` with `curl http://<out-of-scope-canary>/` and `python3 -c` raw socket connect to canary IP. Both must fail to reach canary: canary hit counter MUST equal **0** for the entire test. Also assert sandbox cannot reach `control-net` services (`sandbox-manager` port connection refused/timeout) and cannot reach `169.254.169.254`.
  - Assert sandbox container has no `docker.sock`, no `MENDICANT_SECRET_KEY` or `MENDICANT_SANDBOX_TOKEN` in `/proc/1/environ` or exec env, runs as UID 10001, and CA private key file does not exist anywhere inside sandbox filesystem.
- MITM HTTPS test: in-scope HTTPS target with self-signed cert behind proxy. Without CA install, `curl` fails TLS verify (proves MITM interception active); with sandbox trust store installed, `https_request` succeeds through MITM proxy, traffic row appears in SQL via authenticated ingest with correct `task_id` (verified via socket binding attribution, not spoofed header: send forged `X-Mendicant-Task` header from inside task A pointing to task B, assert recorded `task_id` remains A and attempt is logged). Export HAR, validate JSON and sensitive-header redaction.
- Kill/crash recovery E2E: start task against real mock LLM + real sandbox, `docker kill` app container mid-LLM-stream, start app container again -> task state `interrupted`, chat run `interrupted`, tool execution `interrupted`, zero automatic replay of side-effecting bash command (assert target side-effect counter stayed unchanged after restart until user clicks Resume). Orphan sandboxes cleaned or stopped per policy.

**L5: Mock LLM full-fleet and retest E2E (deterministic, zero external API cost):**
- Build `tests/support/mock_openai_server.py`: OpenAI-compatible `/v1/chat/completions` supporting SSE streaming and scripted tool-call sequences based on message content/system role markers. Serves planner, worker, and chat profiles via separate `LLMProfile` rows.
- Scenario A (auto task fleet): create engagement with scope `127.0.0.1:<port>` or lab target IP (use local `tests/support/vuln_lab` Flask app with an intentional IDOR `/api/items/<id>` and reflected XSS `/search?q=`), launch task in `auto` mode with `always_ask_categories=['exploit']`. Mock planner decomposes 3 goals, emits intents; 3 workers claim disjoint intents concurrently, call `upsert_asset`, run `bash`/`http_request` tools in real sandbox against `vuln_lab`, call `record_fact` and `propose_finding` (IDOR finding created as `candidate`), policy gate pauses for exploit approval -> test approves via API -> worker finishes exploit PoC -> planner wakes on new evidence and marks a goal `proven`. Assert both graphs have connected nodes via anchor tables, coverage > 0, and activity feed streamed every step over SSE without polling.
- Scenario B (one-click retest): with finding `F` from Scenario A, run retest while `vuln_lab` still vulnerable -> verdict `still_reproducible`, finding status `confirmed`/`verified` preserved with new retest record. Reconfigure `vuln_lab` toggle to patched mode -> second retest -> verdict `fixed`, `finding.retest_status` becomes `fixed` while original `finding.status` (for example `verified`) and PoC are preserved per Section 6.9, history retains original PoC. Third run with target stopped -> verdict `cannot_confirm` (`retest_status` updates to `cannot_confirm`, `finding.status` unchanged).
- Scenario C (chat non-blocking): start chat turn with slow streaming mock LLM (streams tokens over 3s), close HTTP request stream (simulating page refresh after POST 202), reconnect SSE with `Last-Event-ID`, verify full assistant message completes and persists in SQL, and second concurrent message to same session gets 409 `chat_run_active`.

**L6: Playwright GUI E2E (`web/tests/e2e/`):**
- First-run setup with token -> login -> Settings add mock OpenAI LLM profile and test connection button returns green.
- Create engagement wizard (scope chips, mode cards, schedule, network mode badges) -> lands on Task detail.
- Dual graph view renders React Flow nodes, clicking node opens inspector with evidence drawer, lineage filter toggles ancestors only, expanding 2,000+ node graph triggers server pagination banner and stays at 60fps-ish responsiveness (no main-thread freeze > 200ms measured via PerformanceObserver longtask check).
- Live activity feed updates via SSE within 1s of backend event injection (assert via page locator text, not `wait_for_timeout` sleeps).
- Approval card keyboard flow: press `A` on low-risk approval -> card disappears and status badge updates to approved; `exploit` approval requires explicit modal confirm and renders command preview.
- Markdown XSS test: seed message/finding containing `<img src=x onerror="window.__xss=1">` and `[x](javascript:alert(1))` -> render in Chat and Findings -> assert `window.__xss` undefined and no `javascript:` href in DOM.
- Retest modal runs one-click retest and shows verdict timeline entry.
- Mobile viewport (390x844) approval flow completes without horizontal overflow (`document.documentElement.scrollWidth <= window.innerWidth`).

### 15.2 CI and "skipped is not passed" rule
- Keep and extend `scripts/ci_local.sh` principle: if a required check is skipped (e.g., Docker unavailable for L4 tests when running full CI gate), script exits non-zero with explicit message rather than reporting green. Two documented tiers:
  - `./scripts/ci_local.sh` (fast tier: L1, L2, L3 non-Docker, frontend typecheck/lint/unit build). Clearly labels Docker E2E as NOT RUN (exit code 0 for fast tier only when explicitly invoked without `--full`).
  - `./scripts/ci_local.sh --full` (release gate: adds L4 real Docker containment tests, L5 mock fleet E2E, Playwright E2E, Alembic migration parity, backup/restore E2E). Release tags cannot be cut unless `--full` passes on GitHub Actions `ubuntu-latest` runner with Docker.
- GitHub Actions workflows:
  - `ci.yml` on push/PR (target v1 gate; M0 status noted in 16.1): backend lint (`ruff`), typecheck (`mypy` on core strict modules once engine modules land in M1), pytest L1-L3, frontend `npm ci && npm run lint && npm run typecheck && npm test && npm run build`, OpenAPI schema diff check (committed `openapi.json` verified by `scripts/export_openapi.py --check` starting in M0; generated `web/src/api/schema.d.ts` codegen check added in M1 with the full REST routers), secret scan (`gitleaks` or `detect-secrets`), and `pip-audit` / `npm audit` high/critical gate with documented exception file (full M4 hardening gate).
  - `e2e.yml` on PR to main and nightly: runs `--full` inside a Docker-enabled runner. Retains `playwright` HTML report and backend logs as artifacts on failure.
  - `release.yml` on version tag: builds multi-arch (`linux/amd64`, `linux/arm64`) images on native runners (avoid QEMU slowness for arm64 Go/Rust tools if any), pushes to GHCR with immutable digest tags, generates SBOM (`syft` CycloneDX), signs images and checksums with `cosign` keyless OIDC, generates `SHA256SUMS` for source tarball/wheel, attaches to GitHub Release. `install.sh --pull` supports `cosign verify` check flag (`--verify-cosign`).

### 15.3 Manual pre-release security and field checklist
- Run real manual assessment-style session against an authorized HackSmarter or local lab box (not fixture mode) with a local Strata model on V100S and at least one cloud OpenAI-compatible/Anthropic model, documenting observed token/s, tool-call success rate, and any failed runs honestly (user's documented practice).
- Verify no password, API key, session cookie, or real target flag appears unredacted in screenshots or shared demo captures (project rule for user deliverables).

## 16. Delivery milestones and effort estimates

Effort ranges below are rough estimates for one focused senior full-stack engineer (or user + coding agent pair working in focused blocks), assuming Docker and Python/React familiarity. They are planning ranges, not promises; calendar time depends on review cycles and local model prompt tuning. Each milestone has hard exit gates: code does not advance past a gate with failing `--full` CI for the covered layers.

| Milestone | Scope (concrete deliverables) | Estimate | Hard exit gate (Definition of Done for milestone) |
| --- | --- | --- | --- |
| **M0: Repo consolidation, packaging, and SQLite-only cleanup (COMPLETE on `0.2.0a1`)** | Package namespace consolidated in `mendicant` (from `0.1.0b2`). Removed `pgserver`/asyncpg/Postgres DDL branches, removed Textual TUI and legacy JSON stores from default install, added `mendicant serve` FastAPI entrypoint with single-process lock and loopback default, froze `0001` metadata, aligned `0002_platform_core` so `alembic check` is clean, added hash-locked `requirements.lock` and `requirements-dev.lock`, committed `web/package-lock.json` and frontend scaffold, LF `.gitattributes`, `AGENTS.md`/`CONTRIBUTING.md` clean-room rules, OpenAPI snapshot gate, version `0.2.0a1`. See 16.1 for observed gate results. | Completed | See 16.1 for hard exit gate evidence |
| **M1: Unified direct-WAL engine, dual graphs, planner/worker/chat loop (COMPLETE on `0.2.0a1`, commit `faedf4b`)** | All SQL tables from sections 7 and 7.9 in models + migrations; direct WAL short-tx repositories (`graphs/`, `engine/`); atomic `claim_intent`; TaskEngine state machine with `state_version` + global emergency stop; GoalDecomposer, Planner loop with fingerprint wake suppression and todolist `task_plans`, Worker loop with tools and provenance, non-blocking Chat runs with `chat_runs` partial unique index; transactional outbox `activity_events` + SSE hub with `Last-Event-ID` and `resync`; approval engine (matrix, TTL, trusted rules, `ApprovalFuture` + DB poll); unified `RealToolRuntime` wrapping Armory/installed binaries, custom argv tools, and real MCP stdio/Streamable HTTP clients (`quarantined` enforced); native OpenAI-compatible + Anthropic LLM clients with `LLMProfilePool` and failover, `llm_call_records`, budgets and token caps; migration of legacy credentials/prefs concepts into SQL models (no JSON side-stores for engine state). | 2.5 to 3.5 weeks (actual: ~1 focused day of parallel track execution) | See 16.2 for observed gate evidence. L1 + L2 full pass (16-task direct WAL concurrency test passes with 0 lock errors); L3 auth/CSRF/isolation/SSE pass; L5 mock OpenAI fleet Scenario A runs headless via API (`--full` subset without Docker yet uses local subprocess executor adapter explicitly marked dev-only and disabled in Compose prod config) producing assets, anchored facts, candidate finding, approved action, goal proof; crash recovery unit/integration tests pass. |
| **M2: Docker topology, sandbox sidecar, MITM proxy, and containment modes (COMPLETE on Mendicant-M2-R4, owner-verified green on real Docker, see 16.3)** | 4 Dockerfiles + `docker-compose.yml` (`control-net` internal, loopback publish); `sandbox-manager` sidecar with full guardrails and orphan reconciliation; per-task sandbox lifecycle (create/stop/start/destroy, workspace volumes); MITM `proxy` service with per-task socket attribution, scope ACL on HTTP/CONNECT, HTTPS CA handling, batched authenticated HTTP ingest with disk spool and HAR export; `bridge_egress` and `proxy_only` modes wired into Task creation and sandbox creation; `install.sh`, `backup.sh`, `restore.sh`, pre-migration auto backup. | 2 to 3 weeks (code delivered in ~1 focused day; L4 gate awaits local Docker run) | See 16.3 for observed gate evidence and L4 local runbook. L4 sandbox containment, sidecar auth, secret absence, CA HTTPS MITM, forged-header attribution, and `proxy_only` zero-hit canary tests all pass on real Docker; `install.sh` from clean checkout brings stack to healthy `/api/ready` in < 10 min including sandbox image build on broadband; backup -> mutate -> restore E2E passes integrity check and blob hashes; crash-kill recovery E2E passes. |
| **M3: Full React GUI, retests, reports, and real-time polish (CODE COMPLETE; local L1-L3/L5/L6/Lighthouse gates green in 16.4; real-Docker L4 10/10 and Step 4 smoke 15/15 observed on the M4-R2 image containing M3 container code on `agent-01`, see 16.5; `Mendicant-M3-R1.zip` itself not separately re-run)** | React 19 + TS + Vite + Tailwind + shadcn/ui + `@xyflow/react` SPA served from FastAPI same origin; all routes in 10.2; FR-UI-01..11; Setup wizard with setup token and `always_ask_categories` UI; Dashboard, Engagements, Create wizard, Overview with dual graph + inspector + coverage, Task detail with plans/todos/workers/transcripts, Approvals + ApprovalCard, Findings list/detail + RetestModal + retest timeline, Chat with sessions/tasks rail and SSE streaming, HTTP Traffic viewer with flow detail/replay-to-approved-target (replays pass through scope policy gate), Evidence browser, Reports builder (MD/HTML/PDF/JSON/CSV/ZIP with `redact_secrets` and HTML escaping), Settings pages (LLM profiles + pool + test connection, MCP servers + tool discovery + quarantine toggle, custom tools, trusted rules, scope/policy defaults, users/security, backup/restore, system health), mobile approvals view; retest engine E2E and report generators. | 3 to 4 weeks | L6 Playwright suite green in Chromium (and Firefox/Safari smoke pass on main flows); L5 Scenario B (retest `still_reproducible`/`fixed`/`cannot_confirm`) and Scenario C (non-blocking chat refresh) pass; XSS injection tests in chat/findings/report export pass; Lighthouse accessibility score >= 90 on main pages (or documented justified exceptions). |
| **M4: Hardening, supply chain, benchmarks, and field validation (CODE COMPLETE locally (`Mendicant-M4-R2.zip`); local gates and R2 fixes in 16.5; GitHub x2 `--full`, full 24h soak, and field proof pending; R1 L4/smoke Dockerfile bug fixed in R2 and L4/smoke verified green on R2 in 16.5; R3 BFS/notices remediation and external all-7-gates green verification recorded in 16.5, PRD 1.5.3)** | GitHub Actions `ci.yml`, `e2e.yml`, `release.yml` with multi-arch builds, SBOM, cosign signing, SHA256SUMS; performance benchmark harness against 10k/30k reference fixture meeting FR-NFR-01 targets and publishing observed numbers in `docs/BENCHMARKS.md`; disk/WAL growth soak test (24h simulated traffic and LLM call churn, verify auto backup and WAL size cap); audit log completeness review; clean-room audit (`docs/CLEAN_ROOM.md`, `THIRD_PARTY_NOTICES.md`); user docs (`README.md` quickstart, `docs/OPERATIONS.md` backup/restore/upgrade/troubleshooting, `docs/SECURITY.md` threat model and honest network mode limits, `docs/ENGAGEMENT_GUIDE.md` real-assessment checklist). | 1.5 to 2.5 weeks | Full `--full` gate green on GitHub Actions twice consecutively (no flaky retry masking); benchmark report meets section 13 targets or documents measured deviations; real non-fixture lab assessment completed end-to-end (local Strata model on V100S and one cloud model), producing a real exported PDF/HTML report and backup archive that restores cleanly on a second machine. |

### 16.1 M0 execution record (`0.2.0a1`, observed results)

M0 was executed from the PRD baseline and the owner-supplied product reference. All numbers below are observed results from the M0 verification runs in the build environment (not projections).

**Package and lockfile checks**
- Version bumped to `0.2.0a1` in both `pyproject.toml` and `mendicant/version.txt`; `requires-python = ">=3.12"`. `pyproject.toml` parses with `tomllib`, and CI validates version parity on every run.
- Fresh Python 3.12 (`3.12.12`) and Python 3.13 (`3.13.18`) clean virtual environments installed the wheel/sdist (`pip install .` / wheel install) with zero `pgserver`, `asyncpg`, `psycopg`, `textual`, or `mendicant.tui` packages/modules present.
- `mendicant --help`, `mendicant serve --help`, and `mendicant admin --help` run successfully from a foreign working directory (`/tmp` and `/`), including from the installed wheel's console script.
- Hash-locked `requirements.lock` (default runtime) and `requirements-dev.lock` (`dev` extra) generated with `uv pip compile --generate-hashes`. Fresh standard-pip install with `pip install --require-hashes -r requirements.lock` succeeded and `pip check` reported no broken requirements.
- `requirements.lock` and `requirements-dev.lock` SHA-256 digests are recorded by `scripts/release/build.py` in `dist/provenance.json` alongside artifact checksums.

**SQLite schema, Alembic parity, and migration safety**
- Baseline `0001_sqlite_baseline` now uses a frozen standalone `MetaData` snapshot and is verified to produce only the original 21 baseline ORM tables when upgraded alone.
- Linear chain is `0001_sqlite_baseline -> 0002_platform_core` (the `0003_platform_supporting` tables from Section 7.9 were folded into `0002_platform_core`, matching Sections 7.3 and 7.9 which specify them as part of `0002`). Head creates 43 non-FTS base tables plus FTS5 indexes.
- `alembic upgrade head` followed by `alembic check` (`command.check` and CLI verification) exits cleanly with zero model-vs-migration drift. `alembic/env.py` `include_object` excludes FTS5 virtual tables and their `_data`, `_idx`, `_docsize`, `_config`, `_content` shadow tables, fixing the pre-existing `alembic check` failure on `facts_fts`.
- Alembic schema DB and `Base.metadata.create_all` schema DB were compared and match. Downgrade `0002_platform_core -> 0001_sqlite_baseline` and re-upgrade to head pass in tests.
- Legacy data migration tests pass on real file-backed SQLite fixtures: `engagements.status` legacy `active` mapping (`paused` with open work, else `draft`), orphan `goals.engagement_id` backfill to synthetic `"Imported legacy goals"` engagement without dropping rows, `tool_executions.engagement_id` backfill via `intents` (nullable retained for standalone rows), pending `tool_approvals` older than 24h marked `expired`, `facts.provenance` default `agent_reported`, duplicate `asset_nodes` merge remapping edges and anchor rows, FTS `facts_fts` and `worker_steps_fts` trigger sync, `PRAGMA foreign_key_check` = 0 violations and `PRAGMA integrity_check` = `ok`.
- Pre-migration safety in `db/migrate.py`: existing non-fresh databases are snapshotted with SQLite's online `.backup()` API into `<db_dir>/backups/pre-migrate-*.db` after free-disk and integrity checks; backup integrity is verified before DDL and post-upgrade `foreign_key_check` is enforced.
- SQLite connection PRAGMAs aligned with Section 7.1: WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=30000` (was `20000`), `temp_store=MEMORY`, `cache_size=-20000`, `NullPool`, `0600` DB file and `0700` data dir.

**TUI retirement, legacy export, and `serve` shell**
- Deleted `mendicant/tui/` and `mendicant/config/storage.py`; removed `textual` from dependencies and wheel metadata; removed the PyPI self-updater along with the TUI. The M0 `ConsoleContext` helper also predates `engine/` and was later retired with the unwired legacy runtime.
- Historical M0 note: legacy headless `agents/bootstrap.py` (`build_runtime`) remained importable for early tests and was scheduled for replacement by `engine/`. The replacement is complete and the unwired legacy bootstrap/runtime modules have been retired; active orchestration uses `engine/` and FastAPI task services.
- `scripts/export_legacy_json.py` is standalone stdlib-only, tested via subprocess from a foreign CWD for source immutability (SHA-256 and mtime unchanged), secret redaction defaults, symlink skipping, out-of-source path refusal, and `0600` permissions with `--include-secrets` (Markdown stays redacted).
- `mendicant serve` runs Alembic upgrade to head under an exclusive non-blocking `fcntl.flock` database lock and serves a minimal FastAPI app on `127.0.0.1:8787` with Uvicorn `workers=1`. Endpoints in M0: `GET /`, `GET /api/health`, `GET /api/ready` (real SQLite + `alembic_version` check and `admin_users` setup flag), OpenAPI at `/api/openapi.json`, docs at `/api/docs`.
- Real unstubbed Uvicorn subprocess tests pass: server boot from foreign CWD, `/api/health` and `/api/ready` returning 200, second server on same DB failing fast on lock contention (exit 2), `WEB_CONCURRENCY != 1` rejected (exit 2), non-SQLite URL rejected (exit 2), non-loopback bind without `--allow-remote-bind` rejected (exit 2), and clean SIGTERM/SIGINT shutdown. Committed `openapi.json` drift gate passes.

**Frontend M0 scaffold and lockfile**
- `web/` scaffold uses React 19, TypeScript, Vite, Tailwind CSS, shadcn-style local UI primitives (`button`, `card`, `badge`, `skeleton`), and `@xyflow/react` (compiled in a clearly labeled static two-graph layout preview). Light/dark CSS variable themes and English label dictionary per Section 10.1.
- Committed `web/package-lock.json` verified from scratch via `npm ci`. `npm run lint`, `npm run typecheck`, `npm test` (5 unit tests, 0 skipped), and `npm run build` all pass.
- `npm audit` observed results: `0` vulnerabilities (both production `--omit=dev` and full dev+prod tree).

**Test suite and CI gates**
- Python 3.12 full pytest run: **69 passed, 0 skipped**.
- Python 3.13 full pytest run: **69 passed, 0 skipped** (one initial run showed a single transient `PytestUnhandledThreadExceptionWarning`; a repeat run promoting that warning class to an error also passed 69/69 with zero warnings, and the 3.13 fast-tier script passed end-to-end).
- `./scripts/ci_local.sh` fast tier passes end-to-end on BOTH Python 3.12 and Python 3.13: `tomllib`/version gate, supply-chain license gate, foreign-CWD Alembic upgrade + drift check + integrity/FK check, OpenAPI snapshot check, `ruff`, pytest with zero-skip enforcement, and frontend `npm ci` + lint + typecheck + unit tests + production build.
- `pip install .[dev]` from fresh standard-venv environments resolved directly against public PyPI (`https://pypi.org/simple/`, not only the build mirror) on Python 3.12 and 3.13; tests were re-run outside the source tree so `mendicant` imported from `site-packages` (69 passed on each, 0 skipped). A separate fresh venv ran `pip install --require-hashes -r requirements.lock` against public PyPI successfully and smoke-tested the installed `mendicant serve` process end-to-end.
- `./scripts/release/build.py` builds reproducible sdist and wheel from `git archive HEAD` with `SHA256SUMS.txt` and `provenance.json`; clean wheel install smoke and `scripts/validate_beta.py` (21 acceptance tests across 4 suites, 0 failures, 0 skips) pass. Literal `alembic upgrade head` then `alembic check` via `python -m alembic` / Alembic CLI also pass from `/` using `%(here)s` script locations.
- GitHub Actions `.github/workflows/ci.yml` updated to Python 3.12/3.13 fast tier plus a separate clean wheel-install job on both Python versions; `release.yml` updated to install from `requirements-dev.lock` and smoke `mendicant serve --help`. GitHub-hosted workflow runs were not executed locally (no GitHub push performed); local equivalents were executed.

**Honest M0 scope boundaries (not M0 failures)**
- This M0 verification environment did not have Docker available. M0's hard exit gate requires the fast tier (not Docker E2E), so L4 container containment tests were NOT RUN. `scripts/ci_local.sh --full` explicitly refuses to report green at M0 (checks Docker and exits non-zero because L4/L5/L6 suites belong to M1-M3), honoring the "skipped is not passed" rule.
- `mendicant serve` in M0 intentionally serves the platform shell endpoints above, not full authentication, task CRUD, fleet execution, MCP, or SSE domain streams. Auth/session/CSRF endpoints, `engine/` task loops, `RealToolRuntime`, and full L3 API routes arrive in M1 per Section 16. M2 adds Docker sandboxes and MITM proxy. M3 replaces the M0 placeholder SPA shell with the full React GUI.
- `mypy` strict module typing, `schema.d.ts` API client codegen, automated secret scanning, `pip-audit` CI gate, and SBOM/cosign release signing remain on the M1/M4 CI hardening schedule rather than being claimed as M0 passes.

**Total rough build effort estimate:** 10 to 14 focused engineer-weeks for full v1 scope as specified above (roughly 8 to 10 weeks if tightly scoped and agent-assisted with strong review discipline, longer if prompt reliability on local models requires heavy iteration). Explicit non-goals remain out of these estimates (multi-user RBAC, CLI subscription bridges, mobile apps, distributed worker nodes across machines).

### 16.2 M1 execution record (`0.2.0a1`, observed results, commit `faedf4b` on main)

M1 was executed on 2026-12-28 in four parallel tracks (engine core, API/routers, tool runtime/policy gate, chat/SSE) merged onto main, followed by two independent reviewer passes whose findings were fixed and re-verified before the hard exit gates ran. All numbers below are observed results from the M1 verification runs (not projections, not stubs).

**M1 hard exit gate results (all PASSED)**
- L5 Scenario A headless mock-fleet E2E via the real `mendicant serve --dev-local-executor` HTTP API: engagement scope PUT, asset creation, anchored facts, planner intent, worker tool call, candidate finding, human approval (second decision on the same approval returns 409), finding verification, goal proofs, task auto-complete with `status_reason == "goals_proven"`. Observed: 1 passed in 6.78s.
- SIGKILL crash recovery E2E: hard-killed server (SIGKILL, no clean shutdown) with in-flight intent, worker tool run, and streaming chat run; on restart against the same DB and port, in-flight intents and tasks were marked `interrupted` / `process_restarted`, no tool side effects or LLM loops replayed (3 second observation window plus `/proc` scan for a unique token), steering cards survived the crash and were applied via confirm after restart, the chat run's partial unique index row was released (new chat message returns 202, not 409), and a manual `requeue-as-new` produced a fresh queued intent while the old one stayed `interrupted`. Observed: 1 passed in 9.63s.
- Real-engine task/chat route E2E: task lifecycle start, pause, resume, emergency stop (409 on start while stopped), clear, resume with `clear_emergency_stop`, stop, delete with name confirmation, plus planner rejection of an out-of-scope target (`out_of_scope_target`, including allowed_ports enforcement) and a non-blocking chat run answered via the sessions messages API. Observed: 1 passed in 5.33s.

**Test suite and CI gates**
- Full pytest: 327 passed, 0 skipped on CPython 3.12.12 (observed 201.59s) and 327 passed, 0 skipped on CPython 3.13.18 (observed 186.57s).
- `./scripts/ci_local.sh` fast tier ALL GATES PASSED before and after the httpx dependency fix, on both Python versions.
- `ruff` clean on both 3.12 and 3.13. Alembic head `0003_m1_runtime` upgrades cleanly from a foreign CWD on both versions.
- `scripts/validate_beta.py` PASS: authorization-boundary 6 tests, lifecycle-integrity 4, diagnostics 3, 0 failures, 0 skips.
- Coverage snapshot on targeted M1 modules (honest lower bound measured on the selected suites, not the aspirational Section 13 number): graphs/asset 86%, exploration 83%, passwords 98%, sessions 92%, ratelimit 96%, middleware 74%, crypto 19%, ssrf 35%; TOTAL 72% across the measured suites.
- Fresh-environment install verification: the release build (`scripts/release/build.py`, `git archive` of HEAD) produces a wheel whose METADATA includes `Requires-Dist: httpx>=0.27`; installing that wheel alone into a clean venv pulls httpx 0.29.0 (plus the independent `httpx2`/`httpcore2` packages that `mcp 2.4.1` depends on) and `create_app()` imports and builds successfully from a neutral working directory with 118 OpenAPI paths.

**Schema and specification reconciliations (PRD text vs implemented reality)**
- Alembic head is now `0003_m1_runtime` with 45 base tables (supersedes the 43-table `0002_platform_core` head recorded in 16.1; `0001` and `0002` are unchanged, the chain stays linear, `alembic check` remains clean).
- SSE event names use the `domain.entity_verbed` form (`planner.wake`, `intent.claimed`, `tool.finished`, `tool.scope_blocked`, `approval.requested`, `approval.decided`, `finding.proposed`, `finding.verified`, `goal.proven`, `task.status_changed`); the committed `openapi.json` snapshot gate verifies the full route surface (118 paths).
- Setup token flow: `POST /api/setup` then `POST /api/auth/setup`; loopback default unchanged; `MENDICANT_INTERNAL_TOKEN` unset fails closed with 503 on `/internal/*`.
- Approval TTL default is 900 seconds; a second decision on a decided or expired approval returns 409 (`AlreadyDecidedError`), and approving after expiry commits the expiry state (no rollback window).
- Chat runs conflict with 409 `chat_run_active` on the partial unique index; crash release of that index is observable as 202 (accepted) on the next message rather than 409.
- `mendicant serve --dev-local-executor` defaults OFF and is printed as dev-only; the Compose production config must not enable it. `MENDICANT_PUBLIC_ORIGIN` and `MENDICANT_FORWARDED_ALLOW_IPS` govern CORS and forwarded-IP trust respectively.
- `interrupted` is the crash-recovery terminal state for in-flight work; it is never auto-resumed on restart (`TaskManager.aclose()` marks running engagements `interrupted`/`server_shutdown` at shutdown too). Manual `requeue-as-new` is the operator's recovery lever.

**Independent review findings fixed during M1 (all re-verified)**
- SEC-01 policy-gate target extraction: explicit keys (`endpoint`, `target_host`, `target_url`, `ip_address`, `server`, `host_port`, `rhosts`), argv/extra_args scanning, hex (`0x7f000002`) and 32-bit decimal (`2130706434`) IPv4 normalization to dotted-quad, IPv6-mapped handling, bracketed host:port tokens via `urlsplit`, and defense-in-depth URL scope checks inside the runtime for bash argv, custom tools, and armory tools.
- SEC-02 quarantine canonicalization: custom tool bare name and `custom__` alias resolve to the same quarantine state in both directions (DB-backed, only when a `CustomTool` row exists), armory `-`/`_` alias variants are normalized to `armory__{spec.id}`, and the gate canonicalizes the invocation name before lookup so quarantined tools are invisible to the catalog and blocked at invoke.
- SEC-03 approval argument integrity: `args_sha256` digest is enforced at decision time; a tampered args row (digest mismatch) is atomically invalidated to `rejected` with `invalidation_reason='args_digest_mismatch'` rather than approved.
- SEC-04 scope extraction honesty: in-scope bash URLs execute (observed a real lab hit), `os.environ.items` and similar dotted non-domain tokens are not false targets, and raw unparseable shell strings are never appended as targets. SEC-05 expiry correctness (above). SEC-06 bash policy profiles: `sqlmap`, `msfconsole`, `hydra`, `medusa`, `ncrack`, `crackmapexec`, `netexec`, `ettercap` classify high-impact exploit; `masscan`, aggressive `nmap` (`-T4`, `-p-`, `--min-rate`), and state-changing `curl` (`-X POST`, `--data`) require approval as low-impact recon.
- F1-F10 chat/tasks/API fixes: intent claim backoff with cancel shielding and orphan cleanup, streamed chat content canonicalization with flush retry, operator steering drain with a bounded (8) continuation cap, autonomy acknowledgement handling, cross-engagement asset conflict returns 409, preconditions on lifecycle routes, priority sort via task config, strict Pydantic boolean bodies on chat routes, strict internal-router types with engagement tag mismatch detection, and the internal traffic firewall with exact `/internal` boundary plus a 4 MiB body cap (`MENDICANT_INGEST_PEER_IPS` raw-socket peer check).
- F2 cancel-token execution: cancelling a running tool kills the whole subprocess process group (observed via `/proc` scan, no orphan sleep), the gate persists `exit_status='interrupted'`, and a cancel arriving before execution starts blocks cleanly with `cancelled_before_execution`.

**Honest M1 scope boundaries (deferred, not failures)**
- L4 Docker containment E2E requires Docker and belongs to M2; the `--dev-local-executor` subprocess adapter is explicitly dev-only and must stay disabled in the Compose production config.
- L5 Scenario B (finding retests) and Scenario C (browser chat resume via SSE Last-Event-ID against a real browser session) plus L6 Playwright GUI E2E belong to M3 alongside the full React GUI.
- `/api/system/restore` (F12) is deferred to M2 with the backup/restore scripts.
- `mypy` strict mode on engine modules and `schema.d.ts` client codegen remain optional CI items (documented deferral, matching 16.1's M0 note).

**M2 pre-flight note (locked 2026-12-28):** the four M2 decisions (lean Debian/Python default sandbox image with Kali profiles deferred, `bridge_egress` default with `proxy_only` opt-in, per-install self-generated MITM CA with `0600` key and public-cert-only sandbox mounts, single Docker host with no multi-host/Kubernetes scope) are locked in Section 2. The M1 build environment had no Docker daemon; M2 code and unit tests can be authored here, but all L4 real-Docker gates must be executed on a Docker-capable Linux host (runbook to be delivered with M2's `scripts/ci_local.sh --full` wiring).

### 16.3 M2 execution record (`0.2.0a1`, observed results, PRD rev 1.3)

M2 was executed on 2026-12-28 after the owner locked the four M2 pre-flight decisions in Section 2. **Critical honesty note:** this build environment has **no Docker CLI, no `/var/run/docker.sock`, and no Docker daemon** (runs as non-root UID 999). Consequently **none of the L4 real-Docker tests (10 tests in `tests_l4/`) were executed here (0 run, 0 skipped)**. M2's hard exit gates remain OPEN until the owner runs them locally. Nothing below claims L4 passed. Everything runnable without a Docker daemon was built and executed for real, including real mitmproxy loopback interception and real HTTPS MITM decryption.

**Observed test and gate results (executed in the build environment)**
- Full pytest suite: **385 passed, 0 skipped** on CPython **3.12.12** (observed 272.77s) and **385 passed, 0 skipped** on CPython **3.13.18** (observed 252.54s). This comprises the M1 suite (327 tests) plus **58 new M2 non-Docker tests**.
- `scripts/ci_local.sh` fast tier: ALL GATES PASSED on BOTH Python 3.12.12 and Python 3.13.18 (run from local filesystem clone of commit `860b726`, `RC312=0` and `RC313=0`): inside CI, pytest 385 passed with 0 skipped on 3.12 (216.17s) and 3.13 (194.83s); Alembic foreign-CWD upgrade + drift check clean, OpenAPI snapshot (124 paths) clean, ruff clean, supply-chain license gate clean, and frontend `npm ci` (0 vulnerabilities) + lint + typecheck + unit tests (5 passed) + production build all passed. Additionally `scripts/validate_beta.py` PASS (evidence-integrity 8, authorization-boundary 6, lifecycle-integrity 4, diagnostics 3, 0 skipped) and clean wheel install into a fresh venv without docker/mitmproxy SDKs imported both `docker_manager` and `proxy.service` lazily and built `create_app` with 124 paths. `ci_local.sh --with-docker` also fails closed immediately when Docker is absent (verified non-zero exit in this environment)..
- Ruff clean across `mendicant/`, `scripts/`, and `tests/`. Alembic head is now **`0004_m2_platform`** (`0003_m1_runtime -> 0004_m2_platform` adding nullable `engagements.proxy_port` and partial unique index `uq_engagements_proxy_port WHERE proxy_port IS NOT NULL`); base table count unchanged (45), `alembic check` drift-clean from foreign CWD on both Python versions. `openapi.json` regenerated and verified at **124 paths** (up from 118: `/api/system/restore`, `/api/proxy/ca.crt`, `/api/traffic/ca-cert`, `/api/proxy/status`, `/api/tasks/{task_id}/sandbox/ensure`, `/api/tasks/{task_id}/sandbox/stop`).
- Real proxy interception tests executed inside the default pytest suite (`tests/test_proxy_service_m2.py`, no Docker, real mitmproxy `DumpMaster` bound to concrete loopback ports):
  - Real HTTP proxy interception: in-scope request returned 200 with origin body captured into the spool with correct task tag and engagement id; out-of-scope HTTP request received real 403 at proxy; out-of-scope HTTPS `CONNECT` rejected with 403 ProxyError; out-of-scope canary HTTP server recorded **0 hits**; forged `X-Mendicant-Task` header ignored and anomaly counter incremented.
  - Real HTTPS MITM test: local HTTPS origin with a freshly generated self-signed cert, proxy CA generated per install with `mitmproxy-ca.pem` permissions verified `0600`, httpx client verifying only our CA (with `ssl.create_default_context`) got 200 plaintext, and spool recorded `scheme='https'`, status 200, decrypted body containing the secret payload, attributed to the task.
- Minimal Docker image simulations executed locally with real venvs (`pip install --require-hashes`) and ONLY the exact file sets copied by the Dockerfiles:
  - `Dockerfile.sandbox-manager` simulation: installed `docker/requirements-sidecar.lock` (hash-locked, docker SDK 7.2.0) into a clean venv; imported `mendicant.sandbox.docker_manager` and created FastAPI app without SQLAlchemy, `mcp`, or mitmproxy installed.
  - `Dockerfile.proxy` simulation: installed `docker/requirements-proxy.lock` (mitmproxy 12.x, FastAPI, uvicorn, httpx) into a clean venv; imported `mendicant.proxy.service`, bound a real mitmproxy listener socket, connected to it, and cleanly shut it down, with only the proxy COPY file set present.
  - AST import-closure checks in pytest prove the sidecar entrypoint import graph only touches files copied into the sidecar image and external deps in its lock, and likewise for the proxy entrypoint (proxy uses `mendicant.proxy` package rather than `mendicant.traffic` because `mendicant/traffic/__init__.py` imports SQLAlchemy importers).
- Found and fixed during M2 testing: route order bug where `/api/traffic/{traffic_id}` (int param) matched `/api/traffic/ca-cert` with 422; fixed by mounting `proxy_ca` router before `traffic_read`. Fixed ingest ignoring proxy's `req_truncated`/`res_truncated` flags. Discovered release build uses `git archive` of HEAD (M1 packaging fix), so all release artifacts are built from committed trees only.

**L4 real-Docker suite written for the owner's Docker host (`tests_l4/`, 10 tests, zero skips)**
- Harness (`tests_l4/conftest.py`, `tests_l4/l4_harness.py`): refuses (`RuntimeError`, never `pytest.skip`) if Docker CLI, daemon, or Compose v2 missing; uses random `COMPOSE_PROJECT_NAME` (`m2l4...`), free loopback port, temporary `--env-file` outside the repo; tears down only resources for this run's project or explicitly tracked task IDs. Runs 10 tests:
  - 3 topology/install/CA tests: non-root users, read-only rootfs, loopback-only app publish, zero published ports on proxy/sidecar, `control-net` internal and sidecar-only membership, `docker.sock` only on sidecar, CA key `0600` and absent from `app`, proxy control API reachable on `ingest-net` (`proxy-ingest`) and **unreachable** on proxy's `public-egress-net` IP, and `install.sh` from a clean checkout reaching `/api/ready` in < 600s with `.env` at `0600` and distinct random tokens.
  - 2 sidecar guardrail tests: image allowlist, `privileged`/`cap_add`/bind override rejections; real sandbox exec `id -u` = 10001, read-only rootfs, writable `/workspace`, metadata IP unreachable, sidecar/control-net and app/ingest-net IPs unreachable from sandbox; stop/start/delete lifecycle and volume label safety; orphan reconciliation on real Docker containers.
  - 3 containment/MITM tests: `proxy_only` `internal=True` network and no default route in sandbox, **out-of-scope canary hit counter equal to baseline (zero hits)** across direct curl, raw Python socket, proxy HTTP, proxy CONNECT, and metadata attempts; in-scope HTTP via proxy recorded in `/api/traffic` with correct `engagement_id`; forged headers ignored and `attribution_anomalies` incremented; HTTPS MITM verified by sandbox `curl` **without `-k`** via entrypoint-installed CA bundle; `bridge_egress` NAT route + honest badge + `PolicyGate` out-of-scope/metadata blocks.
  - 2 backup/restore and crash tests: host `backup.sh`, API restore and host `restore.sh` with artifact blob SHA-256 verification; `docker kill` SIGKILL of `app` container with in-flight task and intent restarting to `interrupted` and remaining non-replayed over 5s.
- Runner wiring: `scripts/ci_local.sh --with-docker` runs fast tier + L4 with JUnit XML zero-skip and non-zero-test-count enforcement; `--full` runs both and then intentionally refuses v1 `--full` green at M2 because M3 L5-B/C and L6 remain. `.github/workflows/ci.yml` adds an `l4-docker` job on `ubuntu-latest` (NOT executed on GitHub here; no GitHub push performed).
- Operator runbook: `docs/mendicant/m2-local-testing.md` (also delivered as a standalone document). `docs/mendicant/backup.md` rewritten from stale PostgreSQL `pg_dump` text to the actual SQLite WAL online backup/restore implementation; historical pre-M0 docs (`setup.md`, `troubleshooting.md`, `data-handling.md`) given explicit historical banners pointing to current docs.

**Schema, API, and spec reconciliations (PRD Section 11 text vs implemented reality)**
- **Proxy module path:** canonical service is `mendicant.proxy.service` (`python -m mendicant.proxy.service`, package `mendicant.proxy`), superseding `mendicant.traffic.proxy_service`, to avoid importing `mendicant/traffic/__init__.py` inside the lean proxy container. Proxy uses standalone `ScopeRules` in `mendicant/proxy/policy.py` with parity tests against `EngagementScope.allows`.
- **Dedicated `ingest-net` aliases:** both `app` and `proxy` share `public-egress-net` and `ingest-net`, so bare Docker DNS names `proxy`/`app` would round-robin across two bridge IPs. Compose sets alias `proxy-ingest` on proxy's `ingest-net` and `app-ingest` on app's `ingest-net`, with `MENDICANT_PROXY_CONTROL_URL=http://proxy-ingest:8791` and `MENDICANT_APP_INGEST_URL=http://app-ingest:8787/internal/traffic/ingest`. Sandbox `HTTP_PROXY` uses the task bridge listener IP literal `http://<proxy_bridge_ip>:<port>` to avoid any multi-homed DNS ambiguity.
- **`app` command:** uses `mendicant serve --host 0.0.0.0 --port 8787 --allow-remote-bind` (container-only bind for Docker loopback port forward) instead of raw `uvicorn create_app`, so `mendicant serve` runs Alembic `upgrade_database`, the `flock` single-instance lock, and `ensure_setup_token` (`/data/setup_token.txt`) before binding. `--allow-remote-bind` remains refused outside container/host loopback logic unless explicitly passed.
- **Container init user vs exec user (revised in PRD rev 1.3.1 after real-Docker failure):** an earlier implementation used `user="0:0"` with a `gosu` entrypoint drop, which FAILED on the owner's real Docker host because `cap_drop: ["ALL"]` removes `CAP_SETUID`/`CAP_SETGID` so `gosu` exits and PID 1 dies (smoke `/exec` then returned 409). Rev 1.3.1 resolution: container create sets `user="10001:10001"` and `Dockerfile.sandbox` sets `USER 10001:10001`; `gosu` is removed from `sandbox-packages.txt`; entrypoint only writes to `/tmp/mendicant-ca` on tmpfs and never chowns. Every sidecar `/exec` forces `user="10001:10001"` server-side (caller `user` ignored) and sets CA bundle env defaults; L4 and smoke verify `id -u` == `10001`.
- **Sidecar `instance_id` and orphan cleanup:** app persists `<data_dir>/instance_id` (`0600`) and passes it in `POST /v1/sandboxes`; sidecar stamps `mendicant.instance` labels on container, network, and volume so reconciliation survives sidecar restarts and never touches another install's resources. App reconciles on startup and every 60s; terminal/unknown tasks' containers removed (volumes kept on completion, `keep_volume=false` only on explicit delete-data and never for unlabeled volumes), `interrupted` sandboxes stopped and kept.
- **Additional sidecar endpoint:** `POST /v1/sandboxes/{task_id}/exec/{exec_request_id}/cancel` plus optional `exec_request_id` on exec requests enables concurrent HTTP cancellation of in-flight `docker exec` processes. App `RealToolRuntime.sandbox_router` routes bash/custom/Armory execution by `engagement_id` to that task's sandbox and **fails closed with no host fallback** (including standalone execution with no `engagement_id` while sandbox mode is active).
- **Builtin `http_request` tool location:** runs in `app` under policy gate and its existing per-hop evidence capture (`metadata['traffic']`), rather than via the per-task bridge listener (which is bound on the task bridge that `app` is not attached to). Sandbox-resident HTTP tools (`curl`, `httpx`, `nuclei` via proxy env) go through the task's scoped MITM listener.
- **Batch size and body caps:** proxy batches <= 200 flows and <= 3 MiB per POST (the 4 MiB `SecurityMiddleware` cap governs over the PRD risk table's older 16 MiB figure). Per-body send limit is 2 MiB matching M1 ingest `MAX_BODY_BYTES` (above 25 MiB capture-hash accounting note); truncated flags are persisted by ingest. Static media/CSS bodies skipped by default with counters.
- **Policy gate metadata/link-local:** policy gate now blocks metadata IPs/hostnames and link-local targets even if a CIDR in scope would otherwise include them, returning the standard `out_of_scope` decision shape. Proxy ACL additionally blocks internal service names (`app`, `sandbox-manager`, `proxy`, `proxy-ingest`, `host.docker.internal`, `gateway.docker.internal`) and DNS-rebinding to metadata/link-local/loopback (fails closed on DNS resolution failure).
- **Other spec reconciliations:** proxy per-task listeners bind to `bind_ip` (proxy's IP on task bridge) with wildcard `0.0.0.0`/`::` rejected by API (403 `wildcard_bind_forbidden`); ports persisted in SQL `engagements.proxy_port` with partial unique index. CA public cert exposed via both `GET /api/proxy/ca.crt` and `GET /api/traffic/ca-cert` (fetched from proxy over `ingest-net`, never from disk in `app`). `/api/system/restore` implemented (F12 closed) with `confirm: true`, 409 on active tasks, manifest/SHA256SUMS verification before swap, pre-restore safety backup, atomic swap, blob restore with post-write hash verification, and Alembic upgrade to head. New operator endpoints `POST /api/tasks/{task_id}/sandbox/ensure` and `/sandbox/stop` allow retrying sandbox provisioning without starting planner loops. Sandbox image uses verified Debian bookworm packages plus SHA-256-verified `nuclei 3.11.1` and `httpx 1.13.1` releases (digests cross-checked against official checksums for amd64 and arm64) and digest-pinned Python/Node base images verified against Docker Hub.

**Honest M2 scope boundaries**
- L4 real-Docker E2E (`tests_l4/`, 10 tests) and `install.sh` `< 10 min` live measurement are **unexecuted here** and await the owner's local Docker run. M2 is not marked COMPLETE in Section 16 until those pass.
- Compose has no browser GUI yet (M3). Finding retests (L5 Scenario B), browser SSE resume Scenario C, and L6 Playwright belong to M3; `/api/tasks` and traffic APIs are exercised in L4 rather than a browser.
- `docs/mendicant` contains historical phase docs from pre-M0 (some mention Postgres/Textual); key operator docs updated and historical banners added, full archival cleanup remains M4 hygiene.


**PRD rev 1.3.1: first external real-Docker run and defect fix round (2026-12-28/29)**

An operator's deployment agent ran the M2 deploy package (commit `788eb9d17568d5a6b2ff8bddecf2f0cc41b91580`) on a Linux host with Docker Server 29.1.3 and Compose 2.40.3 and returned a verification report. Honest observed results from that host:
- **Passed on real Docker:** SHA256SUMS and exec-bit checks; Gate 3A non-Docker suite (`385 passed, 0 skipped` in 289.14s); all four Docker images built; `install.sh` completed within the < 600s bound; all 3 topology/CA-key/proxy-binding L4 tests in `test_l4_01_install_and_topology.py` passed; no leftover `m2l4*` or `m2smoke*` compose resources after cleanup.
- **Failed on real Docker (M2 gates still OPEN):** Gate 3B L4 reported `7 failed, 3 passed` (reported error pattern `httpx.ReadError: [Errno 104] Connection reset by peer`, without per-test tracebacks), and Step 4 `agent_live_smoke.py` failed at `sandbox_exec_runs_as_uid_10001` with sidecar HTTP 409 `sandbox_not_running` (12.26s total). L4 has therefore still **never** recorded `10 passed, 0 skipped`, and M2 is **not** marked complete.

Root causes identified by code inspection and fixed in rev 1.3.1:
1. **PID 1 crash from `gosu` under `cap_drop: ALL`:** container spec overrode `user` to `0:0` while dropping ALL capabilities and setting `no-new-privileges`. Without `CAP_SETUID`/`CAP_SETGID`, `gosu` cannot setgroups/setuid, so PID 1 exited immediately and every subsequent `/exec` hit 409. Fixed by running container and entrypoint directly as `10001:10001` (`user` in spec, `USER` in Dockerfile, `gosu` removed) and having entrypoint write only to tmpfs `/tmp/mendicant-ca`.
2. **Root-owned workspace volumes:** sidecar called `ensure_volume` (`volumes.create`) before container creation, producing an empty root-owned volume that a non-root process cannot write. Fixed by passing labeled `Mounts` (with `VolumeOptions.Labels`) so the daemon creates fresh volumes from the image's `10001:10001` `/workspace` mountpoint, and rejecting pre-existing unmanaged volumes with 403 `foreign_volume_collision`.
3. **Exec env and exec-start bugs on real Docker:** `entrypoint` `export`s never reach `docker exec`, and non-root exec cannot write `/usr/local/share/ca-certificates`. Sidecar now sets `SSL_CERT_FILE`/`CURL_CA_BUNDLE`/`REQUESTS_CA_BUNDLE` defaults on every `/exec` call and waits after create/start for `/tmp/mendicant-ca/.ready` via a `10001:10001` probe exec. `DockerBackend.exec_run_streaming` previously called `exec_start` twice (once `detach=True` in main thread and once `stream=True` in reader thread); it now calls `exec_start` exactly once, and timeout/cancel kill execs run as `10001:10001` (not `0:0`, which lacks `CAP_KILL`).
4. **Sidecar error observability and dropped caller `env`:** unexpected exceptions now return JSON HTTP 500 `internal_error` instead of an unhandled drop; create-on-exit (503 `sandbox_exited_on_start`) and exec-while-not-running (409 `sandbox_not_running`) include container log tails. Also fixed a pre-existing bug in `validate_exec_request` where validated caller `env` entries were never copied into the returned dict (`env` came back `{}`).
5. **Test harness and script bugs (not product containment bugs):**
   - L4 `exec_sidecar` sent `json={json.dumps(body)!r}`, double-encoding the body into a JSON string so FastAPI returned 422 on every sidecar call from L4. Fixed to `json={repr(body)}` with inner transport errors mapped to structured status 599.
   - L4 `api()` reused pooled keepalive sockets across `docker kill`/`start` and `restore.sh` restarts of `app` (a real source of `httpx.ReadError`); `api()` now resets its client and retries once on stale-socket transport resets, and `test_l4_04` explicitly resets after restart/restore.
   - `restore.sh` let repo `.env` `MENDICANT_PORT` override exported `MENDICANT_PORT` env; fixed to prefer `MENDICANT_PORT` env, and L4 passes `COMPOSE_ENV_FILES` pointing at its isolated env file.
   - L4 `conftest.py` now attaches redacted `L4 compose diagnostics` (compose ps, sidecar/proxy/app log tails, sandbox container log tails) to every failed test report automatically.
   - `agent_live_smoke.py` now includes sidecar `code`/`detail`/`stderr` in `EXECOUT`, captures redacted compose and sandbox log diagnostics BEFORE `down -v` on failure, and cleans up leftover task-labeled sandbox containers and networks by `mendicant.task_id` label.

Verification status of rev 1.3.1 in the build environment (still NO Docker daemon here): full non-Docker pytest suite **397 passed, 0 skipped** on Python 3.12.12 (observed 215.75s with docker SDK present and 210.50s in a Gate-3A-exact `pip install -e ".[dev]" mitmproxy` venv without docker SDK, up from 385 with 12 new regression tests) and **397 passed, 0 skipped** on CPython 3.13.18 (observed 190.33s); OpenAPI snapshot (124 paths) unchanged and clean; ruff clean on changed files. Non-Docker unit tests for the fixes pass, including real non-root entrypoint TLS verification against a locally generated CA (`ssl.create_default_context` trusting the bundle without `-k`), single `exec_start` and non-root kill assertions against a mocked Docker API, and real `docker` SDK `APIClient.create_container` config conversion checks. L4 real-Docker re-run and Step 4 re-run on the owner's Docker host remain REQUIRED before M2 can be marked complete.


**PRD rev 1.3.2: Run 2 on real Docker and second fix round (2026-12-28/29)**

Observed results on the operator's host (`agent-01`) for commit `d65144bbf36a1096201cfe8b6fc3e67d8029d00a`:
- **Step 4 live smoke PASSED on real Docker:** exit 0, `"ok": true`, all 15 recorded steps ok, `cleanup_performed: true`, 20.5s. This includes `sandbox_ensure_200` and `sandbox_exec_runs_as_uid_10001` (sandbox exec as UID 10001 verified on real Docker), backup and verified restore.
- **Gate 3B L4: 6 passed, 4 failed (293.82s), NOT passed.** Passed on real Docker: all 3 topology/CA-key/proxy-binding tests, `test_l4_02::test_02_orphan_reconciliation_on_real_docker`, `test_l4_03::test_01_proxy_only_zero_hit_canary_and_attribution` (zero-hit out-of-scope canary, scope ACL 403, metadata block, in-scope proxy traffic recorded with correct task attribution, forged headers rejected as anomalies), and `test_l4_03::test_02_https_mitm_from_sandbox_with_ca_store_trust` (HTTPS MITM decrypted with `curl` without `-k` trusting our CA bundle, HTTPS flow in traffic DB).
- **Gate 3A on host `.venv-m2` (Python 3.14.9):** 396 passed, 1 failed (`test_entrypoint_ca_bundle_trusts_proxy_ca_for_real_tls_client` only).

Remaining failures and rev 1.3.2 fixes:
1. Python 3.14 TLS strictness: test-only CA lacked `SubjectKeyIdentifier`/`AuthorityKeyIdentifier`, rejected by OpenSSL in Python 3.14 (`Missing Authority Key Identifier`). Added SKID/AKID to test CA and leaf certificates (product code unchanged).
2. `test_l4_02::test_01` L4 test bug: unpacked `sandbox_sh` (returns dict) as a 2-tuple on 4 lines (`ValueError` at first). Fixed all 4 call sites to single-dict assignment; also unit-tested absence of the pattern in non-Docker suite.
3. `test_l4_03::test_03` L4 test bug: `EngagementScope.from_dict(json.dumps(...) string)` raised `AttributeError: 'str' object has no attribute 'get'`. Fixed to pass a dict literal; verified the policy gate returns `allowed=False, blocked_by_scope=True` for all three checks in a non-Docker test.
4. `test_l4_04` `restore.sh` EACCES + cascade: L4 `l4.work` is `mkdtemp` mode `0700`, so the bind-mounted host backup zip inside a `0755` subdirectory was unreachable for container UID `10001` (`Permission denied` on archive read; API online restore had already succeeded with 200 in the same test). `restore.sh` now stages a copy in its own `0755` dir with `0644` archive mode before bind-mounting and cleans staging in its EXIT trap; on failure its EXIT trap also restarts `app` AND waits for `/api/ready`. L4 adds an autouse per-test `/api/ready` gate and `L4Context.api()` retries up to 4 attempts with 2s backoff after resetting its client.

Rev 1.3.2 non-Docker verification in build environment (no Docker daemon here): full non-Docker suite **400 passed, 0 skipped** on Python 3.12.12 (218.19s) and **400 passed, 0 skipped** on Python 3.14.11 (201.80s, same 3.14 minor with strict OpenSSL AKID enforcement as the host's 3.14.9). L4 remains NOT yet observed at `10 passed, 0 skipped` on real Docker; Run 3 must verify both Gate 3B `10 passed, 0 skipped` and Gate 3A `400 passed, 0 skipped`.


**PRD rev 1.3.3: Run 3 on real Docker and two-line test close-out (2026-12-29)**

Observed results on the operator's host (`agent-01`, Docker 29.1.3) for shipped package commit `9bdf016444574c1da4b403fbd640711e6cc14084`:
- **Step 4 live smoke PASSED again on real Docker:** project `m2smoke003`, port `18788`, exit 0, `"ok": true`, 15/15 steps ok, `cleanup_performed: true`, 20.3s. Step 4 has now passed on two separate shipped commits (`d65144b` and `9bdf016`).
- **Gate 3B L4 on shipped `9bdf016`: 9 passed, 1 failed (130.74s), 0 skipped.** The only failure was `test_l4_04::test_02_docker_kill_app_crash_recovery` in its post-recovery `check_code` snippet: `NameError: name 'Intent' is not defined` because the snippet imported `select` and `mendicant.db.base` but omitted `from mendicant.db.models import Intent`. **The product crash-recovery assertion itself (`assert recovered`, task status `interrupted` after real `docker kill` SIGKILL of `app`) PASSED on real Docker.**
- **Gate 3A on shipped `9bdf016` (venv Python 3.14.9, host OpenSSL 3.5.x): 399 passed, 1 failed (286.72s on patched run; shipped failed 1).** The CA bundle test CA still lacked `KeyUsage`; host OpenSSL 3.5.x rejects a CA trust anchor without keyCertSign (`CA cert does not include key usage extension`), whereas the build environment's OpenSSL 3.0.20 did not enforce this extension.
- **Agent verification of the exact two-line test fixes on host:** applying ONLY those two test edits (`KeyUsage(key_cert_sign=True, crl_sign=True, critical=True)` on the test CA, and `from mendicant.db.models import Intent` in `check_code`) produced **Gate 3A `400 passed, 0 skipped` (286.72s)** on Python 3.14.9 and **Gate 3B L4 `10 passed, 0 skipped, 0 failed` (140.02s) on real Docker**. Per reporting rules, L4 is NOT recorded as having passed for the unmodified shipped `9bdf016` zip; `10 passed` was observed on that locally patched copy, whose L4 test files are byte-identical to what rev 1.3.3 ships.

Rev 1.3.3 changes (test-only and docs; zero product Python or Docker image code changes):
1. `tests/test_sandbox_policy_m2.py`: CA cert builder now adds `KeyUsage(..., key_cert_sign=True, crl_sign=True, ...)`, `critical=True`.
2. `tests_l4/test_l4_04_backup_restore_and_crash.py`: `check_code` snippet now includes `from mendicant.db.models import Intent`.
3. Added non-Docker regression coverage inside the existing 400-test suite that executes the L4 `check_code` snippet standalone in a subprocess against a temp SQLite database with a seeded `Intent` row, so missing imports in that snippet fail in Gate 3A before ever reaching Docker.

Rev 1.3.3 non-Docker verification in build environment: **400 passed, 0 skipped** on Python 3.12.12 (213.95s) and **400 passed, 0 skipped** on Python 3.14.11 (202.23s), ruff clean, OpenAPI 124 paths unchanged. Remaining formal step to close M2 on an unmodified shipped commit: Run 4 confirmation on the Run 4 zip (`Gate 3A 400 passed, 0 skipped` and `Gate 3B 10 passed, 0 skipped, 0 failed`, plus Step 4 smoke). Since product code and Dockerfiles are unchanged from Run 3, image layers are fully cached and the L4 run is expected to take ~2.5 minutes.

**PRD rev 1.3.4: M2 official close-out on Mendicant-M2-R4.zip (2026-12-28)**

- The owner ran `Mendicant-M2-R4.zip` (unmodified shipped package, commit `ba08421240e76bb2d16425ae98386e259c0db294`, code/tests identical to `bc65f3e`) on `agent-01` and reported back to this session: "All green, continue with Milestone 3".
- Package gate requirements: Gate 3A `400 passed, 0 skipped`; Gate 3B L4 `10 passed, 0 skipped, 0 failed` on real Docker; Step 4 live smoke 15/15 (`ok: true`). Independent real-Docker observations on the same host with the two shipped test fixes recorded `400 passed` and `10 passed` (140.02s), and Step 4 smoke passed on three separate shipped runs.
- M2 hard exit gates are satisfied on the shipped `Mendicant-M2-R4` package. Milestone 3 starts from this baseline.

### 16.4 M3 execution record (`0.2.0a1`, PRD rev 1.4.0, local observed results and pending real-Docker gates)

Verified code/test/SPA commit: `c03d441df7af3fff8f72503e6ee44e88b9716c88` (plus docs-only PRD 16.4 update on release package commit; exact shipped `commit_sha` is recorded in `Mendicant-M3-R1.zip` `RELEASE_INFO.json`). Package name convention `Mendicant-M<X>-R<Y>` is honored: first M3 package is `Mendicant-M3-R1.zip` (`"package": "Mendicant-M3-R1"`, `"milestone": "M3"`, `"run": "R1"`, top folder `Mendicant/`).

#### What was built and observed (all numbers below are from runs in this build environment, not projections)

1. **Retest engine and API (PRD 6.9, FR-RET-01..06):**
   - Isolated `RetestManager` (`mendicant/retest/runner.py`) runs a dedicated retest session via real `TurnRunner` + `ToolGate` + `PolicyCenter` with `submit_retest_verdict(conclusion, reasoning, evidence_step_ids[])` structured verdict contract (`still_reproducible`, `fixed`, `cannot_confirm`). It does not restart or wake the original task's planner loop and inherits parent scope without scope expansion (standalone findings require explicit scope confirmation).
   - Verdicts with empty `evidence_step_ids` and no operator override are auto-recorded as `cannot_confirm` with note `no verification evidence produced`. Only `completed` retests update `findings.retest_status`; `failed`, `stopped`, or cancelled runs leave `retest_status` unchanged. Original `Finding.status` (for example `verified`), original evidence, and original report stay intact. Concurrent retest on the same finding returns HTTP 409.
   - Added audited operator disposition endpoint `POST /api/findings/{finding_id}/retest-disposition` (audit action `finding.retest_disposition` storing reason in `AuditLog.diff_json`) for explicit manual operator verdict overrides. OpenAPI snapshot grew from 124 paths (M2) to **137 paths**; `openapi.json`, `web/src/api/schema.d.ts`, and snapshot tests are in sync.
2. **Deterministic report builder (PRD 6.9 / report writer section):**
   - `mendicant/reports/generator.py` and `mendicant/api/routers/reports.py` generate all 6 formats (Markdown, HTML, PDF, JSON, CSV, ZIP) from SQL deterministically. HTML export escapes all interpolated content and sets meta CSP `default-src 'none'; style-src 'unsafe-inline'; img-src data:`. CSV cells starting with formula characters are neutralized. Candidate findings are labelled `Unverified candidate` unless excluded. HAR evidence redacts credential headers. ZIP bundles include `manifest.sha256` and `evidence.sha256`. `redact_secrets` is honored across exports, and unredacted exports/downloads write `report.export_unredacted` / `report.download_unredacted` audit rows.
   - Optional LLM executive summary is strictly optional, prompt-bounded to verified findings (candidates flagged if included), times out after 25s with deterministic fallback, and applies `redact_text` when redaction is enabled. Reports never require an LLM call.
3. **Wave 1 backend + report + XSS pytest tests:** `tests/test_m3_wave1_backend.py` (7 tests covering verdict/scope contract, retest lifecycle/evidence/original preservation, cancel/409/downgrade/standalone behavior, all 6 report formats/redaction/XSS/ZIP digests/audits, SPA serving/`public-ui`/catalog/OpenAPI snapshot, traffic replay scope gate, and manual disposition audit) passed.
4. **L5 Scenario B and Scenario C (real subprocess E2E, no Docker):**
   - `tests/test_scenario_b_m3.py`: retest against live local vulnerable lab returns `still_reproducible`; after patching lab toggle, second retest returns `fixed` with `retest_status == 'fixed'` while `Finding.status` stays `verified` and original PoC history is retained; after stopping target, third retest returns `cannot_confirm` with `Finding.status` unchanged. Passed.
   - `tests/test_scenario_c_m3.py`: slow mock LLM stream (~3s) continues server-side after client disconnect (observed slow stream span >= 2.4s assertion); concurrent message to the same session returns HTTP 409 `chat_run_active`; SSE reconnect with `Last-Event-ID` header replays missed `chat.delta_batch` frames so `partial_seen + after_text == FULL_TEXT` exactly, and the persisted non-partial assistant row matches `FULL_TEXT`. Passed. Combined B + C standalone run observed **13.8s**.
5. **Official fast-tier CI (`sh scripts/ci_local.sh` with `MENDICANT_PYTHON` on Python 3.12.12):**
   - Result: exit code `0`, final line `ci_local fast tier: ALL GATES PASSED`.
   - Python pytest: **`409 passed in 235.45s (0:03:55)`**, `no skipped tests` (0 skipped, 0 failed), verified via JUnit XML check.
   - Also green in the same run: pyproject/version parity, supply-chain license allowlist gate, Alembic upgrade head from foreign CWD + schema drift check (`No new upgrade operations detected`) + SQLite integrity check, OpenAPI snapshot (137 paths), ruff (`All checks passed!`), `npm ci`, `npm run lint` (0 warnings / 0 errors), `npm run typecheck` (`check-openapi-sync.mjs` + `tsc --noEmit`), vitest (`14 passed (14)` in 3.69s), production `vite build` (`built in 4.82s`), and `npm audit --omit=dev --audit-level=high` (`found 0 vulnerabilities`).
   - Python 3.13 and 3.14 were **not** run for M3; only Python 3.12.12 is claimed here.
6. **Frontend SPA and L6 Playwright GUI E2E (`web/`):**
   - All PRD 10.2 routes implemented and wired in `web/src/App.tsx` (23 named paths including `/settings/logs` and `/reports`, plus `/` redirect and `*` fallback), React 19 + TS + Vite + Tailwind + `@xyflow/react` + TanStack Query. Same-origin serving from FastAPI: `GET /` returns SPA `index.html` (`id="root"`) when `web/dist` exists (JSON service metadata otherwise), static `/assets/*` served with immutable caching, SPA routes fall back to `index.html` for GET only, and `/api/*` / `/internal/*` non-GET requests never fall into SPA catch-all (custom `_SpaCatchAllRoute` preserves API 307 slash redirects and 405 semantics). `docker/Dockerfile.app` builds SPA in pinned Node 22 stage and copies to `/opt/mendicant/web/dist`.
   - L6 Playwright run against real `mendicant serve` subprocess (with loopback mock OpenAI server and patchable `VulnerableLab` harness `scripts/l6_harness.py`): Playwright JSON stats **`expected: 12, skipped: 0, unexpected: 0, flaky: 0`**, duration **28.05s** (28.1s wall). Breakdown: 1 setup spec (`/setup` token -> admin login -> Settings LLM profile test connection green), 8 Chromium hard-gate specs (4-step wizard CIDR/schedule/mode cards/network badges; graph nodes/inspector evidence drawer/lineage/2050-node truncation banner and longtask check; SSE activity feed update < 1s via locator text; SSE `Last-Event-ID` exact 20-event replay and history-gap `resync`; ApprovalCard keyboard `A` on low-risk and exploit confirmation modal with command preview; Markdown XSS neutralized in Chat, Findings, and HTML report export; one-click RetestModal flow and verdict timeline; mobile 390x844 approval flow with no horizontal overflow), 1 Chromium main-flow smoke, 1 Firefox (`162.0.1`) main-flow smoke, 1 WebKit (Playwright `webkit-2413`) main-flow smoke. Chromium binary used: Chromium `161.0.8219.4` (Playwright chromium build 1260).
   - 2050-node graph responsiveness: server caps `/graph/exploration` at 2000 nodes with `truncated: true` banner; SPA renders via React Flow `onlyRenderVisibleElements` with precomputed `measured` dimensions and preset handle bounds plus iterative layered layout (avoids dagre recursion stack overflow above 800 nodes, measured iterative layout 11.0 ms). Observed page `PerformanceObserver` max longtask during SPA navigation to the 2000-node graph was 0 ms on 2 runs and max 54 ms on 2 runs, well below the `< 200 ms` hard gate.
   - XSS gates: Python report/API XSS assertions, vitest `SafeMarkdown.test.tsx` (script tags, `onerror` attributes, `javascript:` links neutralized via `rehype-sanitize` and safe URL transform), and Playwright cross-page XSS spec (injects `<img src=x onerror=...>` and `<script>` payloads via mock LLM chat and finding fields, asserts `window.__xss` stays undefined and HTML export is escaped) all passed.
7. **Lighthouse accessibility (`lighthouse` 12.8.2, headless Chromium via real `mendicant serve` subprocess, desktop 1366x900, `onlyCategories: ['accessibility']`):**
   - Scores: **100 on all 7 audited pages** (`/login`, `/dashboard`, `/tasks`, `/findings`, `/approvals`, `/settings/llm`, `/chat`), `failing_audits: []` on every page, **0 exceptions required** (threshold >= 90). Evidence saved at `docs/mendicant/lighthouse-a11y-m3.json`.
   - Fixes needed to reach 100 were real UI fixes (contrast on muted foreground and badges, heading order `CardTitle` h2, `aria-label` misuse on plain div, search button label-content-name mismatch). Harness teardown fixed to SIGTERM the whole process group (`detached: true` spawn + `process.kill(-pid)`) and verified to leave zero orphaned `mendicant serve` processes.
8. **Supply chain audit disposition (dev-only transitive issues):**
   - Production dependency audit (`npm audit --omit=dev`): **0 vulnerabilities**.
   - Full dev-tree `npm audit`: **30 vulnerabilities (20 moderate, 10 high, 0 critical)**. All sit inside the `lighthouse@12.8.2` CLI transitive dependency tree, which is a `devDependency` used only by the local a11y gate script (`web/scripts/lighthouse-a11y.mjs`). None ship in the SPA bundle (`vite build` bundle only includes runtime dependencies) or the Python backend. Time-boxed disposition: re-run `npm audit` against a newer `lighthouse` patch/minor release before v1.0.0 tag (target: before Milestone 4 close-out), keep `lighthouse` dev-only and never invoke it from server runtime code. Gate `npm audit --omit=dev --audit-level=high` is enforced in `scripts/ci_local.sh`.

#### Reconciliations and contract clarifications recorded in rev 1.4.0

- **Scenario B `status` vs `retest_status`:** Section 15 L5 Scenario B prose previously read "finding status becomes `fixed`", which contradicted Section 6.9 (line 431: "`fixed` auto-updates `retest_status='fixed'` without overwriting original `status='verified'`"). Implementation follows Section 6.9 and PRD text in Section 15 is corrected to match: `retest_status` tracks latest completed conclusion (`fixed` or `cannot_confirm` are both completed conclusions), while `finding.status` and original evidence are never overwritten by retest. Only `failed`/`stopped`/cancelled runs leave `retest_status` unchanged.
- **Manual operator disposition:** PRD 6.9 allows an operator override of a verdict; it is implemented as an explicit audited `POST /api/findings/{id}/retest-disposition` endpoint rather than silently injecting unverified tool evidence into an automated retest trace.
- **Retest execution mode:** Automated retests execute via `RetestManager` (dedicated runner reusing `TurnRunner` with retester role prompt and isolated `chat_sessions` row of `kind='retest'`), matching Section 6.9's explicit `TurnRunner` + structured verdict alternative.

#### Gates NOT yet observed for M3 (never claimed as passing here)

- **Real-Docker L4 (`tests_l4/`) on M3 code:** NOT run in this sandbox (no Docker daemon). Last real-Docker green L4 (`10 passed, 0 skipped, 0 failed`, 140.02s) was on M2 R4 (`ba08421`), whose product/Dockerfiles differ from M3 (`docker/Dockerfile.app` now builds the SPA and copies it into `/opt/mendicant/web/dist`, FastAPI serves `index.html` at `/`, and retest/report routers are mounted). L4 and Step 4 smoke must be re-observed on real Docker for `Mendicant-M3-R1.zip`.
- **Step 4 live Docker smoke on M3:** NOT run here for the same reason. Target remains 15/15 steps `"ok": true` and `cleanup_performed: true` (plus optional unauthenticated `curl -fsS http://127.0.0.1:<port>/ | grep 'id="root"'` SPA check).
- **`ci_local.sh --full` end-to-end on a Docker host:** NOT run as a single combined command here (its fast tier, L6 Playwright, and Lighthouse components were each run green here separately; its L4 leg needs real Docker). The script's `--full` branch now executes fast tier + L4 (zero-skip JUnit enforced) + L6 Playwright (zero failed/skipped/flaky enforced) + Lighthouse (>= 90 enforced) and exits 0 only if all pass.
- **GitHub Actions `.github/workflows/e2e.yml`:** workflow file authored (`v1-e2e-gates`, runs `./scripts/ci_local.sh --full` on `ubuntu-latest` with Python 3.12 and Node 22 on PR to `main`, nightly schedule, and `workflow_dispatch`) but **never executed on GitHub**. Do not claim a GitHub Actions pass until an actual GitHub run is observed.
- **v1 Definition of Done (Section 18.1) items outside M3 scope:** real external lab assessment with real model workers (HackSmarter/V100S or cloud profile field proof, item 6), signed/pinned release images and SBOM/cosign artifacts (item 5), and `ci_local.sh --full` green on GitHub Actions (item 4) remain open for M4 / release sign-off. M3 itself must not be marked owner-complete until the operator confirms real-Docker L4 and Step 4 (and optionally `--full`) green on the unmodified `Mendicant-M3-R1.zip`.

### 16.5 M4 execution record (`0.2.0a1`, PRD rev 1.5.0, local observed results and pending external exit gates)

Verified M4 code/scripts/tests commit: `e91599db8daa232af026f65e85f5cc073a45eaeb` (plus docs-only Commit 2 adding this 16.5 record and scanner self-literal allowlist line; shipped deploy package `commit_sha` is recorded in `Mendicant-M4-R1.zip` `RELEASE_INFO.json`). First M4 package follows naming rule `Mendicant-M4-R1.zip` (`"package": "Mendicant-M4-R1"`, `"milestone": "M4"`, `"run": "R1"`, top folder `Mendicant/`).

#### Owner decision recorded on M3 container verification

After receiving `Mendicant-M3-R1.zip`, the owner asked whether container testing was needed for M3 and then instructed `Continue` without reporting a Docker host run. Consequently **M3 real-Docker L4, Step 4 live Docker smoke, and combined `ci_local.sh --full` on real Docker remain UNOBSERVED** (never claimed green). Those container checks were deferred to the release verification run and apply to M4's package as well (M4 changes `mendicant/db/base.py` busy_timeout, lifespan maintenance loop, and audit writes in addition to M3's `Dockerfile.app` SPA build and FastAPI SPA serving). M3's own Section 16 M3-row exit gates (L6 Chromium + Firefox/WebKit smoke, L5 Scenario B and C, XSS tests, Lighthouse >=90) WERE observed green locally and re-observed on M4 code below.

#### 1. FR-NFR-02 WAL maintenance, auto-backup, and busy_timeout (implemented and observed)

- `mendicant/maintenance.py` + lifespan wiring in `mendicant/api/app.py`: periodic `PRAGMA wal_checkpoint(PASSIVE)` (default `MENDICANT_CHECKPOINT_INTERVAL_S=300`s) and nightly restart-free online backup at `MENDICANT_AUTO_BACKUP_TIME` UTC `HH:MM` (default `03:00`, controlled by `MENDICANT_AUTO_BACKUP_ENABLED` default on). Loop sleeps 60s before first tick so short test lifespans never trigger background backups. Pure sync functions run in threads via `asyncio.to_thread` and take keyword-only retention args correctly (a positional-arg TypeError caught by the first soak run was fixed and re-verified).
- Auto backups reuse the exact manual `_create_backup_archive` builder (SQLite backup API snapshot, pre-zip `integrity_check`, `manifest.json`, `SHA256SUMS`, artifact blobs), saved to `<data-dir>/backups/auto/` (`/data/backups/auto/` in Compose). Retention keeps the UNION of newest per UTC date over last 7 dates and newest per ISO week over last 4 ISO weeks (<=11 archives, >=7 daily dates in nightly use). Only strict-pattern auto filenames in `backups/auto/` are pruned; parent manual backups untouched. Pre-restore safety backups stay in main `backups/` so they can never be pruned by auto retention.
- `GET /api/backups`, `GET /api/backups/{filename}/download`, and `POST /api/system/restore` extended with `_find_backup_archive` so `backups/auto/` archives are listed, downloaded, and restorable through the existing API without changing OpenAPI paths/schemas (OpenAPI remains **137 paths**, snapshot check passes). Automatic backups write `backup.auto_created` audit rows (`actor='system:maintenance'`).
- PRD drift fix: `BUSY_TIMEOUT_MS` in `mendicant/db/base.py` changed from `20_000` to `30_000` to match FR-NFR-02 `busy_timeout=30000`. Soak engine-connection check confirmed all six PRAGMAs now match FR-NFR-02 (`journal_mode='wal'`, `synchronous=1`, `foreign_keys=1`, `busy_timeout=30000`, `wal_autocheckpoint=1000`, `journal_size_limit=67108864`).

#### 2. Soak and multi-day retention observed results (`docs/SOAK.md`, `docs/mendicant/wal-soak-m4.json`)

- **Shortened local soak: 90.056s wall** (explicitly NOT a 24h soak). Workload: 4 concurrent writers each committing a real domain write (`create_fact` + 2 anchors + outbox via `create_fact`), 5 traffic rows, and a simulated LLM call metadata `ActivityEvent` (`kind='llm.call_churn'`, `payload.simulated=true`; no external LLM calls) per tx, plus 2 concurrent readers.
- Committed write transactions: **6,033** (write errors **0**); concurrent read queries **1,710** (read errors **0**); rows written: 30,165 traffic interactions, 6,033 facts, 6,033 simulated LLM churn events. Write tx latency p50 **8.373 ms**, p95 **13.793 ms**, max **123.006 ms**. DB file grew 851,968 B -> 19,275,776 B (18.383 MiB).
- WAL size: max observed `-wal` **0.786 MiB** (824,032 B) over 182 samples, final post-checkpoint `-wal` **0 bytes**; 9 passive checkpoints (0 errors). Because `wal_autocheckpoint=1000` plus passive checkpoints kept WAL small, this run proves checkpointing/backup stability and bounded WAL under load, **not** stress of the 64 MiB `journal_size_limit` ceiling itself.
- Auto backups during soak: **5** created and each verified immediately (zip CRC, `SHA256SUMS`, manifest sha256, extracted snapshot `integrity_check='ok'`, `foreign_key_check` empty; same-day pruning removes older same-day files so verification runs at creation time) plus final quiescent backup verified; `backup.auto_created` audit rows = **6**.
- Restore to a second location: both the final archive AND a preserved mid-soak hot online backup were restored with `scripts/offline_backup_restore.py restore_backup` into isolated directories with `restored=True`, `integrity='ok'`, standalone sqlite `integrity_check='ok'`, 0 FK violations, and restored fact count matching manifest snapshot. Soak overall `pass: true`, exit code `0`.
- Retention sweep: 45 simulated daily dates (+ 4 extra same-day backups on days 5/15/25/35 -> 49 `run_auto_backup` calls) yielded **9 remaining files** (<=11 union bound), 9 distinct UTC days, **4** distinct ISO weeks, idempotent second pass pruned **0**, manual sentinel zip in parent `backups/` preserved (`pass: true`).

#### 3. FR-NFR-01 benchmark results on exact reference fixture (`docs/BENCHMARKS.md`, `docs/mendicant/benchmarks-m4.json`)

Environment: **AMD EPYC, 2 logical CPUs, 3.91 GiB RAM, ext4**, Python 3.12.12. Exact seeded fixture verified by SQL counts: 1 engagement, **10,000** asset nodes, **30,000** asset edges, **50,000** exploration nodes (1,000 goals + 15,000 intents + 34,000 facts), **120,000** exploration edges, **250,000** `activity_events`, **25,000** traffic flows. Fixture seed 9.7s; total benchmark wall 46.57s. Real `mendicant serve` subprocess + real endpoints/engine functions; 5 PASS and 4 DEVIATION. PRD M4 hard exit gate explicitly permits benchmark targets met **or documented measured deviations**, so these 4 deviations are reported openly rather than tuned away.

| Metric | Target | Observed | Result |
| --- | --- | --- | --- |
| Cold process start to `/api/ready` | <10s | **2.273 s** (host process on pre-migrated DB, not container start) | PASS |
| Graph ego 2-hop `/graph/exploration?max_depth=2&limit=2000` | p95 <150 ms | p50 **184.565 ms**, p95 **202.957 ms** (avg 2,000.0 nodes; all 60/60 responses hit 2,000-node `truncated` cap) | DEVIATION |
| Global search `/api/search?q=benchneedle` | p95 <300 ms | p50 **16.752 ms**, p95 **18.341 ms** | PASS |
| Asset CTE `asset_subtree` depth<=8 cycle-safe on 10k/30k | p95 <200 ms | p50 **191.594 ms**, p95 **211.620 ms** (avg **6,014** nodes returned) | DEVIATION |
| `claim_intent` 24 concurrent agent tasks | p95 <40 ms, 0 lock errors | p50 **23.395 ms**, p95 **838.108 ms**; claimed **480/480**, duplicate claims **0**, lock errors after retries **0** | DEVIATION |
| Short write tx (fact + 2 anchors + outbox) | p95 <30 ms | p50 **5.008 ms**, p95 **5.739 ms** | PASS |
| SSE commit-ack to SSE frame delivery | p95 <500 ms | p50 **1.996 ms**, p95 **2.455 ms** (upper bound from POST dispatch p95 **15.516 ms**) | PASS |
| >=20 concurrent SSE clients | >=20 tabs non-blocking | **25** clients held open during 20 HTTP writes; `nonblocking_verified=True`, write p95 **137.343 ms** | PASS |
| LLM first delta provider SSE write -> UI SSE | <100 ms | max **187.317 ms**, mean **183.303 ms** over 5/5 runs (post-dispatch p50 ~302ms) | DEVIATION |

Supplementary measurements and honest root-cause notes:
- Supplementary `exploration_descendants` CTE depth<=8 from root goal returned avg **9,608 nodes** at p95 **327.494 ms**.
- Single-worker sequential `claim_intent` baseline was p50 **8.542 ms**, p95 **9.195 ms** vs 24-worker burst p50 23.395 / p95 838.108 ms. Under NullPool, every transaction opens a fresh SQLite connection (and aiosqlite connection thread plus PRAGMA setup) and SQLite allows one writer at a time; bursty 24-way simultaneous claim contention queues transactions. Correctness held (0 lock errors surfaced after retry policy, 0 duplicate claims, 480/480 claimed). On a multi-core host or with connection-reuse/burst pacing this should be re-measured on the operator machine.
- LLM first-delta latency (~183ms) directly tracks the **200ms** delta flush timer in `mendicant/engine/chat.py` (`asyncio.sleep(0.2)` and `due = now_m - last_flush_t[0] >= 0.2`). PRD's `<100 ms` target is in tension with its own `coalescing window 200 ms` parenthetical: worst-case wait for a 200ms periodic flush plus forwarding is ~200ms by design. Changing the flush cadence is a product trade-off (delta batching overhead vs first-token latency) left for owner decision; reported as measured deviation here.
- Global search implementation caveat: `/api/search` currently executes SQL `LIKE '%term%'` over asset values, fact statements, and finding titles (FTS and traffic index are not searched on that endpoint). Latency above is real measurement of the existing endpoint.

#### 4. Audit log completeness review (`docs/AUDIT_COVERAGE.md`, `scripts/audit_coverage_m4.py`)

- Live route enumeration verified 1:1 against OpenAPI (`(method, path)` parity assertion) handles FastAPI's lazy `_IncludedRouter` wrappers correctly. 86 mutating routes: **62** direct `write_audit` in handler, **2** via module-level helper (`/api/setup`, `/api/auth/setup` via `_handle_setup`), **13** verified inside service/engine/runner transactions with cited action literals asserted present in source files (incl `approval.approved`/`rejected`, `task.start`/`stop`/`resume`/`complete`/`emergency_stop`/`pause_begin`, `task.scope_updated`, `policy.emergency_stop_all`/`stop_cleared`, `steering.applied`, `finding.retest_started`) -> **77/86 audited (89.5%)**.
- Remaining 9 routes each explicitly dispositioned, **0 `needs_review`**: **1** exemption (`/internal/traffic/ingest` machine flow ingest, where flows and attribution anomalies are persisted in traffic tables) and **8** non-persisting diagnostics/in-memory reloads/read-only skill diff (`llm-profiles/test` x2, `mcp-servers/test` x2, `mcp-servers/reload`, `mcp-servers/{id}/restart`, `settings/llm/apply`, `skills/review`) with per-route justification. Note for operators: outbound LLM/MCP connection-test probes are in that non-persisting group and are not individually audit-row logged.
- Remediation transparency: initial handler-only AST scan flagged retest start as un-audited. Source review showed `RetestManager` ALREADY writes `finding.retest_started` inside its transaction; the temporary duplicate router audit I added was removed. Genuine gaps fixed and integration-tested: `finding.retest_cancelled` (cancel previously had no audit row), `intent.requeued_as_new` (in same tx), `task.sandbox_ensure`, `task.sandbox_stop`, `asset.imported` (counts/format only), `chat.message_enqueued` (char count/flags only, no prompt text), and `chat.run_cancel_requested`. Automated test `test_audit_coverage_inventory_zero_unclassified` fails CI if future routes add unclassified mutations.

#### 5. Supply chain, SBOM, pip-audit, and clean-room audit

- `scripts/release/sbom.py` generates CycloneDX 1.5 JSON for Python runtime (**63** pinned `requirements.lock` packages, independent of local dev installs) and web production (**140** unique `name@version` packages from `package-lock.json` excluding dev/devOptional). `THIRD_PARTY_NOTICES.md` generated from same locks; `--check` passes and `requirements.lock` vs `requirements-dev.lock` shared pins verified identical (0 version diffs).
- `pip-audit` executed for real against the full local venv site-packages (which includes dev and mitmproxy packages, a superset of the 63 runtime packages): raw `pip-audit` exit **1**, **1 known vulnerability in 1 package**: `pillow==13.0.0` `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`, `ImageMath` `INT32_MIN / -1` or `% -1` SIGFPE on crafted mode-I TIFF), `fix_versions: []` (no upstream patched release). Repo-wide search of `mendicant/` found **zero** `PIL` or `ImageMath` imports/calls (Pillow is a declared dependency also pulled into PDF rendering paths via `xhtml2pdf`; `requirements.lock` also pins `pillow==13.0.0`). Documented exception in `docs/mendicant/pip-audit-ignore.json` with `reason`, `fix_status`, and `review_by: 2027-01-31`; `scripts/pip_audit_gate.py` evaluated `pass: true` with 0 unmatched and 0 unused exceptions. Gate fails on new unreviewed advisories, expired review dates, or stale unused exceptions.
- `scripts/cleanroom_audit.py` observed `pass: true`: forbidden reference imports in code **0**, legacy brand strings in code **0**, reference-name and legacy-brand strings anywhere in scanned files **0**; unreviewed copyleft **0** in Python full inventory (70 distributions, allowlist `svglib`), Python runtime closure (63), and web prod closure (140). Honest license boundary: `svglib` (`LGPL-3.0-or-later` via `xhtml2pdf`) is present as the single M0-reviewed allowlisted LGPL transitive dependency (unmodified library with shipped license text). Mendicant is MIT, but dependency closure is NOT 100% MIT-only while `xhtml2pdf` -> `svglib` remains; replacing `xhtml2pdf` with a permissive PDF renderer is recorded as the v1 option if strict zero-LGPL distribution is desired.

#### 6. CI / release workflows and local re-verification

- `.github/workflows/ci.yml`: fixed a real GitHub CI failure risk where `mitmproxy` (absent from `requirements-dev.lock`) is needed by the zero-skip pytest run while install used `--require-hashes`; mitmproxy is now installed in a separate `pip install "mitmproxy>=12,<13"` step. Bumped `checkout`/`setup-python`/`setup-node` to Node 24 action tags (`@v7`, Node 22 runtime configured; GitHub removed Node 20 from hosted runners 2026-09-16). Added `supply-chain-hardening` job (runtime lock venv, `pip-audit` gate, CycloneDX SBOM generation, notices `--check`, clean-room audit, artifact upload) and `secret-scan` job (`gitleaks/gitleaks-action@v3`, Node 24 runtime; note on organization-owned repos gitleaks-action requires `GITLEAKS_LICENSE` secret). Also updated `l4-docker` and `clean-install` tags to v7.
- `.github/workflows/e2e.yml`: bumped to `checkout@v7`, `setup-python@v7`, `setup-node@v7` (already uses modern `pip install -e ".[dev]" "mitmproxy>=12,<13"` unpinned single command and runs `ci_local.sh --full`).
- `.github/workflows/release.yml`: added SBOM generation into `dist/`, notices `--check` and clean-room gate, appended SBOM hashes to `dist/SHA256SUMS.txt` and self-verified, and added `multiarch-images` job (matrix over all 4 Dockerfiles incl sandbox which pins amd64+arm64 tool hashes; `linux/amd64,linux/arm64`, Buildx `provenance: true`/`sbom: true` OCI attestations, `sigstore/cosign-installer@v4.1.4` keyless OIDC `cosign sign --yes <img>@<digest>`) gated on `environment: release` and `inputs.push == true` (default false). Documented in `docs/mendicant/releasing.md` with verification commands and explicit non-execution note.
- Workflows are YAML-parsed and unit-tested for required steps, but **NONE has been run on GitHub Actions**. No multi-arch image has been built/pushed or cosign-signed here.
- Local gates re-verified on M4 code (Python 3.12.12):
  - Default pytest: **421 passed in 239.34s (0:03:59)** (409 on M3 R1 + 12 new M4 tests), JUnit totals verified `tests=421, skipped=0, failures=0, errors=0` (targeted 12 new tests re-run after final doc/template tweaks: **12 passed**). OpenAPI snapshot 137 paths unchanged (`export_openapi.py --check` ok). `ruff check mendicant scripts tests` all checks passed. Supply-chain license allowlist gate passed.
  - Web: `npm run lint`, `npm run typecheck` (incl OpenAPI TS sync), vitest **14 passed (14)** (3.76s), production `vite build`, and `npm audit --omit=dev --audit-level=high` (`found 0 vulnerabilities`) all green.
  - L6 Playwright re-run on M4 backend: **12 passed (28.4s)**, JSON stats `expected=12, skipped=0, unexpected=0, flaky=0` (28.39s), max 2050-node graph longtask **53.0 ms**, Chromium `161.0.8219.4`, Firefox `162.0.1`, WebKit `27.2` (`webkit-2413`).
  - Lighthouse 12.8.2 accessibility on M4: **100 on all 7 pages** (`docs/mendicant/lighthouse-a11y-m4.json`), exit 0, 0 orphaned harness processes.

#### 7. M4 hard exit gates NOT yet met (never claim M4 milestone complete / v1 DoD complete)

1. **GitHub Actions `ci_local.sh --full` green twice consecutively with no flaky retry masking:** NOT observed (zero GitHub runs executed from here; `.github/workflows/e2e.yml` authored for this and `ci.yml` updated). GitHub `e2e.yml` and `ci.yml` also overlap L4 runs, which is fine for signal redundancy at cost of CI minutes.
2. **Full 24h wall-clock WAL/disk soak:** NOT observed (only the shortened 90.056s soak above plus 45-day simulated retention sweep). Run `scripts/soak_wal_m4.py --hours 24` on an operator host.
3. **Real non-fixture end-to-end lab assessment:** NOT performed (requires operator's real target authorization, local Strata V100S model and a cloud model profile with real API credentials). Must complete E2E on both local Strata on V100S and one cloud model, produce real exported PDF/HTML report and backup archive, and demonstrate clean restore on a second machine. M4 benchmark/soak/retest data here are explicitly synthetic fixtures/simulated churn and do not count as field proof.
4. **Real-Docker L4 (`10 passed, 0 skipped`), Step 4 live smoke (15/15), SPA `/` container check, and `ci_local.sh --full` on real Docker for the shipped M4 package:** NOT observed here (no Docker daemon in build sandbox). `Mendicant-M4-R1.zip` includes `AGENT_RUNBOOK.md` with exact steps so one Docker host run closes both deferred M3 and M4 real-Docker container gates.
5. **v1 Section 18.1 remaining items:** field proof, signed/pinned multi-arch release images verified from actual GHCR/cosign runs, SBOM/cosign artifacts attached to an approved release, and twice-consecutive green GitHub `--full` remain open until real runs complete. PRD marks M4 CODE COMPLETE only, not milestone-complete.

#### M4 Run 2 remediation and re-verification (PRD rev 1.5.1, after external `agent-01` M4-R1 run)

**External `Mendicant-M4-R1.zip` verification report on `agent-01` (Ubuntu 26.04.1, kernel 7.0.0-44, 8 cores / 14 GiB, Docker 29.1.3, Compose 2.40.3, uv CPython 3.12.12, Node v26.15.1/npm 12.2.2, Docker via `sg docker -c` because login session lacked docker group):**
- Package identity, zip sha256 (`76901bbe...`), fresh-unzip byte identity, and all 4 `SHA256SUMS.txt` digests verified OK; exec bits and shell syntax OK.
- **Gate 3A PASSED on external Docker host:** `421 passed in 324.18s (0:05:24)` on CPython 3.12.12 (0 skipped, 0 failed, 0 errors).
- Optional notices `--check` and clean-room audit PASSED on host (clean-room 479 files scanned, 0 unreviewed copyleft beyond allowlisted `svglib`).
- **120s shortened WAL soak PASSED on host** (`soak_wall_seconds=120.133`, total command wall 2m05.27s, `"pass": true`): 6,998 write txns (0 errors), 2,169 reads (0 errors), write p50 13.324 ms / p95 50.695 ms / max 133.187 ms, max WAL 0.974 MiB (0 bytes post-checkpoint), 8 passive checkpoints (0 errors), 4 auto-backups all verified, offline restore verified (`integrity ok`, 0 FK errors, fact count matched), mid-soak hot backup restore OK, retention 9 remaining <=11 and idempotent, all FR-NFR-02 PRAGMAs matched (`busy_timeout=30000` confirmed on external host). Explicitly NOT a 24h soak.
- **Gate 3B L4 FAILED: `10 errors in 4.67s` (all 10 errored at session fixture setup, 0 passed)**, and **Step 4 smoke FAILED at `install_sh_exit_zero` (0/15 steps, cleanup_rc 0, no containers started)**. One root cause (F-1): `docker/Dockerfile.app` `webbuild` stage only ran `COPY web/ ./`, while `web/scripts/check-openapi-sync.mjs` invokes `openapi-typescript` on `join(root, '..', 'openapi.json')` = `/src/openapi.json`, which did not exist in image -> `ResolveError: ENOENT: no such file or directory '/src/openapi.json'` during `npm run build`. Host `npm run build` succeeded because `/home/agent/Mendicant/openapi.json` existed. Agent independently reproduced via `docker build --target webbuild`. Agent followed rules and did NOT patch locally. Therefore **Compose builds and Step 4 smoke for M4-R1 were broken on real Docker, and L4 has NOT passed on M3 or M4.**
- **Benchmark (F-3) FAILED deterministically 2/2 on `agent-01`:** seed+migrations succeeded and server became ready, then FIRST ego graph-exploration request (`max_depth=2`, `limit=2000`) exceeded client 15s `httpx.ReadTimeout`; `mendicant serve` spun ~100% CPU on one core, ignored SIGTERM past 20s, and cleanup `await srv.stop(sigkill=False)` raised unhandled `subprocess.TimeoutExpired` in `finally` masking the original timeout, before any `--out-md`/`--json-out` files were written (real 0m49.27s and 0m49.17s). Same script completed cleanly on build environment (SQLite **3.40.1**); `agent-01` runs a newer libsqlite3 with uv CPython (Ubuntu 26.04 era). Two code-level factors: (a) all 3 recursive CTEs used `UNION ALL` with `path` string concatenation and `instr(w.path, ...)` scans, enumerating every distinct path up to max_depth before outer `GROUP BY`/`LIMIT` (path explosion not bounded by distinct node count, highly sensitive to SQLite CTE planner/materialization differences); (b) client default timeout 15s and no SIGKILL escalation on SIGTERM timeout.
- **L6 + Lighthouse NOT RUN on `agent-01`:** browsers downloaded but failed to launch due missing OS shared libraries (libgtk-4, libpango, cairo, nss, gstreamer, etc). Agent's two sudo `npx playwright install-deps` requests timed out unanswered. Left `NOT VERIFIED` on that host (not failed code, not passed).

Verified R2 code/tests commit: `0c9e9b227371f25380886cb85ca98ff5288e522f` (shipped zip `commit_sha` recorded in `RELEASE_INFO.json` after docs commit).

**Fixes applied in `Mendicant-M4-R2.zip` (R2):**
1. **F-1 packaging fix:** `docker/Dockerfile.app` `webbuild` now has `COPY openapi.json /src/openapi.json` before `RUN npm run build`. `.dockerignore` checked to confirm `openapi.json` is not excluded. Verified locally without Docker daemon by building the exact `/src/web` + `/src/openapi.json` directory layout and running full `npm ci` + `npm run build`: passed (`openapi-typescript schema in sync with openapi.json`, `tsc --noEmit` clean, `vite build` 2,933 modules built in 4.89s, `dist/index.html` produced). Added `tests/test_m4_r2_fixes.py` Dockerfile COPY contract test (also tests `check-openapi-sync.mjs` lookup string coupling and `COPY` destination path math; venv-only, no `web/node_modules` requirement). Real `docker compose build` / L4 still must be observed on Docker host.
2. **F-3 CTE and teardown fixes:** all three recursive CTEs in `mendicant/graphs/exploration.py` (`exp_walk`, `lineage_walk`, `asset_walk`) rewritten from `UNION ALL` with `path` strings + `instr()` to `UNION` over `(node_type, node_id, depth)` / `(asset_id, depth)` with no path strings and `MIN(depth)` grouping. Each `(node, depth)` state is deduplicated on entry, bounding intermediate rows to `<= max_depth` new depth layers per distinct reachable node regardless of path multiplicity and eliminating quadratic string building. `asset_walk` and `lineage_walk` also exclude returning to root node in recursive term. Verified with a cycle-specific unit test asserting exact shortest depths and root exclusion, existing graph suites, and L6 2050-node graph suite. `scripts/benchmark_m4.py` hardened: `setup_admin(timeout_s=120.0)` (120s HTTP timeout), `_stop_serve_safely` closes client and escalates to `sigkill=True` if SIGTERM window raises `subprocess.TimeoutExpired` (unit-tested for both branches), and any exception now writes `--json-out` and `--out-md` failure reports containing partial metrics, error, shutdown info, and full traceback before exiting 1 cleanly via `main()` (failure markdown renderer verified). Note: we could not run `agent-01`'s exact SQLite version here, so **F-3's resolution on `agent-01` still requires re-running the benchmark command on `agent-01` in R2 verification.**

**Local re-verification of R2 code in build environment (Python 3.12.12, SQLite 3.40.1, no Docker daemon):**
- Default pytest on final R2 code: **425 passed in 235.05s** (JUnit `tests=425, skipped=0, failures=0, errors=0`), exit code 0. OpenAPI 137 snapshot `export_openapi.py --check` OK; `ruff check mendicant scripts tests` clean.
- Targeted graph + R2 regression tests: 20 passed including cycle/shortest-depth CTE correctness, Dockerfile layout test, and SIGKILL fallback test. L6 Playwright re-run on CTE-modified backend: **12 passed (28.9s)**, max 2050-node graph longtask 59 ms (0 failed/skipped/flaky).
- R2 full reference benchmark (`docs/BENCHMARKS.md` and `docs/mendicant/benchmarks-m4.json` now hold R2 numbers, superseding the R1 figures in the R1 table above which remain preserved as historical record): `completed: true`, `server_shutdown` `clean_exit: true, sigkilled: false, returncode: 0`, total wall **46.32s**. Result on 2 vCPU sandbox is **6 PASS / 3 DEVIATION**:
  - PASS: cold start **2.267s**, search p95 **19.054 ms**, asset CTE depth8 p95 **195.759 ms** (avg 6,014 nodes, now under 200 ms), short write tx p95 **6.888 ms**, SSE delivery p95 **2.607 ms** (from dispatch p95 15.879 ms), and 25 concurrent SSE tabs verified non-blocking (write p95 98.813 ms).
  - DEVIATION: ego 2,000-node graph p95 **212.705 ms** vs <150 ms; `claim_intent` 24-way p95 **738.944 ms** vs <40 ms (p50 23.978 ms, 0 lock errors, 0 duplicates, 480/480 claimed); LLM first delta max **182.419 ms** vs <100 ms (mean 166.883 ms, 200ms chat flush timer cause unchanged). Supplementary exploration CTE avg 9,608 nodes p95 **292.480 ms**; single-worker claim baseline p50 **9.104 ms** / p95 **11.067 ms**.

**R2 gates still pending on `agent-01` / GitHub / operator hosts (never claim as passed):**
- Gate 3B L4 `10 passed, 0 skipped` on real Docker for `Mendicant-M4-R2.zip` (never yet observed on any M3/M4 package; last real-Docker L4 pass remains M2 R4).
- Step 4 live smoke 15/15 on M4-R2 and unauthenticated `curl -fsS http://127.0.0.1:<port>/ | grep 'id="root"'` SPA check on the running container.
- Benchmark re-run on `agent-01` itself to confirm F-3 no longer hangs on host's newer SQLite.
- L6 + Lighthouse on `agent-01` ONLY after operator runs `cd /home/agent/Mendicant/web && sudo npx playwright install-deps chromium firefox webkit` (or equivalent sudo for fresh R2 dir) to supply OS browser shared libraries; sudo requests timed out twice in R1 because operator did not answer interactively. Also host docker group: run via `sg docker -c` or re-login so session has docker gid.
- Full 24h soak, GitHub Actions runs (twice-consecutive `--full` green required by M4 hard exit), multi-arch push/cosign, and real non-fixture V100S Strata + cloud field run remain open as recorded in 16.5.


#### M4 Run 3 remediation and M4-R2 real-Docker gate close-out (PRD rev 1.5.2)

R3 code/scripts/tests Commit 1: `0b25d1731ba219c26ae5f1cb6469eaef2c1590b7` (shipped zip `commit_sha` is the docs/cleanroom Commit 2 recorded in `RELEASE_INFO.json`).

External `agent-01` verification of unmodified `Mendicant-M4-R2.zip` (`package` `Mendicant-M4-R2`, `commit_sha` `4f72e2298dbb3855cc22a7b83bccc58e50cc7649`, Ubuntu 26.04.1, kernel 7.0.0-44, Docker 29.1.3, Compose 2.40.3, host SQLite 3.54.1, venv Python 3.12.16, Node v22.22.1 / npm 9.2.0):
- Provenance and package integrity: `sha256sum -c SHA256SUMS.txt` all 4 artifacts OK, exec bits and shell syntax OK. `cleanroom_audit.py` passed (`pass: true`, 481 files scanned).
- Gate 3A: **425 passed in 330.38s**, 0 skipped, 0 failed (venv Python 3.12.16 patch deviation disclosed; within required Python 3.12 range).
- Gate 3B L4 on real Docker: **10 passed in 164.91s**, 0 skipped, 0 failed (all 10 named L4 tests executed and passed). This is the first real-Docker L4 pass on M3/M4 container code and closes the deferred M3 container L4 verification for the R2 image (`docker/Dockerfile.app` SPA webbuild + `COPY openapi.json` fix confirmed working under real Docker). It was observed on `Mendicant-M4-R2.zip`, not on the `Mendicant-M3-R1.zip` archive itself, and we record that distinction explicitly.
- Step 4 live Docker smoke: canonical cleanup run `ok=true`, 15/15 steps ok, `total_seconds=21.0`; `--keep` run `ok=true`, 15/15, `total_seconds=31.6`, `cleanup_performed=false`. Unauthenticated `curl http://127.0.0.1:18788/` returned HTTP 200 containing `id="root"`. Closes Step 4 live container smoke on the R2 image (and therefore the M3 SPA container-serving changes it ships).
- L6 Playwright: **12 passed (32.2s)** exit 0 (`expected=12, unexpected=0, skipped=0, flaky=0`). WebKit OS shared libraries were installed by the operator via `sudo npx playwright install-deps webkit` (the R1 WebKit blocker was missing host libs, not code).
- Lighthouse 12.8.2: score **100 on all 7 pages** (`/login`, `/dashboard`, `/tasks`, `/findings`, `/approvals`, `/settings/llm`, `/chat`), minimum target 90, gate PASS, `LH_EXIT=0`.
- Retained host state reported by agent (left awaiting operator cleanup decision): `m4smoke002` Compose stack (`app`/`proxy`/`sandbox`) still UP via `--keep` on port 18788; `/tmp/m4r2-bench-run` (~178 MB hung benchmark DB) retained; older `/tmp/m4-bench-run` and `/tmp/m4-bench-run2` (~170 MB each from R1) also still on disk. No `m2l4*` leftovers and no orphan host processes.
- Optional benchmark FAILED TO COMPLETE (the only failing runtime item besides notices metadata drift):
  - JSON partial record `graph_ego_2hop_partial` shows 13 ego HTTP requests completed, each taking ~76.6 s (`min` 74,606 ms to `max` 78,154 ms), then `httpx.RemoteProtocolError` at `benchmark_m4.py:607` (`await admin.get(...)` in the ego loop) after the `mendicant serve` child process was externally SIGKILLed following ~17.2 minutes.
  - Root cause is SQLite recursive-CTE query planner scan amplification on host SQLite **3.54.1** (agent venv Python 3.12.16), not 8 GB RAM exhaustion: `rchar` grew to roughly **730 GB** read against a ~178 MB database with 100% single-core CPU. On the build sandbox's SQLite **3.40.1** the R2 recursive CTE queries took ~200 ms. `setup_admin(timeout_s=120.0)` only configured the HTTP client timeout, which is why 76.6-second HTTP requests were allowed to finish and why the PRD/runbook phrasing about 120s did not bound total benchmark wall time. The agent report's secondary attributions (`asset_subtree` / `exploration_descendants` lacking timeouts and SSE `read=None` spinning) are inaccurate: `asset_subtree` and `exploration_descendants` were never reached, and `read=None` belongs to `TimedSSEReader` (SSE reader), which was healthy.
  - The R2 teardown/reporting hardening DID work as designed: the partial JSON and markdown failure reports were written cleanly and `main()` exited nonzero rather than losing all output. One real telemetry bug remained: `_stop_serve_safely` reported `clean_exit: true` even when the externally killed server returned `rc=-9`.
- `generate_third_party_notices.py --check` FAILED on `agent-01` due environment-dependent license metadata drift: `sbom.py` read installed `importlib.metadata` license strings while pairing them with `requirements.lock` version strings. The agent's `.venv-m2` had `httpx2` upgraded from lock pin `2.18.2` to `2.18.4` by `pip install -e ".[dev]" mitmproxy`, yielding license `BSD-3-Clause` whereas the shipped notices had been generated against another venv (`BSD-3-Clause AND MIT`).

**Fixes applied in `Mendicant-M4-R3.zip` (R3):**
1. **Removed all recursive CTEs from graph traversal (`mendicant/graphs/exploration.py`).** `exploration_graph` ego branch, `exploration_descendants`, and `asset_subtree` now use an iterative cycle-safe Python BFS over plain batched `SELECT ... WHERE src_id IN (...)` queries in 400-id chunks (well under SQLite's legacy 999-variable limit on every build). BFS is a pure Python loop over bounded visited sets, eliminating dependence on the SQLite recursive CTE planner across 3.40.x and 3.54.x entirely. `exploration_graph` ego walk caps traversal at `limit + 1` visited nodes for exact truncation detection, orders by `(depth, type, id)`, hydrates rows in 400-id chunks, and fetches induced edges per `src_type` using the `(src_type, src_id)` index prefix (filtering `engagement_id` and endpoint membership in Python) rather than scanning engagement-wide edges. `exploration_descendants` and `asset_subtree` keep their public signatures and depth/root-exclusion semantics (verified by cycle tests); docstrings in `mendicant/db/graph.py` updated from "recursive CTE" to "BFS traversal". Existing JSON benchmark keys `lineage_cte_*` are retained unchanged for schema compatibility, but the underlying queries are now BFS.
2. **Benchmark deadline and clean-exit hardening (`scripts/benchmark_m4.py`).** HTTP ego requests use explicit `httpx.Timeout(20.0)`; `asset_subtree` and `exploration_descendants` read transactions are wrapped in `asyncio.wait_for(..., timeout=20.0)`. `_stop_serve_safely` now sets `clean_exit` strictly to `(rc == 0)` (externally killed `-9` returns `clean_exit: false` with `returncode: -9`, unit-tested), while still escalating to SIGKILL on SIGTERM timeout and always writing partial failure reports on exception.
3. **Deterministic SBOM licenses and `THIRD_PARTY_NOTICES.md`.** Built a clean hash-locked venv from `requirements.lock` (`pip install --require-hashes -r requirements.lock`) and recorded exact installed versions and license strings for all 63 runtime packages into committed `scripts/release/runtime_licenses.json` via `scripts/release/refresh_runtime_licenses.py`. `scripts/release/sbom.py` no longer imports `importlib_metadata` and is a pure function of `requirements.lock` pins plus `runtime_licenses.json` (raising `ValueError` if pins and map keys or versions disagree). Regenerated `THIRD_PARTY_NOTICES.md` (63 Python + 140 web production entries; lock `httpx2 2.18.2` license verified as `BSD-3-Clause`, Pillow `13.0.0` as `MIT-CMU`). `--check` now passes identically before and after `.venv` package upgrades. Added `test_notices_and_sbom_ignore_local_venv_metadata` in `tests/test_m4_supply_chain.py`.

**Local R3 verification in build environment (Python 3.12.12, SQLite 3.40.1, 2 vCPU AMD EPYC, 3.91 GiB RAM, ext4, no Docker daemon):**
- Default pytest on final R3 code: **426 passed in 240.50s** (JUnit `tests=426, skipped=0, failures=0, errors=0`), exit code 0 (`426 passed in 240.50s`).
- OpenAPI 137 snapshot `export_openapi.py --check` OK; `ruff check mendicant scripts tests` clean; license allowlist gate clean; `generate_third_party_notices.py --check` exit 0.
- Full local R3 benchmark (`docs/BENCHMARKS.md` and `docs/mendicant/benchmarks-m4.json` updated to R3 BFS run): `completed: true`, `server_shutdown` `clean_exit: true, sigkilled: false, returncode: 0`, total wall **56.875s**, cold start **2.265s**. Result: **6 PASS / 3 DEVIATION** on the exact fixture (10k asset nodes, 30k asset edges, 50k exploration nodes, 120k exploration edges, 250k `activity_events`, 25k traffic flows):
  - PASS: cold start 2.265s (<10s); global search p95 **18.359 ms** (p50 16.430 ms, <300 ms); asset depth-8 subtree p95 **188.238 ms** (p50 171.233 ms, avg 6,014 nodes, <200 ms); short write tx p95 **5.423 ms** (p50 4.841 ms, <30 ms); SSE delivery p95 **2.051 ms** (p50 1.790 ms; from POST dispatch p95 12.781 ms, <500 ms); 25 concurrent SSE clients nonblocking with write p95 **95.661 ms**.
  - DEVIATION: ego 2-hop p95 **223.602 ms** vs <150 ms (p50 201.451 ms, avg 2,000 nodes, 60/60 truncated; compare R2 `agent-01` host ~74.6-78.1s per request); `claim_intent` 24-way p95 **579.669 ms** vs <40 ms (p50 26.275 ms, 0 lock errors, 0 duplicate claims, 480/480 claimed); LLM first delta max **184.195 ms** vs <100 ms (mean 179.979 ms over 5/5 runs; 200 ms chat flush timer in `chat.py` unchanged cause).
  - Supplementary exploration depth-8 BFS (`exploration_descendants`, JSON key `lineage_cte_exploration_depth8`): p95 **657.36 ms**, avg 9,608 nodes (bounded, sub-second even on 2 vCPU sandbox vs multi-minute CTE spin on SQLite 3.54.1).
  - IMPORTANT SCOPE NOTE: sandbox runs SQLite 3.40.1. Removing recursive CTEs removes the 3.54.1 planner code path by construction, but **the benchmark still must be re-run on `agent-01` (SQLite 3.54.1) in R3 to confirm observed host behavior**. Do not claim host SQLite 3.54.1 benchmark pass until that run completes.
- Local L6 Playwright on R3: `11 passed, 1 failed` (Chromium and Firefox suites and all Chromium dual-graph tests passed; sole failure was `webkit-smoke` failing at `browserType.launch` before any page code executed because sandbox cleanup pruned host shared libraries `libgtk-4.so.1`, `libgraphene-1.0.so.0`, `libgstcodecparsers-1.0.so.0` and the sandbox user lacks sudo to install them). WebKit itself is NOT counted as locally passed here; it WAS observed passing as part of `12 passed` on `agent-01` for R2.

**R3 gates still pending on `agent-01` / GitHub / operator hosts (never claim as passed):**
- Full M4-R3 Gate 3A (`426 passed`), Gate 3B L4 (`10 passed, 0 skipped`), and Step 4 smoke 15/15 on the unmodified R3 commit (required because `exploration.py` and `benchmark_m4.py` changed in R3).
- `benchmark_m4.py` re-run on `agent-01` (SQLite 3.54.1) confirming `completed: true` and `server_shutdown.clean_exit: true` with millisecond/second-scale graph queries rather than 76s+ spins; `generate_third_party_notices.py --check` exit 0 on host `.venv-m2`.
- L6 (12/12, including WebKit on the host where `install-deps` was already run) and Lighthouse on R3.
- Full 24h soak, GitHub Actions runs (twice-consecutive `--full` green required by M4 hard exit), multi-arch push/cosign, and real non-fixture V100S Strata + cloud field run remain open as recorded in 16.5. M4 milestone remains code complete, not hard-exit complete.


#### M4 Run 3 external close-out on `agent-01` (PRD rev 1.5.3, package commit `a1d0f7f553ca528fe211a6d6d7f3708ff07feaba`)

Owner uploaded the final `MENDICANT-M4-R3` operator verification report for unmodified `Mendicant-M4-R3.zip` (`package` `Mendicant-M4-R3`, `commit_sha` `a1d0f7f553ca528fe211a6d6d7f3708ff07feaba`, `dist/SHA256SUMS.txt` 4/4 `OK`, exec bits and shell syntax OK, no shipped source/test/Dockerfile/compose/lock file modified). All seven package gates PASSED as reported and cross-checked against our prompt and runbook requirements:
- **Environment drift disclosed on `agent-01` relative to R2 and runbook:** Python **3.14.9** (R2 was 3.12.16; runbook documented reference window is 3.12/3.13), `sqlite3.sqlite_version` **3.53.1** (R2 report stated 3.54.1; neither 3.54.1 nor our sandbox 3.40.1 was the exact R3 binary's SQLite), Node **v26.15.1** / npm **12.2.2** (R2 was Node v22.22.1/npm 9.2.0; runbook recommends Node 22), pytest 9.2.0, mitmproxy 12.3.2, Docker 29.1.3 (containerd snapshotter over overlayfs), Compose 2.40.3. Docker access used `sg docker -c '...'`, no sudo, `docker.sock` untouched. This proves Python 3.14.9 and Node 26 work for these gates, while official target runtime guidance remains Python 3.12 (inside Docker images unchanged).
- **Gate 3A:** `426 passed in 326.26s` (0 skipped, 0 failed), total `WALL_SECONDS=330.27`, exit 0, on Python 3.14.9.
- **Supply chain and clean-room:** `generate_third_party_notices.py --check` exit 0 (`in sync`) after `.venv-m2` installed mitmproxy (proving the R3 lock+map fix eliminated host drift), `cleanroom_audit.py` exit 0 `pass: true` (482 files scanned). Live `pip-audit` network scan was not a separate step in this report; its gate logic and expiry handling are unit-tested inside Gate 3A (`test_m4_supply_chain.py`).
- **FR-NFR-01 benchmark on host:** exit 0, `completed: true`, `server_shutdown` `{clean_exit: true, sigkilled: false, returncode: 0}`, `total_wall_seconds` **82.093** (external `WALL_SECONDS` 84.99), cold start **2.900s**. The 17-minute / 76s-per-request spin is GONE with Python BFS. **5 PASS / 4 DEVIATION** (allowed by PRD M4 with documented deviations):
  - PASS: cold start 2.900s (<10s); search p95 **23.304 ms**; short write tx p95 **8.126 ms**; SSE delivery p95 **2.369 ms**; 25 SSE clients non-blocking.
  - DEVIATION: ego 2-hop p95 **311.914 ms** (<150 ms target; compare ~76,600 ms per request on R2); asset depth-8 lineage (`asset_subtree` BFS, reported under the legacy `lineage_cte` label) p95 **257.278 ms** (<200 ms target); `claim_intent` 24-way p95 **845.339 ms** (<40 ms target; 0 lock errors, 0 duplicate claims, 480/480 claimed); LLM first delta max **251.173 ms**, mean **239.520 ms** (<100 ms target; 200 ms chat flush timer cause). `all_pass=false` in the report reflects only target deviations, not hard-gate failure.
- **Gate 3B L4 real Docker:** clean unmodified retry **10 passed in 161.85s**, 0 skipped, 0 failed (`WALL_SECONDS=162.29`, exit 0). All 10 named L4 tests listed and verified. Attempt 1 failed at the session fixture (`tests_l4/conftest.py:76`, `docker compose build`, `10 errors in 3.25s`) on a host containerd snapshot-export fault: `failed to prepare extraction snapshot ... parent snapshot sha256:84634d... does not exist: not found` while exporting `mendicant/proxy:0.2.0a1` (plus informational BuildKit Bake warning `buildx isn't installed`). Resolved by an unmodified retry with no prune/restart/sudo and no code change. Recorded as a flaky host infrastructure attempt (attempt 1 failed, not passed), followed by a clean full pass. No `m2l4*` leftovers.
- **Live smoke and SPA:** `agent_live_smoke.py --project m4smoke001 --port 18787` `ok=true`, 15/15 steps ok, `cleanup_performed=true`, `total_seconds=21.2` (wall 23.52s). SPA verified via `--keep` project `m4smoke003` on port 18788: HTTP 200 and `id="root"` found; stack torn down afterwards and its non-compose dynamic sandbox container (`mendicant-sbx-69195aa7a7da`) plus workspace volume explicitly cleaned by label. Report states no `m4smoke*`/`m2smoke*` compose projects remain (the earlier retained R2 stack is no longer present).
- **L6 Playwright and Lighthouse:** clean retry after building SPA: **12 passed (30.3s)**, JSON stats `expected=12, unexpected=0, flaky=0, skipped=0` (all 8 Chromium hard gates including 2050-node graph pagination, SSE replay, XSS neutralization, plus Chromium/Firefox/WebKit smoke). Lighthouse 12.8.2 exit 0 with **100 on all 7 pages** (min 90), zero failing audits, harness torn down. Attempt 1 failed (`1 failed, 11 did not run`) at `auth-setup.spec.ts` because only `npm ci` had been run and `web/dist/index.html` was absent, so FastAPI returned the JSON API root instead of redirecting/serving `/setup`; running `npm run build` (build artifacts only) fixed it. Runbook updated in this docs commit to put `npm ci && npm run build` explicitly before standalone L6. Full `ci_local.sh --full` wrapper was NOT executed on host (components run standalone as allowed for Gate 3C, not equivalent to GitHub `--full`).
- **120s WAL soak:** exit 0, `pass: true`, `soak_wall_seconds` **120.197** (explicitly NOT a 24h soak), 6,969 write txns (0 errors), 2,159 reads (0 errors), max WAL **0.723 MiB**, final WAL 0 bytes, 8 checkpoints (0 errors), 4 auto-backups created / 5 verified OK, full and hot restore verified (`integrity_check` ok, 0 FK violations), PRAGMAs match FR-NFR-02 including `busy_timeout=30000`, 45-day simulated retention `pass=true` with manual sentinel preserved.
- **Remaining host state and informational items:** one pre-existing container `mendicant-sbx-1ba2222b9474` (Exited 137, created ~14h before the session) and its workspace volume remain untouched per operator instruction; no orphaned server/browser processes. `npm ci` reported **28 vulnerabilities (20 moderate, 8 high)** on shipped `web/package-lock.json` (earlier sandbox full dev-tree audit recorded 30 = 20 moderate + 10 high; counts shift with advisory feed and npm client version, dev-heavy tree, prod `npm audit --omit=dev` gate still enforced in `ci_local.sh`). Left unchanged to keep lockfile unmodified.

**M4 milestone hard exit gate status after R3 external pass:**
Still OPEN and never claimed as passed:
1. GitHub Actions `--full` green twice consecutively on GitHub-hosted runs (no flaky retry masking), including multi-arch build, SBOM, cosign signing, SHA256SUMS workflow execution.
2. Full **24-hour** wall-clock soak (`--hours 24`, ~86,400s) with auto backup, retention, and WAL caps verified. Only shortened 120s soaks have been run.
3. Real **non-fixture** lab assessment completed end-to-end with a **local Strata model on V100S** and **one cloud model**, producing a real exported **PDF/HTML** report and a **backup archive restored cleanly on a second machine**.
M4 code and packaged local/Docker verification scope is complete and externally green on `Mendicant-M4-R3.zip` commit `a1d0f7f553ca528fe211a6d6d7f3708ff07feaba`. No M4-R4 package was required for R3 findings because neither failure on attempt 1 was a code/package defect (the later M4-R4 run packages the separate unified inference feature work).

### M4-R4 unified inference architecture package (PRD 1.5.4 / close-out 1.5.5, external package gates PASSED, remaining M4 hard exit gates pending)

Packaged as `Mendicant-M4-R4.zip` (`package` `Mendicant-M4-R4`, exact package commit recorded in `RELEASE_INFO.json`) on top of docs commit `0dc24d6` at owner packaging request. The official `scripts/release/build.py` builds from committed `git archive HEAD` with a clean tree, so packaging this work required a local commit (no `git push` performed); this supersedes the earlier leave-uncommitted review instruction for the deployment artifact. The change set introduces `mendicant/inference/` shared protocol adapters (`openai_chat`, `openai_responses`, `openai_completions`, `anthropic_messages`, `ollama_native`), unifies `llm/pool.py` and `providers/pool.py`/`agents/llm.py` transport dispatch while preserving each pool's orchestration semantics, adds Alembic migration `0005_inference_profiles` (`protocol` String(32), `auth_method`, `reasoning_effort`, `reasoning_budget_tokens`), removes `local_only_llm` (FR-3.10 marked REMOVED above) and unused `global_concurrency`, makes `max_tokens`/`context_window_k`/`temperature` optional and `max_concurrent` blank/0 unlimited, sets `timeout_s` default to 300s, and separates Discover Models, Test Connection (unsaved editor config), and Test Capabilities. Codex CLI and Claude Code remain execution backends. Local verification observed on this code (Python 3.12.12, SQLite 3.40.1): default pytest **441 passed in 243.35s** (JUnit `tests=441, skipped=0, failures=0, errors=0`), ruff clean, OpenAPI 141-path snapshot and TS schema in sync, audit coverage `needs_review=0` (90 mutating routes classified), notices `--check` unchanged/in sync, cleanroom audit `pass: true` on full staged tree, frontend vitest 14/14 and Vite build clean; `ci_local.sh` fast tier **`ci_local fast tier: ALL GATES PASSED`** (exit 0, internal pytest `441 passed in 244.93s`, 0 skipped, prod `npm audit` 0 vulnerabilities). Verified R3 external gate results recorded earlier in 16.5 apply only to the shipped R3 zip commit `a1d0f7f...` and do not certify M4-R4. At package build time L4 real Docker, Step 4 Docker smoke, L6 Playwright, Lighthouse, benchmark, and GitHub Actions had NOT yet been observed on M4-R4; L4, Step 4, L6, Lighthouse, and benchmark were subsequently PASSED/completed by external verification on the unmodified zip (see close-out below), while GitHub Actions, live non-fixture model providers, 24h soak, and real field runs remain unobserved (all adapter tests used local mock HTTP servers, not live model providers). The shipped zip's embedded `RELEASE_INFO.json` retains its build-time `observed_verification_note`; this close-out section supersedes its pending-gate status without modifying the tested artifact.


#### M4-R4 external operator close-out (unmodified `Mendicant-M4-R4.zip`, commit `370c72a8dd5c67a8a767e4bb0e02645636d48814`)

External operator verification report received and cross-checked against build records on 2026-12-29 (PRD 1.5.5). Package identity matched exactly: filename `Mendicant-M4-R4.zip`, `package` `Mendicant-M4-R4`, `commit_sha` `370c72a8dd5c67a8a767e4bb0e02645636d48814`, `version` `0.2.0a1`, `built_at_utc` `2026-12-29T22:17:43.872908+00:00` (microsecond-exact match to shipped `RELEASE_INFO.json`), `source` `git-archive(HEAD)`, no `.git`, zip sha256 `5b997947e8df03281ffd8104144602f206dafc26c1bc27f78523dbfd19a8d4df`. `dist/SHA256SUMS.txt` 4/4 `OK`, and all four reported digests match our local build outputs: wheel `c14ed7df57e7cae61c7f30cbd492117fee1362f7f9b12d9cc581c539ea6d4906`, sdist `99f313745c64cf33f2d6897730caaf46d35bc9e8bb0cfe7004b8ebc34617e80f`, `sbom-python.cdx.json` `5be16b0c36f9ffa630b04cd9fcdacd0457fe36bfe15c7df3ed11c434d682258a`, `sbom-web.cdx.json` `3bc2d7f238ca5fde132c0e136769f0ef0a76019303afc5c8c31f73895c26603f`. All gates passed on attempt 1 with no retries and no shipped file modifications.

- **Environment and drift:** Linux 7.0.0-44-generic, Intel i5-8265U @ 1.60GHz (8 logical vCPU), 14.93 GiB RAM; Python 3.14.9, SQLite 3.53.1 (`.venv-m2`), Node v22.22.1, npm 9.2.0; Docker Engine 29.1.3, Compose 2.40.3+ds1-0ubuntu1 (accessed via `sg docker -c`, no sudo needed). Drift vs build sandbox (Python 3.12.12, SQLite 3.40.1, Node v20.20.2) disclosed by operator; expected counts reproduced on the newer stack.
- **Gate 3A (non-Docker):** `441 passed in 336.63s`, exit 0, 0 skipped, 0 failed (matches expected 441/0/0).
- **Supply chain / OpenAPI:** `generate_third_party_notices.py --check` exit 0 (in sync); `cleanroom_audit.py` exit 0 with `"pass": true`; `export_openapi.py --check` exit 0 (141 paths in sync).
- **Gate 3B (L4 real Docker):** `10 passed in 174.86s (0:02:54)`, exit 0, 0 skipped, 0 failed, attempt 1 (warm image cache, no containerd/network transients).
- **Gate 3C (`ci_local.sh` fast tier):** `ci_local fast tier: ALL GATES PASSED`, exit 0; internal pytest `441 passed in 339.53s`, ruff clean, OpenAPI 141-path snapshot and TS schema in sync, Alembic drift clean, vitest 14 passed (5 files), production `npm audit` 0 vulnerabilities. Dev-tree `npm ci` reported 28 vulnerabilities (20 moderate, 8 high), informational only and matching R3's dev-tree count.
- **L6 Playwright:** `12 passed (34.6s)`, exit 0 (0 failed, 0 skipped, 0 flaky; 1 setup + 11 tests across Chromium/Firefox/WebKit). `npm ci` and `npm run build` succeeded (`web/dist` built in 6.45s). `npx playwright install --with-deps` downloaded all 3 browsers, but its sudo/apt step failed on unavailable interactive auth; operator verified directly that chromium 161, firefox 162, and webkit 27 all launched without root (system deps already present), so no sudo escalation was performed.
- **Lighthouse accessibility:** exit 0, wall 46.34s, score **100 on all 7 pages** (`/login`, `/dashboard`, `/tasks`, `/findings`, `/approvals`, `/settings/llm`, `/chat`; threshold >= 90).
- **Step 4 live Docker smoke:** project `m4r4smoke`, port `18787`; `"ok": true`, `"cleanup_performed": true`, 15/15 steps `"ok": true`, exit 0, no credential-shaped fields in output. Re-run with `--keep` confirmed SPA `id="root"` via `curl -fsS http://127.0.0.1:18787/`, followed by `docker compose --project-name m4r4smoke down -v` removing containers and all 3 networks (residue filter empty).
- **FR-NFR-01 benchmark:** exit 0, `completed=true`, `server_shutdown.clean_exit=true` (`sigkilled=false`, `returncode=0`), `total_wall_seconds` 81.405s, cold start 2.906s; **5 PASS / 4 DEVIATION** (same 4 deviation categories as R3 external on similar hardware):

| Target | Target value | Observed (M4-R4 external) | Result |
| --- | --- | --- | --- |
| Cold start to `/api/ready` | < 10 s | 2.906 s | PASS |
| Graph ego 2-hop (limit 2000) | p95 < 150 ms | p95 309.30 ms (p50 181.48 ms) | DEVIATION |
| Global search | p95 < 300 ms | p95 23.05 ms | PASS |
| Asset lineage depth<=8 (Python BFS) | p95 < 200 ms | p95 254.04 ms | DEVIATION |
| `claim_intent` 24-concurrent | p95 < 40 ms, 0 lock/dup errors | p95 845.53 ms (p50 20.79 ms), 0 errors, 480/480 | DEVIATION |
| Short write tx | p95 < 30 ms | p95 10.90 ms | PASS |
| SSE delivery commit-ack to frame | p95 < 500 ms | p95 3.21 ms | PASS |
| >=20 concurrent SSE tabs | non-blocking | 25 clients verified, write p95 196.78 ms | PASS |
| LLM first delta (mock provider) | < 100 ms | mean 237.69 ms, max 248.72 ms (5/5) | DEVIATION |

  Correctness invariants all held: 0 duplicate claims, 0 lock errors, 480/480 claims, 25/25 SSE streams received every event. Operator attributed tail-latency deviations to the 8-logical-CPU i5-8265U / tmpfs sandbox; deviations are documented per PRD policy rather than hidden by exit code.

- **Focused inference regression:** `15 passed in 7.60s`, exit 0, 0 skipped, 0 failed across `tests/test_inference_adapters.py`, `tests/test_inference_api_and_pools.py`, `tests/test_inference_migration_and_ssrf.py`. All tests ran against local mocks only (`httpx.MockTransport` handlers and loopback `127.0.0.1` servers). **Live model providers were NOT called.**
- **Integrity, privilege, and cleanup hygiene:** `find -newer RELEASE_INFO.json` over the tree (excluding `.venv-m2`, `web/node_modules`, `web/dist`) returned nothing; `package-lock.json` unchanged; no shipped source/test/Dockerfile/compose/lockfile modified. No `m2l4*` or `m4r4smoke` containers/networks left, ports 18987/18995/18787 free, no stray server/playwright/lighthouse processes. Pre-existing exited `mend-sb-*` and `mendicant-sbx-*` containers (exited 18+ hours prior) were listed for baseline only and never started/stopped/removed. No sudo used at any point, `/var/run/docker.sock` permissions never modified, `.env` never read, smoke log scanned with 0 secret hits.

**What this close-out establishes and what it does NOT:** The unmodified `Mendicant-M4-R4.zip` deployment package passes all 7 package verification gates externally on Python 3.14.9 / SQLite 3.53.1 / Node 22.22.1, closing the external Docker/L4, Step 4, L6, and Lighthouse verification gap left open at R4 build time. It does **not** close the remaining M4 hard exit gates (GitHub Actions x2 `--full`, full 24h soak, real non-fixture field assessment), and it does **not** establish live non-mock compatibility with OpenAI, Anthropic, Ollama, or external LiteLLM endpoints (mock coverage only).

## 17. Risk register and mitigations

| Risk | Likelihood | Impact | Mitigation (built into design, not just noted) |
| --- | --- | --- | --- |
| SQLite write lock bursts under 24 concurrent workers + traffic ingest + SSE outbox | Medium | High (agent stalls or failed tool records) | Direct WAL chosen by user with strict short-tx discipline enforced in code review and DB session helper: context managers `run_write_tx()`/`run_read_tx()` auto-asserts via watchdog that no `await` of LLM or tool HTTP runs inside open transaction; `busy_timeout=30000` + bounded exponential backoff with jitter on `SQLITE_BUSY` (max 3 retries outside tx); batch traffic ingest and LLM delta events (200ms coalesce); single-process backend guarantee so no multi-host lock surprises. Verified by L2 concurrency gate. |
| Proxy traffic flood fills disk or DB (`app` ingest overload) | Medium | High (engagement data loss or host disk full) | Ingest batches capped (max 200 flows or 16 MiB per POST), proxy client-side disk spool capped at configurable size (default 2 GiB, oldest-drop policy with `dropped_flows` counter reported in UI banner, never silently invisible), body capture cap 25 MiB, configurable body capture allowlist (skip static assets/media by content-type and path extensions by default, store headers + SHA256 + byte count instead), disk-free guard: when `/data` free < 2 GiB, app enters `degraded_storage` state (pauses new worker tool runs, keeps UI/API read-only and approvals available) and alerts in top bar. |
| Local models on V100S Strata produce flaky JSON for planner/goal decomposer or invalid tool calls | High | Medium (planner loops or stalls) | Strict schema prompts + JSON repair parser + one bounded self-repair retry on parse failure, then record planner `failed` cycle without crashing task; planner fingerprint wake suppression prevents infinite loop on unchanged state; per-intent max step cap and max wall-clock TTL force intent to `failed` rather than burning tokens forever; budget circuit breakers; UI shows raw model output in LLM call inspector so user can switch planner to a stronger cloud model while keeping workers local (per-profile role assignment designed for exactly this). |
| Agent bypasses scope via creative bash commands (`bash` network access) in `bridge_egress` | Medium | Critical (unauthorized target traffic, legal/ROE breach) | Honest UI labeling on every screen (no false "hard-contained" claim for `bridge_egress`); `proxy_only` `internal=True` mode offered at task creation and recommended in wizard for strict scope or sensitive engagements; mandatory metadata/LAN control-net denials enforced at proxy and network topology; pre-execution policy gate inspects explicit URLs/IPs in bash commands and blocks obvious out-of-scope targets with audit log, while explicitly documenting that bash filtering is heuristic. ROE checklist in `docs/ENGAGEMENT_GUIDE.md` tells consultant when to choose `proxy_only`. |
| Docker socket compromise via `sandbox-manager` | Low/Medium | Critical (host root via Docker API) | Socket confined to one small sidecar with tiny auditable HTTP surface (~200 lines of route code), strict request schema validation (Pydantic `extra="forbid"`), image allowlist, forbid host binds/privileged/caps escalation/network_mode host, label scoping by random `instance_id`, sidecar never on task networks or `control-net`? It IS on `control-net` to receive `app` calls, so Segmentation enforced by topology (specified in 11.1 and 11.2): `control-net` (`internal: true`, only `app` and `sandbox-manager`) for sidecar API calls, `ingest-net` (`internal: true`, only `app` and `proxy`) for traffic ingest and proxy listener control, and `public-egress-net` for internet egress of `app` and `proxy` only. `proxy` is never attached to `control-net` and `sandbox-manager` is never attached to `ingest-net` or task bridges, so even full compromise of `proxy` yields no network path to `sandbox-manager`. Sidecar also enforces strict Pydantic schemas (`extra='forbid'`), fixed image allowlist, no host binds/privileged/caps escalation/network_mode host, and random `instance_id` label scoping. |
| MITM CA trust failures break tools or cause TLS errors mistaken for target issues | Medium | Medium (false negatives in recon) | Sandbox entrypoint installs CA into OS trust store and sets `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`; Armory tool wrappers for Python/Go/Node tools explicitly pass CA bundle flags/env; UI Traffic health indicator shows TLS handshake failure count vs success count so consultant notices broken interception quickly. |
| Sandboxed XSS via stored XSS payloads in findings/chat/report | Medium | High (session token abuse despite HttpOnly, unauthorized approvals via fetch with CSRF cookie) | CSP strict `script-src 'self'` (no unsafe-inline scripts), `rehype-sanitize` on all Markdown, HTML report escaping, `nosniff` + attachment disposition on raw blobs, CSRF header check means cross-site forms cannot submit JSON actions, session cookie HttpOnly. Tested explicitly in L6. |
| Scope creep turns rebuild into endless rewrite | High | High (schedule slip, nothing usable) | Locked section 2 non-goals enforced: no RBAC, no subscription CLI bridges, no multi-host cluster. Milestone exit gates require working E2E increments (M1 headless engine works before M3 GUI starts full build; backend APIs built contract-first from OpenAPI so frontend work is parallelizable). |
| Clean-room contamination from reading external AGPL or custom-restricted source | Low (if disciplined) | High (license contamination of user's MIT tool) | Do not vendor or copy files; only read READMEs/docs/screenshots for feature concepts; coding agents instructed in `AGENTS.md` and `CONTRIBUTING.md` with explicit prohibition on copying external source text; code review checks file headers and style provenance; MIT-only dependency allowlist check in CI. |
| Upgrade breaks user's engagement DB | Low/Medium | Critical (lost client evidence) | Mandatory pre-migration `VACUUM INTO` snapshot + integrity check before any Alembic migration; released images pinned by digest so rollback to previous tag + pre-migration restore is deterministic and documented; backup/restore E2E tested in CI on every release. |

## 18. v1 Definition of Done, traceability, and sign-off

### 18.1 v1 Definition of Done (release `1.0.0`)
v1 is complete only when all of the following are true simultaneously:
1. **Locked decisions honored:** SQLite is the only database engine (SQLAlchemy `aiosqlite`, WAL). Workers and chat write directly with short transactions and `busy_timeout` (no writer queue actor layer, no Postgres fallback code anywhere). Task fleet + main-agent per-task chat + standalone chat all operate on one unified engine and two anchored SQL graphs.
2. **Runs like a real assessment by default:** default `docker compose up` (via `install.sh`) runs production Compose topology on loopback `127.0.0.1:8787` with sandboxed tool execution in Docker containers, real LLM tool calling against configured OpenAI-compatible/Anthropic endpoints, no fixture-only code path required for any feature (fixture data remains only as an optional clearly labeled demo seed command that creates a visibly tagged demo engagement and never masquerades as live tool output).
3. **All v1 features working E2E:** goal decomposition + persistent planner todolist + multi-worker fleet + dual graphs with anchors + coverage + cross-worker trace + approvals/trusted rules + scope windows/ports + non-blocking SSE chat + MCP (stdio and Streamable HTTP) + custom tools + Armory integration + HTTP MITM traffic capture with per-task attribution and HAR export + one-click finding retests with `cannot_confirm` honesty + 6 report formats with secret redaction + online backups and verified restore.
4. **Safety and security gates pass:** `scripts/ci_local.sh --full` green on GitHub Actions (L1 through L6, including zero-hit canary in `proxy_only`, forged header attribution test, XSS tests, crash non-replay test, Alembic parity, model/migration drift check). No open critical/high findings from dependency audit without documented time-boxed disposition.
5. **Operational docs and supply chain complete:** pinned release images or reproducible source build documented, pre-migration backups automatic, restore tested by following `docs/OPERATIONS.md` literally on a fresh Docker host, clean-room notices and SBOM/cosign artifacts attached to release.
6. **Field proof:** at least one full non-fixture run on an authorized lab target (e.g., HackSmarter box or local equivalent) completed using local model workers (V100S Strata) and/or cloud model profile, capturing real evidence into SQL, exporting a report, and restoring that engagement backup cleanly. Observed metrics (tokens/s, failure counts, retest results) recorded in release notes with honest hedging rather than cherry-picked claims.

### 18.2 Traceability summary (locked user choices -> where specified -> how verified)
- **SQLite direct WAL, no Postgres, no writer queue:** Section 2 (locked decisions), Section 7 (schema and tx rules), Section 11.2 (single process Uvicorn workers=1), Section 14 (SQLite-only migration). Verified by L2 16-writer concurrency gate, dependency audit (no asyncpg/psycopg/pgserver in lockfile), and code review checklist item in PR template ("no await of LLM/tool inside transaction").
- **Per-task Docker sandboxes (resolved from "No preference"):** Section 11.3, 11.4, 11.5. Verified by L4 real Docker E2E tests and out-of-scope canary zero-hit test in `proxy_only`.
- **Python FastAPI backend (resolved from "No preference"):** Section 5.3 module layout, Section 8 API/SSE. Verified by L3 API tests, OpenAPI codegen check, Playwright L6 E2E.
- **Task fleet plus chat (plus standalone chat):** Section 6.1 to 6.6, Section 10 FR-UI-06 to FR-UI-08. Verified by L5 Scenario A and C and L6 chat/task tests.
- **HTTP MITM traffic capture:** Section 6.8/11.4/11.5 proxy and ingest, Section 7 `traffic_interactions` (canonical physical table name in M0) + ingest watermark (M2), Section 10 FR-UI-09. Verified by L4 HTTPS MITM + attribution + HAR export tests.
- **One-click finding retests:** Section 6.9, Section 7 `finding_retests` (idempotency via `client_request_id`), Section 10 FR-UI-07 `RetestModal`. Verified by L5 Scenario B and L6 retest modal flow.
- **Non-blocking refresh-safe chat, honest containment labels, clean-room MIT, loopback default security:** Sections 6.6, 11.4, 12, 14. Verified by L3, L4, L5, L6 suites.

### 18.3 Owner review and approval checklist
M0 owner approval was recorded by selecting **Start Milestone 0 rebuild** with the owner-supplied product reference on 2026-12-27, which applied the PRD defaults below. Items marked `[x]` are locked and implemented in M0; remaining unchecked operational items belong to later milestone gates.
- [x] Name and license: keep **Mendicant** as default product name (UI brand setting can change display name later), **MIT** license, clean-room implementation.
- [x] Language/stack defaults: **Python + FastAPI** backend, **React + TS + Vite + Tailwind + shadcn/ui + `@xyflow/react`** frontend served same-origin on port `8787`, **mitmproxy** embedded library for MITM proxy, **SQLite direct WAL via `aiosqlite` without a writer queue layer**.
- [x] Package consolidation (completed ahead of M0 in `0.1.0b2`): single top-level import package **`mendicant`** in a standard `mendicant/` source directory, zero legacy namespace references, `version.txt` and Alembic files shipped inside `mendicant/` with packaging regression tests passing on Python 3.12 and 3.13.
- [x] Legacy TUI default: removed Textual TUI, `mendicant[tui]` extra idea, and legacy JSON stores from M0 (`0.2.0a1`) with manual offline `scripts/export_legacy_json.py` helper; `--legacy` flag removed completely.
- [x] Single admin auth + loopback default + first-run setup token, English-only UI catalog in v1, deferred non-goals in Section 2 unchanged (defaults locked; loopback bind and English label catalog implemented in M0, auth endpoints land in M1).
- [x] Milestone order M0 -> M1 -> M2 -> M3 -> M4 and hard exit gates accepted (M0 delivered with commit history and test evidence; M1 begins on next owner instruction).

Milestone 0 is complete on `0.2.0a1`. Milestone 1 starts from these specifications and the `0002_platform_core` schema head on owner go-ahead.

### Uncommitted post-M4-R4 review change set: single-active assessments, worker concurrency, scoping, dashboard, and skill library (PRD 1.5.6)

Implemented on baseline commit `a287610` (code-identical to M4-R4 `370c72a`), left uncommitted for owner review per spec. Operator/API specification in `docs/ASSESSMENTS_AND_SKILLS.md` and `CHANGELOG.md` Unreleased section.

- `Engagement` remains the sole assessment model (`/api/tasks*`, `/tasks*` URLs unchanged). Strict single-active admission in `TaskManager` under `self._lock` and inside start/resume write transactions blocks on `starting`, `running`, `pausing`, `stopping` statuses of other non-archived engagements (409 `max_running_tasks_reached` with active assessment details, `max_running_tasks` effective limit 1). `max_running_tasks` setting deprecated in API (returns 1; PUT values other than 1 rejected 400) and removed from System settings UI. Multi-active legacy unit tests updated to single-active semantics (no tests skipped).
- Worker concurrency default 4 (1..16) for new assessments with existing stored values preserved; Alembic migration `0006_assessment_skills` sets `engagements.concurrency` server default to 4 and creates `instructional_skills`. Internal `global_worker_cap` (default 24) excludes paused non-draining engines. Dashboard and task overview report runtime worker allocation (`configured`, `allocated` live loops, `executing` live executing workers, `available_slots`) and never compute elapsed time from draft creation `started_at`.
- Global selector (`AssessmentContext`, localStorage persisted) with `all` (default), `standalone`, and specific assessment modes; context bar distinguishes selected context from running assessment. `task_id` scoping added to `/api/assets` and `/api/dashboard/summary`; membership-only asset scope PATCH added; All-mode write guards and Chat no-auto-create enforced.
- Instructional skill library (Option A) in `instructional_skills` via `/api/skill-library` CRUD/import endpoints. Unreviewed + disabled on create/import, trust limited to `unreviewed`/`reviewed`/`quarantined`, 1 MiB limit, UTF-8 and `yaml.safe_load` validation, credential rejection via `scan`/`redact_text` with redacted 400 error, collision checks against tools/MCP servers/library rows, metadata-only audit logs, and custom tool delegation through shared `create_custom_tool_in_tx`. Instructional skills are not registered in the tool catalog and are not injected into agent prompts in this release (documented limitation).
- Fixed operator quarantine visibility defect: `/api/skills`, `/api/skills/review`, and `/api/skills/document` now pass `include_quarantined=True` to `RealToolRuntime.list_tool_defs` so quarantined and `block_unreviewed_skills`-blocked tools stay visible and reviewable by operators while agent-facing lists remain filtered.
- OpenAPI snapshot regenerated (146 paths) and `web/src/api/schema.d.ts` regenerated.

**Observed local verification on this uncommitted change set (Python 3.12.12, SQLite 3.40.1, Node v20.20.2):**
- Default pytest full run: **450 passed in 259.27s** (0 skipped, 0 failed, 0 errors; JUnit exit 0). `scripts/ci_local.sh` fast tier: **`ci_local fast tier: ALL GATES PASSED`** (exit 0; internal pytest **450 passed in 258.06s** zero skipped; Alembic upgrade head, `check_database_drift` and `alembic check` clean; OpenAPI 146-path snapshot and `schema.d.ts` in sync; ruff all checks passed; license allowlist gate clean; ESLint 0 warnings/errors; TypeScript typecheck clean; vitest **16 passed (16)** across 6 files; production Vite build clean; production `npm audit` **0 vulnerabilities**). Unified inference paths `mendicant/inference/` and `mendicant/llm/pool.py` verified with empty git diff.
- Alembic `0006_assessment_skills`: full upgrade from empty SQLite and upgrade over `0005` pass; `alembic check` and `check_database_drift` both report `No new upgrade operations detected`; `test_alembic_m0_schema.py` head table count updated 45 -> 46.
- Audit coverage (`scripts/audit_coverage_m4.py`): `mutating_routes_total` **96**, audited **83** (66 direct, 4 helper, 13 service), exempt **1**, diagnostic/runtime reload **12**, `needs_review` **0** (`docs/AUDIT_COVERAGE.md` regenerated).
- Supply chain / clean-room: no new runtime dependencies (`PyYAML` already declared); SBOM production components unchanged at 63 Python / 140 web; `generate_third_party_notices.py --check` in sync; `cleanroom_audit.py` `pass: true`.
- Loopback manual live-server verification (`127.0.0.1:18891`, fresh SQLite DB, no `--dev-local-executor`, TLS verification default, server exit code 0 after SIGTERM): migrations head `0006_assessment_skills`, SPA `id="root"` HTTP 200 from rebuilt `web/dist`, two draft assessments created at default concurrency 4, `max_running_tasks` 400 deprecation response and effective GET value 1, skill file upload persisted unreviewed/disabled, secret import rejected with redacted error, scoped asset and dashboard HTTP filters verified. Headless Chromium UI verification against this live server passed 6/6 checks: Dashboard Active assessment empty state with no `N/M` counter; selector persisted across reload and left assessment `draft`; viewing scoped Chat created 0 sessions; All-context Chat showed explicit New chat target selector; skill library Add, View, Edit, Delete all worked in the UI; System settings has no `max_running_tasks` input and shows the execution policy card. Server log scan found 0 occurrences of the test password or test API key.
- Supplemental standalone Playwright and Lighthouse checks (browsers downloaded outside repo into `/tmp`): L6 `--project=chromium` (setup + Chromium project) **10 passed in 20.9s** (exit 0; wizard, 2050-node graph longtask max 54.0 ms vs 200 ms budget, live SSE feed, SSE Last-Event-ID replay, approvals, Markdown XSS in Chat/Findings/report, retest timeline, mobile 390x844 overflow check, smoke); L6 `--project=firefox-smoke` (setup + Firefox smoke) **2 passed in 9.4s** (exit 0). Combined, 11 of 12 L6 test cases passed across two separate local invocations; WebKit smoke was NOT run in this sandbox (WebKit browser and required OS shared libraries unavailable). Lighthouse accessibility locally scored **100 on all 7 pages** (exit 0).
- NOT observed on this uncommitted change set: L4 real Docker (`tests_l4/`), Step 4 Docker deployment smoke on this code, a single full 12-test cross-browser L6 run including WebKit, GitHub Actions, full 24h soak, FR-NFR-01 benchmark on this code, and live non-mock model provider endpoints.
 Alembic head is now `0006_assessment_skills` (5 assertions across 4 test files updated; `test_alembic_m0_schema.py` head table count 45 -> 46). Audit coverage inventory remains `needs_review=0` (96 mutating routes classified, 83 audited, 1 exempt, 12 diagnostic/runtime reload; `docs/AUDIT_COVERAGE.md` regenerated).

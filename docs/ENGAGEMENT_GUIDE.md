# Real Assessment Checklist and Operator Guide

This is a practical operator workflow for running an authorized assessment with
Mendicant (`0.2.0a1`). It assumes the Docker Compose deployment (recommended)
with per-task Docker sandboxes. Only test systems you own or are explicitly
authorized to assess. Read `docs/SECURITY.md` for containment limits first.

## 1. Before touching a target

- [ ] Written authorization / SOW or signed rules-of-engagement (RoE) names the
      exact client, domains, IP ranges/CIDRs, ports, and allowed test types.
- [ ] Confirm explicit exclusions (production payment endpoints, third-party
      SaaS, do-not-touch subnets, physical facilities) and time window (timezone
      and start/end dates).
- [ ] Confirm data handling rules with the client: what findings evidence may
      be stored, screenshot/secret handling, and retention/deletion date.
- [ ] Back up existing Mendicant data before starting a new engagement wave:
      Settings -> Backup/Restore or `POST /api/system/backup`, or a stdlib-only
      `scripts/offline_backup_restore.py backup` snapshot.

## 2. Configure model profiles (Settings -> LLM)

- Add a profile with provider `custom` / OpenAI-compatible protocol pointing to
  your inference endpoint `base_url` (for example a local Strata OpenAI-compatible
  server on your LAN/V100S rig or a cloud provider endpoint). Enter API key (or
  environment-based key reference per profile form); API keys are never echoed
  back in plaintext by the API after creation.
- Click **Test connection**: Mendicant sends a real chat probe and a real
  `get_weather` tool-calling probe and returns green `tool_calling_ok`, latency
  `ms`, `context_window_k`, and `suggested_max_tokens`. If `tool_calling_ok` is
  false, fix model/template tool-call support BEFORE running workers; multi-agent
  workers depend on structured tool calls.
- Tune `max_tokens` and `context_window_k` to the model's real context and VRAM
  budget on your rig (workers and main agent share the pool; watch VRAM and tok/s
  on your local server dashboard).
- Optionally assign role profiles (`main_agent`/planner, `worker`, `retester`)
  and pool priority so heavy planner/retester calls can use a stronger model
  while workers use a faster local model.
- Do not paste API keys into engagement notes or chat prompts.

## 3. Create the engagement / task (Engagements -> New, 4-step wizard)

1. **Basics and objective:** concrete objective (for example, verify external
   perimeter weaknesses of in-scope host range and collect reproducible PoC
   evidence, NOT vague "break everything"). Set company/client name and RoE text.
2. **Scope chips:**
   - Allowed CIDRs / domains / IPs (`allowed_networks`), allowed ports if restricted.
   - Denied targets (`denied_targets`): list explicit exclusions; deny takes
     precedence over allow.
   - Double-check dot-boundary domain entries (you want `example.com` matching
     subdomains; confirm UI summary chips match what you wrote).
3. **Mode and schedule:**
   - Schedule window: set `starts_at` and `ends_at` to cover your authorized
     window. PolicyGate enforces windows: probes outside the window are blocked
     (and a retest run outside its task window will honestly return
     `cannot_confirm` when HTTP probes are policy-blocked).
   - Mode cards: start in **guided** for client work (higher-impact actions pause
     for human approval). Switch to higher-autonomy modes only within client RoE.
4. **Network mode badges:**
   - `proxy_only` (`Network-contained (proxy only)`): use when containment of
     sandbox egress matters and traffic is HTTP(S) through the scoped MITM proxy.
   - `bridge_egress` (default): required for raw SYN scans, but remember its badge
     is honest: `"Policy gate (bash can bypass network scope)"`. Scope enforcement
     on shell/raw-socket commands is PolicyGate-based, not a network firewall.
- Review concurrency and budgets: per-task worker concurrency defaults to 4
  (range 1..16). Active assessment admission is fixed at one; the legacy
  `max_running_tasks` API value reports 1 and non-1 updates are rejected. Internal
  concurrent worker slots remain capped at 24. Set token, cost, and time budgets
  appropriate for local or cloud spend caps.
- Create -> lands on Task Detail. Tasks are created in `draft` status: no planner
  LLM calls happen until you click **Start**.

## 4. Running and supervising the task

- Click **Start assessment** on Task Detail. Start and Resume run the explicit
  execution readiness preflight before goals or model calls are created. Creating
  or opening the assessment, checking passive readiness, opening chat, and sending
  messages do not start execution. Production bash requires a ready sandbox and
  never falls back to host execution.
- Live opens in the central coordinator conversation. Switch participants in the
  left roster, use the collapsible and resizable right activity rail for all or
  selected-agent records, and click activity indicators to inspect redacted
  execution details. Worker directives are recorded before Start, queue while
  paused until Resume, and are consumed once by an eligible live worker at a safe
  checkpoint. Offline workers and retesters return labeled tool-free status
  explanations rather than claiming delivery to a running process. Service
  health, budgets, worker scaling, and sandbox settings are in secondary panels.
  Use **Attack graph** in Live or **Evidence -> Graph & lineage** for the graph views.
- Exploration and Asset graph:
  - Use lineage filter to trace how a finding connects back to intents and goals.
  - Click a node to open the inspector. Intent details link to authorized assets,
    findings, evidence and artifacts, traces, and worker activity. Fact details
    show provenance (`agent_reported` vs tool-verified vs human-verified) and
    recorded timestamps. Raw node diagnostics remain available separately.
  - Loading, failed, empty, filtered-empty, disconnected, paused, and historical
    states are distinct. Use Retry after a request failure; an unavailable graph
    API is not evidence that no graph records exist.
  - Large graphs truncate server-side at 2,000 nodes with a pagination banner.
    Search and Focus lineage filter only the loaded page and cannot retrieve
    omitted nodes. Re-queue is available only for failed or interrupted intents
    in eligible mutable lifecycles; terminal, archived, and historical oversight
    views are read-only.
- Approvals:
  - Review ApprovalCard command preview and argument diff carefully; check target
    against RoE before approving. `A` approves once on low-risk cards; exploit or
    high-risk actions require the confirmation modal.
  - Add **trusted rules** only for tightly scoped command prefixes/targets that
    you would approve repeatedly anyway. Avoid broad `bash` trusted rules.
  - Rejected or expired approvals (default TTL 900s unless changed) block the tool
    call; workers see the denial.
- Emergency stop:
  - Per-task **Emergency stop** stops that task (`task.emergency_stop` audited).
  - Global emergency stop button in the top bar halts running fleet activity
    (`policy.emergency_stop_all` audited). Restarting a crashed server leaves
    tasks `interrupted` and never replays offensive commands automatically.
- Chat (per-task or standalone):
  - Ask main agent for summaries, pivot suggestions, or targeted checks. Chat runs
    do not block the HTTP stream and survive page refresh: SSE reconnects with
    `Last-Event-ID` and replays missed deltas.
  - Sending a second message to the same session while a run is active returns
    HTTP 409 `chat_run_active`; cancel the active run first if you want to change
    direction, or use steering confirm UI where offered.
  - Generic `main_agent` chat is separate from participant oversight threads.
    Retest oversight transcripts never send through generic `main_agent` chat;
    open the linked oversight participant conversation for its read-only Q&A.
    Artifact reads show retrieval success separately from the originating tool's
    success, error, timeout, blocked, rejected, or interrupted outcome.

## 5. Findings, verification, and one-click retests

- Candidate findings vs verified:
  - Findings reported by agents start as candidates (`Finding.status` distinct
    from `retest_status`). Verify via `POST /api/findings/{id}/verify` with method
    `human` or `deterministic` (UI verify control) only after reviewing PoC and
    evidence. Retracted findings stay in history with retraction reason and are
    excluded from active report sections by default.
- Running a one-click retest (Findings page or Task Detail -> Retests tab):
  - Click **Retest**, optionally enter fix/version context (`context_note`) and
    test constraints (`constraints`, e.g., "GET requests only"). Standalone
    findings require explicit scope confirmation target input.
  - Retest runs in an isolated retest session (`RetestManager`) using the
    `retester` role profile (or `main_agent` fallback, or profile override) and
    inherits parent task scope: it CANNOT expand scope beyond the parent scope.
    Original task is not restarted.
  - Verdict contract: retest finishes via `submit_retest_verdict` with
    `still_reproducible`, `fixed`, or `cannot_confirm`, referencing tool evidence
    IDs. Without tool-verified evidence, Mendicant auto-records `cannot_confirm`
    ("no verification evidence produced") rather than inventing success.
  - Badges:
    - `Retest: Fixed` (emerald) -> `retest_status='fixed'`.
    - `Still reproducible` (crimson) -> `retest_status='still_reproducible'`.
    - `Cannot confirm` (amber) -> `retest_status='cannot_confirm'` (target down,
      policy window closed, or insufficient evidence).
  - **Important distinction:** retest updates `retest_status`, NEVER the original
    `Finding.status` (for example `verified` stays `verified`) and never deletes
    original PoC evidence or prior report history. Use the retest timeline and
    manual disposition control (audited `finding.retest_disposition`) if you as
    operator decide a finding's lifecycle status should be changed.
  - Retest start is audited (`finding.retest_started`), completion
    (`finding.retest_completed`), and cancellation (`finding.retest_cancelled`).

## 6. HTTP traffic and replay

- Traffic page lists MITM flows per task with request/response metadata and HAR
  export (HAR export masks sensitive headers).
- Use replay-to-approved-target only for targets permitted by engagement scope:
  replay goes through the scope policy gate (M3 test verifies traffic replay
  scope gate), so an out-of-scope host is rejected rather than sent.

## 7. Exporting and delivering reports (Reports builder)

- Formats: **Markdown, HTML, PDF, JSON, CSV, ZIP**.
- Checkboxes/options:
  - Include or exclude candidate (unverified) findings. If included, candidate
    rows are explicitly labelled `Unverified candidate` in reports. For final
    client deliverables, export verified findings only.
  - `redact_secrets`: enable for client-shareable exports; review exported HTML/
    Markdown manually for bespoke secrets before sending. Disabling redaction
    triggers audit actions `report.export_unredacted` / `report.download_unredacted`.
  - Optional LLM executive summary enhancement: bounded (25s timeout), falls back
    to deterministic SQL-derived narrative if the LLM is busy or times out, and
    uses only included findings. Deterministic template sections always work
    offline with zero LLM calls.
- Format notes: HTML is self-contained, HTML-escaped, with restrictive CSP
  (`default-src 'none'; style-src 'unsafe-inline'; img-src data:`). ZIP bundle
  includes `manifest.sha256` and `evidence.sha256` for client evidence integrity
  verification. CSV cells are guarded against spreadsheet formula injection.
- Retest a fixed finding before re-exporting if a client reports remediation:
  export a delta or retest appendix alongside the original report for audit
  continuity (original PoC and verdict history are retained).

## 8. Closing an engagement

- [ ] Stop or complete all tasks cleanly (Tasks -> Stop / Complete); verify zero
      tasks remain `running` (check `GET /api/tasks`).
- [ ] Export final verified report (redacted as agreed with client) and archive
      unredacted master only if RoE/data-handling permits.
- [ ] Create a final online backup after reports are stored.
- [ ] Perform a restore drill of that backup zip using
      `scripts/offline_backup_restore.py restore` into a scratch directory (see
      `docs/OPERATIONS.md` section 4) and confirm `integrity_check` is `ok`.
- [ ] Confirm sandbox containers for the engagement are stopped/removed (sandbox
      cleanup button or sidecar reconcile; do not manually delete unrelated Docker
      volumes). Preserve named volumes only until backup restore is verified.
- [ ] Apply client-agreed evidence retention schedule and securely delete local
      exports when retention expires.

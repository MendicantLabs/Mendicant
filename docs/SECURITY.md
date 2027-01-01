# Mendicant Threat Model and Security Boundaries (M4)

This document is for operators and security reviewers. Root `SECURITY.md`
contains vulnerability disclosure policy; this file explains what Mendicant
does and does not protect against.

## 1. Assets and trust boundaries

Mendicant is an offensive security orchestration platform. Compromise of its
control plane can expose client targets, credentials, findings, evidence, and
the host Docker daemon. Treat `/data` (SQLite DB, backups, LLM profiles, encrypted
secrets) and `.env` as high-value secrets.

Trust boundaries:
1. **Operator browser <-> FastAPI app (`app` on `127.0.0.1:8787` by default).**
   Session cookie (`mendicant_session`, HttpOnly) plus double-submit CSRF cookie
   and required `X-CSRF-Token` header on mutating methods (enforced by
   `SecurityMiddleware`; verified in Step 4 smoke: POST without CSRF gets 403).
   Passwords hashed with Argon2 (`argon2-cffi`). First-run admin creation requires
   the one-time, expiring `setup_token.txt` from the server data directory.
2. **App <-> LLM providers (local Strata/OpenAI-compatible or cloud APIs).**
   API keys are stored in SQL `llm_profiles` and never returned in plaintext by
   API responses after creation (`redact` / secret masking on serialization).
   `write_audit` and `record_event` run `redact_data` on diffs/payloads; loggers
   avoid logging `Authorization` headers or full prompt bodies at INFO.
3. **App <-> sandbox-manager sidecar <-> Docker daemon.** Only `sandbox-manager`
   mounts the Docker socket; `app` talks to sidecar using internal service tokens
   (`MENDICANT_INTERNAL_TOKEN`, `MENDICANT_SANDBOX_TOKEN`). Sandboxes run as UID
   `10001` (non-root), verified by Step 4 smoke `id -u` check and L4 tests.
   Internal compose networks isolate `proxy`/`sandbox-manager` ports from host
   publishing.
4. **Sandbox <-> MITM proxy <-> target network.** Per-task proxy listener ports
   (`18700..18999`), socket-bound task attribution, proxy scope ACL, metadata and
   internal address denials. Per-install MITM CA private key stored in
   `proxy-data` at `0600`, never mounted into `app` or sandboxes (public cert
   only inside sandboxes via CA bundle), and never included in default DB backups.
5. **MCP servers and custom tools.** External MCP stdio/Streamable HTTP servers
   and Armory binaries execute untrusted code paths; custom tools quarantine and
   trust labels are enforced at ToolGate (quarantined tools blocked at invoke
   time, including alias canonicalization). Tool quarantine is an execution gate,
   not an OS sandbox.

## 2. Authorization, scope, and audit

- **Scope model:** CIDR IPv4/IPv6, dot-boundary domain matching (subdomains match,
  lookalike suffix domains do not), ports, engagement schedule windows
  (`starts_at`/`ends_at`), and `denied_targets` precedence over allow rules.
  Redirect targets are re-checked by policy gate rather than blindly followed.
  Manual redirect handling strips `Authorization`, `Proxy-Authorization`, `Cookie`,
  and `X-API-Key` whenever scheme, host, or effective port changes, in both sandbox
  and explicitly enabled local/custom executor paths. Complete HTTP operations have
  overall deadlines so slow-drip responses cannot remain alive through repeated reads.
- **Policy gate matrix:** combines tool category, scope zone, autonomy mode
  (`guided` vs `auto` family), `auto_approve`, `always_ask_categories` (which
  override `auto_approve` unless covered by trusted rules), and trusted rules.
- **Emergency stops:** global `/api/emergency-stop` (and clear) and per-task
  `/api/tasks/{id}/emergency-stop` are audited (`policy.emergency_stop_all`,
  `policy.stop_cleared`, `task.emergency_stop` in `mendicant/engine/manager.py`).
  Process crash on restart marks running tasks, chat runs, and tool executions
  `interrupted` (with partial assistant text preserved, `partial=true`) and never
  auto-replays offensive side effects; operator must explicitly Resume or
  requeue-as-new.
- **Audit log:** append-oriented `audit_log` table written via `write_audit`
  (redacted `diff_json`, actor, target type/id, remote IP, correlation ID) in
  direct handlers, helpers, or service transactions, or direct `AuditLog` writes
  in engine managers. M4 review (`docs/AUDIT_COVERAGE.md`) verified all 86
  mutating HTTP routes: 77 have verified audit coverage (62 direct handler, 2
  local helper, 13 service transaction), 1 is high-volume internal traffic
  ingestion (`/internal/traffic/ingest`, where flow records and attribution
  anomalies themselves persist in `traffic_interactions`), and 8 are
  non-persisting probes or in-memory reloads individually documented (outbound
  LLM/MCP connection tests are among those probes, so operators wanting strict
  egress accounting should review proxy/provider logs for test probes too).
- **Operator overrides and exports leave traces:** manual retest dispositions
  write `finding.retest_disposition` with reason; unredacted report exports or
  downloads write `report.export_unredacted` / `report.download_unredacted`.

## 3. Honest network-mode containment limits (read before using `bridge_egress`)

Mendicant deliberately labels network containment honestly in UI and API rather
than claiming isolation that `bridge_egress` does not provide:

- **`bridge_egress` (default): NOT network containment.**
  - Gives sandboxes normal Docker NAT egress so raw SYN scans and arbitrary
    binaries work.
  - HTTP tools routed through the MITM proxy are subject to proxy scope ACL.
  - Non-HTTP tools, or `bash` commands using raw sockets / hard-coded IPs, can
    bypass network-layer scope if a tool target string is obfuscated or a shell
    chains commands. The UI/API label states explicitly:
    `"Policy gate (bash can bypass network scope)"`.
  - PolicyGate checks declared tool arguments and safety categories, but a
    policy gate on command strings is not a network firewall. Use `bridge_egress`
    only on engagements where you accept this boundary and/or run on a host with
    external egress firewall rules you control.

- **`proxy_only` (explicit opt-in): network-contained for sandbox egress.**
  - Sandboxes attach to an `internal=True` Docker bridge with no external route.
  - Sandboxes cannot reach the internet directly; permitted HTTP(S) traffic must
    traverse the scoped MITM proxy (`Network-contained (proxy only)` badge).
  - Earlier L4 runs verified zero-hit on an out-of-scope canary from a `proxy_only`
    sandbox and scope ACL blocks on the proxy. The current L4 suite has 12 tests,
    including the M6 tool-readiness and schema-filtering checks. Re-verify all 12
    on your Docker host for the current package; results from older 10-test L4
    suites on other commits do not verify this package.
  - Limits: `proxy_only` still relies on CA trust inside sandbox (HTTPS without
    trusting proxy CA fails closed or requires lab CA bundle installed in
    sandbox), and traffic your proxy policy allows to an in-scope host is still
    outbound traffic that in-scope host must be authorized to receive.

- **`--dev-local-executor` (bare-metal flag): no containment.**
  - Executes tools as local subprocesses on your host directly. Never use it for
    client engagements or on a machine holding production secrets. Never enable
    it in Compose.

## 4. Secrets, redaction, and reports

- API responses never return plaintext LLM or MCP API keys after creation.
- Censys readiness exposes only the references `env:CENSYS_API_ID` and
  `env:CENSYS_API_SECRET` plus configured booleans. Values are resolved only at
  execution time, registered for redaction, and passed in the isolated executor
  environment, never in argv, manifests, readiness responses, persisted arguments,
  logs, artifacts, or reports.
- Backups contain SQLite contents (including stored encrypted or provider
  references) and artifact evidence blobs; protect backup zips like secrets.
  Backups intentionally exclude MITM CA private keys and `.env`.
- HTML report export escapes HTML entities and sets meta CSP
  `default-src 'none'; style-src 'unsafe-inline'; img-src data:`. Markdown UI
  rendering sanitizes HTML via `rehype-sanitize` and blocks `javascript:` URLs
  (verified by unit and Playwright XSS gates). CSV export neutralizes formula
  injection prefixes. ZIP export embeds `manifest.sha256` and `evidence.sha256`.
- `redact_secrets` on report generation masks registered secret patterns and
  configured secrets; even with redaction enabled, review any report before
  external delivery (pattern-based redaction cannot guarantee catching every
  bespoke secret format). Candidate findings included in reports are labelled
  `Unverified candidate` unless you exclude them.

## 5. Known security limitations and non-goals (pre-1.0)

- Single admin user model in v1 (`AdminUser`); multi-tenant RBAC is a non-goal.
- Pattern-based secret redaction is best-effort defense-in-depth, not a DLP guarantee.
- Dev audit-tree advisories in `lighthouse@12.8.2` CLI transitive dependencies
  (20 moderate, 10 high at M3 review time) are isolated to a devDependency used
  only by local a11y gates and never ship in the SPA bundle or app runtime.
  `npm audit --omit=dev` is 0 vulnerabilities and enforced in `ci_local.sh`.
- Python `pip-audit` at M4 review time reported one advisory,
  `CVE-2026-137940` in `pillow==13.0.0` (`ImageMath` divide/modulo SIGFPE on
  crafted mode-I TIFF, no upstream fixed version at review time). Repo source
  never calls `PIL.ImageMath`; Pillow is used through PDF/image dependencies.
  This is documented in `docs/mendicant/pip-audit-ignore.json` with a review-by
  date (`2027-01-31`) and fails CI if unreviewed advisories appear.
- `svglib` (`LGPL-3.0-or-later`, transitive via `xhtml2pdf`) is present in the
  Python runtime closure under the reviewed M0 supply-chain allowlist (unmodified
  library with shipped license text; see `docs/CLEAN_ROOM.md`).
- Sandbox network and proxy enforcement has been verified on real Docker on M2
  R4; M3+ unmodified-package L4 must be confirmed on the release verification run
  before claiming v1 containment sign-off (see PRD 16.4 and 16.5).

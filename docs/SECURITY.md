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
   not an OS sandbox. Subprocess environments (local executor and MCP stdio)
   strip interpreter/loader injection variables (`BASH_ENV`, `ENV`,
   `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `NODE_OPTIONS`, `PERL5LIB`,
   `PERL5OPT`, `RUBYOPT`, `LD_*`, `DYLD_*`) plus app configuration
   (`MENDICANT_*`, `DATABASE_URL`) via a shared blocklist while preserving
   legitimate API-key variables such as `GITHUB_TOKEN`/`OPENAI_API_KEY`. The
   legacy host-execution modules (`agent_host.py`, `custom_mcp.py`) were removed
   in remediation; all tool execution flows through the sandboxed runtime.

## 2. Authorization, scope, and audit

- **Scope model:** CIDR IPv4/IPv6, dot-boundary domain matching (subdomains match,
  lookalike suffix domains do not), ports, engagement schedule windows
  (`starts_at`/`ends_at`), and `denied_targets` precedence over allow rules.
  Redirect targets are re-checked by policy gate rather than blindly followed.
  Manual redirect handling strips `Authorization`, `Proxy-Authorization`, `Cookie`,
  and `X-API-Key` whenever scheme, host, or effective port changes, in both sandbox
  and explicitly enabled local/custom executor paths. Complete HTTP operations have
  overall deadlines so slow-drip responses cannot remain alive through repeated reads.
- **Proxy upstream loopback rules:** Loopback upstream targets are denied by
  default and permitted only when the literal loopback IP itself (not a DNS
  name) is inside engagement scope, subject to `allowed_ports`,
  `denied_targets`, reserved proxy control ports (8791, 8792), and any
  operator-configured `MENDICANT_PROXY_EXTRA_LOOPBACK_DENY_PORTS`. Proxy
  control/management subnets (`control_nets`, including the ingest subnet) and
  cloud metadata/link-local addresses remain blocked on all ports.
- **Policy gate matrix:** combines tool category, scope zone, autonomy mode
  (`guided` vs `auto` family), `auto_approve`, `always_ask_categories` (which
  override `auto_approve` unless covered by trusted rules), and trusted rules.
- **Fail-closed hardening (security review remediation):**
  - Custom `custom__*` tools get scope evaluation on the concrete argument
    tokens AFTER argv template substitution (bare IPs, hostnames, CIDRs, and
    `key=value` forms), not only `https?://` substrings; the executor backstop
    re-checks every target-like token before running.
  - Armory target-list flags (`-iL`, `--input-list`, `-iR`, `-l`/`--list`,
    `-K`/`--config`, and catalog equivalents) never open files on the host:
    `-iR` random targets are blocked by scope and file-based lists require
    approval in every mode. Armory `flags` dicts are folded into the canonical
    argv before policy extraction, so flag-only targets are no longer phantom.
  - Opaque/obfuscated bash (`$(...)`, backticks, `${...}`, inline interpreter
    code such as `python3 -c` / `perl -e` / `node -e`) is never auto-approved
    in `guided`/recon modes and trusted rules cannot waive that approval.
  - When an engagement sets `allowed_ports`, ports parsed from bash/armory
    argv (`-p`, `--port`, `--ports`, positional `nc` ports) must all fall in
    the allow list; malformed or unresolvable ports fail closed.
  - Trusted rules are session-scoped and expirable (Alembic revision
    `0011_session_trusted_rules`); engagement-wide rules use an empty
    `session_id`. Tool-wide shell rules never waive `high_impact` or package
    installs.
  - Workspace file operations (list/download/upload/delete) resolve paths
    inside the engagement root and reject any target that resolves under the
    protected `.artifacts` directory, including symlink indirection; deleting
    a symlink removes the link itself, never its target.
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
  in engine managers. Mutating routes are audited, explicitly exempt (such as
  high-volume internal traffic ingestion at `/internal/traffic/ingest`, where
  flow records themselves persist in `traffic_interactions`), or non-persisting
  probes/reloads. Outbound LLM/MCP connection tests are probes, so operators
  wanting strict egress accounting should also review proxy/provider logs.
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
- Online restore is bomb-resistant: every extracted member's manifest-declared
  size must be a non-negative int that agrees with the zip central directory,
  and per-member plus cumulative uncompressed bounds and an available-disk-space
  check are enforced BEFORE extraction; the extraction copy itself is capped at
  the declared size. Control files (`manifest.json`, `SHA256SUMS`) are read
  through byte caps instead of being loaded whole.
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
- Production npm dependencies are reviewed with `npm audit --omit=dev`; at
  release build time it reported 0 production vulnerabilities.
- Python dependencies are pinned with SHA-256 hashes in `requirements.lock`.
  A known `pillow` advisory (`CVE-2026-137940` in `ImageMath` TIFF handling) is
  tracked upstream; Mendicant source never imports or calls `PIL.ImageMath`,
  and Pillow is reached only through PDF/image rendering dependencies.
- `svglib` (`LGPL-3.0-or-later`, transitive via `xhtml2pdf`) is consumed as an
  unmodified library with its license recorded in
  `docs/mendicant/known-limitations.md`.
- Verify sandbox network and proxy containment on your own Docker host before
  relying on it for an engagement (`docker compose` deployment is the
  supported production mode).

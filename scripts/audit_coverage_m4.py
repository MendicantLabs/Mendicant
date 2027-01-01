#!/usr/bin/env python3
"""Audit log completeness inventory for FastAPI mutating endpoints (M4).

Enumerates mutating routes from the live FastAPI route table (unwrapping lazy
_IncludedRouter wrappers and verifying exact (method, path) parity against the
OpenAPI document), then classifies each route into:
  - audited_direct: write_audit called directly in handler source
  - audited_helper: write_audit reached via same-module helper function call
  - audited_service: verified cross-module engine/manager/runner AuditLog write
    (each mapping's action literal and cited file are checked against source)
  - exempt: internal sidecar traffic ingestion (high-volume machine ingest)
  - diagnostic_or_runtime_reload: documented non-persisting probe / pool reload /
    read-only governance diff (curated by exact (method, path), verified present)
  - needs_review: anything else (expected count 0 after M4 remediations)
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# (METHOD, path) -> (audit action literal, file relative to repo root that writes it)
SERVICE_AUDIT_MAP: dict[tuple[str, str], tuple[str, str]] = {
    ("POST", "/api/findings/{finding_id}/retest"): ("finding.retest_started", "mendicant/retest/runner.py"),
    ("POST", "/api/approvals/{approval_id}/approve"): ("approval.approved", "mendicant/tools/approvals.py"),
    ("POST", "/api/approvals/{approval_id}/reject"): ("approval.rejected", "mendicant/tools/approvals.py"),
    ("POST", "/api/chat/sessions/{session_id}/steering/confirm"): ("steering.applied", "mendicant/engine/steering.py"),
    ("POST", "/api/emergency-stop"): ("policy.emergency_stop_all", "mendicant/engine/manager.py"),
    ("POST", "/api/emergency-stop/clear"): ("policy.stop_cleared", "mendicant/engine/manager.py"),
    ("POST", "/api/tasks/{task_id}/complete"): ("task.complete", "mendicant/engine/engine.py"),
    ("POST", "/api/tasks/{task_id}/emergency-stop"): ("task.emergency_stop", "mendicant/engine/manager.py"),
    ("POST", "/api/tasks/{task_id}/pause"): ("task.pause_begin", "mendicant/engine/manager.py"),
    ("POST", "/api/tasks/{task_id}/resume"): ("task.resume", "mendicant/engine/manager.py"),
    ("POST", "/api/tasks/{task_id}/start"): ("task.start", "mendicant/engine/manager.py"),
    ("POST", "/api/tasks/{task_id}/stop"): ("task.stop", "mendicant/engine/manager.py"),
    ("PUT", "/api/tasks/{task_id}/scope"): ("task.scope_updated", "mendicant/engine/scope_ops.py"),
}

DIAGNOSTIC_OR_RELOAD: dict[tuple[str, str], str] = {
    ("POST", "/api/llm-profiles/test"): "Outbound connection probe with test_llm_connection; no persisted config or engagement rows changed by endpoint.",
    ("POST", "/api/llm-profiles/{profile_id}/test"): "Reads profile via run_read_tx then runs outbound connection test; no DB config mutation.",
    ("POST", "/api/llm-profiles/models"): "Non-persisting outbound model discovery probe via adapter list_models; no DB config or engagement rows changed.",
    ("POST", "/api/llm-profiles/{profile_id}/models"): "Reads profile via run_read_tx for stored credential reuse then runs outbound model discovery; no DB config mutation.",
    ("POST", "/api/llm-profiles/capabilities"): "Non-persisting outbound capability probes via shared adapters; no DB config or engagement rows changed.",
    ("POST", "/api/llm-profiles/{profile_id}/capabilities"): "Reads profile via run_read_tx for stored credential reuse then runs outbound capability probes; no DB config mutation.",
    ("POST", "/api/settings/llm/apply"): "In-memory pool.reload_from_db() from persisted DB rows; does not modify DB configuration.",
    ("POST", "/api/mcp-servers/reload"): "Reloads MCP client connections in memory from persisted DB rows; DB config unchanged.",
    ("POST", "/api/mcp-servers/test"): "Outbound MCP server test via mgr.test_server on supplied candidate config; DB unchanged.",
    ("POST", "/api/mcp-servers/{server_id}/restart"): "Restarts in-memory MCP client process for existing DB row; DB config unchanged.",
    ("POST", "/api/mcp-servers/{server_id}/test"): "Reads server row via run_read_tx and runs outbound test_server probe; DB config unchanged.",
    ("POST", "/api/skills/review"): "Pure read-only diff comparing runtime tool defs against SkillGovernance rows; returns changes without writing.",
    ("POST", "/api/tasks/{task_id}/review-chat"): "Stateless tool-free assistant inference; no persisted configuration, conversation, or engagement rows changed.",
}

EXEMPT_PREFIXES: list[tuple[str, str]] = [
    ("/api/internal/", "Internal service-to-service sidecar endpoints (high-volume machine traffic, not operator actions)."),
    ("/internal/", "Internal proxy traffic ingestion callback (/internal/traffic/ingest); every flow is persisted and attributable in traffic_interactions, and anomalies/attribution failures are tracked in proxy attribution tables."),
]


def _has_write_audit_call(source: str) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "write_audit"
        for node in ast.walk(tree)
    )


def collect_audit_inventory() -> dict[str, Any]:
    from fastapi.routing import APIRoute

    from mendicant.api.app import create_app

    app = create_app()
    api_routes: list[APIRoute] = []
    for entry in app.routes:
        if isinstance(entry, APIRoute):
            api_routes.append(entry)
        elif hasattr(entry, "original_router"):
            api_routes.extend(r for r in entry.original_router.routes if isinstance(r, APIRoute))

    # Precompute same-module local helper names that reach write_audit (depth <= 3).
    module_sources: dict[str, str] = {}
    module_audit_funcs: dict[str, set[str]] = {}
    for route in api_routes:
        mod = route.endpoint.__module__
        if mod in module_sources:
            continue
        mod_file = Path(inspect.getfile(route.endpoint))
        src = mod_file.read_text(encoding="utf-8")
        module_sources[mod] = src
        tree = ast.parse(src)
        audit_fns: set[str] = set()
        # Module-level (non-nested) function defs only; direct closures inside
        # handlers are already covered by is_direct on inspect.getsource(handler).
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                seg = ast.get_source_segment(src, node) or ""
                if "write_audit" in seg:
                    audit_fns.add(node.name)
        for _ in range(2):
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in audit_fns:
                    seg = ast.get_source_segment(src, node) or ""
                    if any(re.search(rf"\b{re.escape(name)}\s*\(", seg) for name in audit_fns):
                        audit_fns.add(node.name)
        module_audit_funcs[mod] = audit_fns

    seen_pairs: set[tuple[str, str]] = set()
    routes_out: list[dict[str, Any]] = []
    for route in api_routes:
        for m in (route.methods or set()):
            if m in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                seen_pairs.add((m, route.path))
        mutating_methods = sorted(m for m in (route.methods or set()) if m in {"POST", "PUT", "PATCH", "DELETE"})
        if not mutating_methods:
            continue
        src = inspect.getsource(route.endpoint)
        mod = route.endpoint.__module__
        audit_fns = module_audit_funcs.get(mod, set())
        called_names = {
            n.func.id for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        calls_local_audit_helper = bool(called_names & audit_fns)
        is_direct = _has_write_audit_call(src)
        entry: dict[str, Any] = {
            "methods": mutating_methods,
            "path": route.path,
            "handler": route.endpoint.__name__,
            "module": mod,
            "status": "needs_review",
            "detail": "",
        }
        primary_method = mutating_methods[0]
        key = (primary_method, route.path)
        exempt_reason = next((why for pfx, why in EXEMPT_PREFIXES if route.path.startswith(pfx)), None)
        if is_direct:
            entry["status"] = "audited_direct"
        elif exempt_reason is not None:
            entry["status"] = "exempt"
            entry["detail"] = exempt_reason
        elif key in SERVICE_AUDIT_MAP:
            action, rel_file = SERVICE_AUDIT_MAP[key]
            file_text = (REPO_ROOT / rel_file).read_text(encoding="utf-8")
            assert f'"{action}"' in file_text, f"service audit literal {action} not found in {rel_file}"
            entry["status"] = "audited_service"
            entry["detail"] = f"Audit row action `{action}` written in `{rel_file}` inside service transaction."
        elif key in DIAGNOSTIC_OR_RELOAD:
            entry["status"] = "diagnostic_or_runtime_reload"
            entry["detail"] = DIAGNOSTIC_OR_RELOAD[key]
        elif calls_local_audit_helper:
            entry["status"] = "audited_helper"
            entry["detail"] = "Calls a module-level helper in this router module that reaches write_audit (AST call-name match)."
        routes_out.append(entry)

    routes_out.sort(key=lambda r: (r["path"], ",".join(r["methods"])))
    spec_pairs = {(m.upper(), p) for p, item in app.openapi()["paths"].items() for m in item if m.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}}
    assert seen_pairs == spec_pairs, f"route enumeration mismatch: missing={spec_pairs - seen_pairs} extra={seen_pairs - spec_pairs}"

    route_keys = {(r["methods"][0], r["path"]) for r in routes_out}
    stale_map = sorted((set(SERVICE_AUDIT_MAP) | set(DIAGNOSTIC_OR_RELOAD)) - route_keys)
    assert not stale_map, f"stale coverage mapping keys: {stale_map}"

    cats = {}
    for r in routes_out:
        cats[r["status"]] = cats.get(r["status"], 0) + 1
    audited_total = cats.get("audited_direct", 0) + cats.get("audited_helper", 0) + cats.get("audited_service", 0)
    counts = {
        "mutating_routes_total": len(routes_out),
        "audited_total_including_service_and_helpers": audited_total,
        **{k: cats.get(k, 0) for k in ("audited_direct", "audited_helper", "audited_service", "exempt", "diagnostic_or_runtime_reload", "needs_review")},
    }
    return {
        "counts": counts,
        "routes": routes_out,
        "non_direct_review_entries": [r for r in routes_out if r["status"] not in ("audited_direct",)],
    }


def render_markdown(inv: dict[str, Any]) -> str:
    c = inv["counts"]
    pct = round(c["audited_total_including_service_and_helpers"] * 100 / max(1, c["mutating_routes_total"]), 1)
    lines = [
        "# Audit Log Completeness Review (Milestone 4)",
        "",
        "Generated by `scripts/audit_coverage_m4.py` from the live FastAPI route table (with OpenAPI",
        "route parity assertion) and handler AST plus verified cross-module service audit citations.",
        "All `write_audit` calls run through `mendicant/api/deps.py` which applies `redact_data` to",
        "`diff_json` before insert; direct service `AuditLog` writers listed below were reviewed.",
        "",
        "## Summary",
        "",
        f"- Mutating routes (POST/PUT/PATCH/DELETE) total: **{c['mutating_routes_total']}**",
        f"- Audited routes (direct + same-module helper + verified service transaction): **{c['audited_total_including_service_and_helpers']}** ({pct}%)",
        f"  - Direct `write_audit` in handler: {c['audited_direct']}",
        f"  - Via same-module helper (module-level helper): {c['audited_helper']}",
        f"  - Inside service/engine/manager transaction (verified literal + file): {c['audited_service']}",
        f"- Exempt internal sidecar/ingest routes: **{c['exempt']}** (machine ingest, documented below)",
        f"- Non-persisting diagnostics / runtime reload / read-only diff routes: **{c['diagnostic_or_runtime_reload']}** (individually documented, not silently ignored)",
        f"- Unclassified `needs_review` routes: **{c['needs_review']}**",
        "",
        "## M4 remediations and corrections made during this review",
        "",
        "- Initial handler-only scan flagged retest start as unaudited. Source review of `mendicant/retest/runner.py` (around `finding.retest_started`) showed retest start ALREADY writes an AuditLog row inside the runner's transaction. A temporary duplicate router audit added during M4 was removed to avoid double-logging one start.",
        "- **Retest cancel was genuinely unaudited:** `cancel_retest` previously wrote no audit row. Added `finding.retest_cancelled` (`target_type='retest'`, actor from session user, remote IP, correlation ID, redacted status diff) following the existing `finding.retest_*` action naming convention.",
        "- Added audits for other genuinely un-audited persisted mutations found by the scan: `intent.requeued_as_new` (inside same transaction), `task.sandbox_ensure`, `task.sandbox_stop` (after sidecar calls, with only safe summary fields in diff), `asset.imported` (summary counts and format only, never uploaded file content), `chat.message_enqueued` (character count and flags only, never prompt text), and `chat.run_cancel_requested`.",
        "- Automatic maintenance backups write `backup.auto_created` with `actor='system:maintenance'`, archive SHA-256, size, and retention keep/prune counts (`mendicant/maintenance.py`).",
        "",
        "## Non-direct routes (helper, service-audited, exemptions, and diagnostics) with disposition",
        "",
        "| Methods | Path | Status | Disposition / evidence |",
        "| --- | --- | --- | --- |",
    ]
    for r in inv["routes"]:
        if r["status"] != "audited_direct":
            detail = r["detail"].replace("|", "\\|")
            lines.append(f"| {', '.join(r['methods'])} | `{r['path']}` | {r['status']} | {detail} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-md", default="")
    p.add_argument("--json-out", default="")
    args = p.parse_args(argv)
    inv = collect_audit_inventory()
    if args.out_md:
        Path(args.out_md).write_text(render_markdown(inv), encoding="utf-8")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(inv, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(inv["counts"], indent=2))
    return 1 if inv["counts"]["needs_review"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

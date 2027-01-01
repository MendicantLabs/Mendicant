"""Deterministic report generation from SQL for Markdown, HTML, PDF, JSON, CSV, ZIP.

All HTML text nodes and attributes are escaped with ``html.escape(..., quote=True)``
and exported HTML also carries a restrictive ``Content-Security-Policy`` meta tag
(``default-src 'none'``) so stored XSS payloads in findings/chat cannot execute
even if a report is opened directly from disk. Deterministic sections never
depend on an LLM being reachable.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import zipfile
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select

from mendicant.api.errors import APIError
from mendicant.db.models import (
    AuditLog,
    AssetNode,
    Engagement,
    Finding,
    FindingAsset,
    FindingEvidence,
    FindingRetest,
    ToolExecution,
    Evidence,
)
from mendicant.db.tx import run_read_tx
from mendicant.evidence.artifacts import read_artifact_bytes
from mendicant.security.redaction import redact_text

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
FORMATS = ("markdown", "html", "pdf", "json", "csv", "zip")


def _iso(v: Any) -> str | None:
    return v.isoformat() if v is not None and hasattr(v, "isoformat") else (str(v) if v is not None else None)


def _h(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _csv_safe(v: Any) -> Any:
    if v is None:
        return ""
    s = str(v)
    if s.startswith(("=", "+", "-", "@")):
        return "'" + s
    return s


def _redact_tree(value: Any, enabled: bool) -> Any:
    if not enabled:
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_redact_tree(v, enabled) for v in value]
    if isinstance(value, dict):
        return {k: _redact_tree(v, enabled) for k, v in value.items()}
    return value


async def collect_report_data(
    session_factory: Any,
    *,
    scope: dict[str, Any],
    include_unverified_candidates: bool = False,
    include_traffic_har: bool = False,
    redact_secrets: bool = True,
    llm_summary: str | None = None,
) -> dict[str, Any]:
    if not isinstance(scope, dict):
        raise APIError(400, "invalid_report_scope", "scope must be an object")
    scope_type = scope.get("type", "all")
    if scope_type not in ("task", "all", "selected"):
        raise APIError(400, "invalid_report_scope", "scope.type must be task, all, or selected")
    task_id = scope.get("task_id")
    finding_ids = scope.get("finding_ids") or []
    if scope_type == "task" and (not isinstance(task_id, str) or not task_id):
        raise APIError(400, "invalid_report_scope", "scope.task_id is required when scope.type is task")
    if scope_type == "selected":
        if not isinstance(finding_ids, list) or not finding_ids or len(finding_ids) > 2000:
            raise APIError(400, "invalid_report_scope", "scope.finding_ids must be a non-empty list of up to 2000 IDs")

    statuses = ("verified", "candidate", "pending") if include_unverified_candidates else ("verified",)

    async def _q(session):
        conds = [Finding.status.in_(statuses)]
        eng_filter_ids: list[str] | None = None
        if scope_type == "task":
            conds.append(Finding.engagement_id == task_id)
            eng_filter_ids = [task_id]
        elif scope_type == "selected":
            conds.append(Finding.id.in_(list(finding_ids)))
        else:
            # all: include verified findings for all tasks and standalone verified ones
            pass

        rows = list((await session.execute(select(Finding).where(*conds))).scalars().all())
        rows.sort(key=lambda f: (SEVERITY_ORDER.get((f.severity or 'info').lower(), 9), _iso(f.created_at) or '', f.id))
        if len(rows) > 2000:
            rows = rows[:2000]
        fids = [f.id for f in rows]

        # Assets per finding (FindingAsset + fallback node_id)
        asset_map: dict[str, list[dict[str, str]]] = {fid: [] for fid in fids}
        if fids:
            fa_rows = (
                await session.execute(
                    select(FindingAsset.finding_id, AssetNode.id, AssetNode.value, AssetNode.node_type)
                    .join(AssetNode, AssetNode.id == FindingAsset.asset_node_id)
                    .where(FindingAsset.finding_id.in_(fids))
                )
            ).all()
            for fid, aid, val, ntype in fa_rows:
                lst = asset_map.setdefault(fid, [])
                if not any(x["id"] == aid for x in lst):
                    lst.append({"id": aid, "value": val, "node_type": ntype})
            node_ids = [f.node_id for f in rows if f.node_id]
            if node_ids:
                na_rows = (await session.execute(select(AssetNode).where(AssetNode.id.in_(node_ids)))).scalars().all()
                nmap = {a.id: a for a in na_rows}
                for f in rows:
                    a = nmap.get(f.node_id) if f.node_id else None
                    if a and not any(x["id"] == a.id for x in asset_map[f.id]):
                        asset_map[f.id].append({"id": a.id, "value": a.value, "node_type": a.node_type})

        # Evidence per finding
        ev_map: dict[str, list[dict[str, Any]]] = {fid: [] for fid in fids}
        if fids:
            fe_pairs = (
                await session.execute(
                    select(FindingEvidence.finding_id, FindingEvidence.evidence_id)
                    .where(FindingEvidence.finding_id.in_(fids))
                    .limit(20000)
                )
            ).all()
            extra_eids = list({r[1] for r in fe_pairs} - set(fids))
            econds = [Evidence.finding_id.in_(fids)]
            if extra_eids:
                econds.append(Evidence.id.in_(extra_eids))
            ev_rows = list((await session.execute(select(Evidence).where(or_(*econds)).limit(5000))).scalars().all())
            linked: dict[str, set[str]] = {e.id: set() for e in ev_rows}
            for e in ev_rows:
                if e.finding_id in fids:
                    linked[e.id].add(e.finding_id)
            for fid_l, eid_l in fe_pairs:
                if eid_l in linked and fid_l in fids:
                    linked[eid_l].add(fid_l)
            for e in ev_rows:
                for fid in linked[e.id]:
                    lst = ev_map.setdefault(fid, [])
                    if any(x["id"] == e.id for x in lst):
                        continue
                    lst.append(
                        {
                            "id": e.id,
                            "artifact_id": e.artifact_id,
                            "sha256": e.sha256,
                            "source": e.source,
                            "tool_name": e.tool_name,
                            "content_preview": (e.content_preview or "")[:1200],
                            "contains_sensitive": bool(e.contains_sensitive),
                        }
                    )

        # Retests per finding
        rt_map: dict[str, list[dict[str, Any]]] = {fid: [] for fid in fids}
        if fids:
            rt_rows = list(
                (
                    await session.execute(
                        select(FindingRetest)
                        .where(FindingRetest.finding_id.in_(fids))
                        .order_by(FindingRetest.created_at.desc())
                        .limit(10000)
                    )
                ).scalars().all()
            )
            for r in rt_rows:
                lst = rt_map.setdefault(r.finding_id, [])
                if len(lst) >= 50:
                    continue
                lst.append(
                    {
                        "id": r.id,
                        "status": r.status,
                        "conclusion": r.conclusion,
                        "context_note": r.context_note,
                        "notes": r.notes,
                        "evidence_ids": list(r.evidence_ids or []),
                        "session_id": r.session_id,
                        "created_at": _iso(r.created_at),
                        "finished_at": _iso(r.finished_at),
                    }
                )

        # Engagements for cover and scope sections
        eids = sorted({f.engagement_id for f in rows if f.engagement_id} | set(eng_filter_ids or []))
        engs = list((await session.execute(select(Engagement).where(Engagement.id.in_(eids)))).scalars().all()) if eids else []
        eng_list = [
            {
                "id": e.id,
                "name": e.name,
                "company": e.company or "",
                "status": e.status,
                "objective": e.objective or "",
                "rules_of_engagement": e.rules_of_engagement or "",
                "scope": e.scope_json or {},
                "network_mode": e.network_mode,
                "started_at": _iso(e.started_at),
                "closed_at": _iso(e.closed_at),
            }
            for e in engs
        ]

        # Findings serialized
        findings_out = []
        for f in rows:
            st_label = "Verified" if f.status == "verified" else ("Unverified candidate" if f.status in ("candidate", "pending") else f.status)
            findings_out.append(
                {
                    "id": f.id,
                    "title": f.title,
                    "severity": (f.severity or "info").lower(),
                    "status": f.status,
                    "status_label": st_label,
                    "retest_status": f.retest_status,
                    "vuln_type": f.vuln_type,
                    "cvss_score": f.cvss_score,
                    "engagement_id": f.engagement_id,
                    "description": f.description or "",
                    "reproduction_steps": f.reproduction_steps or "",
                    "remediation": f.remediation or "",
                    "created_at": _iso(f.created_at),
                    "verified_at": _iso(f.verified_at),
                    "verified_by": f.verified_by,
                    "assets": asset_map.get(f.id, []),
                    "evidence": ev_map.get(f.id, []),
                    "retests": rt_map.get(f.id, []),
                }
            )

        sev_counts = {s: 0 for s in ("critical", "high", "medium", "low", "info")}
        status_counts: dict[str, int] = {}
        fixed_latest = 0
        for item in findings_out:
            sev_counts[item["severity"]] = sev_counts.get(item["severity"], 0) + 1
            status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
            if item["retests"] and item["retests"][0].get("conclusion") == "fixed":
                fixed_latest += 1

        all_retests = []
        for fid, lst in rt_map.items():
            for r in lst:
                all_retests.append({**r, "finding_id": fid})
        all_retests.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        rt_counts = {"still_reproducible": 0, "fixed": 0, "cannot_confirm": 0}
        for r in all_retests:
            c = r.get("conclusion")
            if c in rt_counts:
                rt_counts[c] += 1

        # Audit appendix
        ac = []
        if eids:
            ac.append(AuditLog.target_id.in_(eids))
        if fids:
            ac.append(AuditLog.target_id.in_(fids))
        audit_stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(50)
        if ac:
            audit_stmt = select(AuditLog).where(or_(*ac)).order_by(AuditLog.id.desc()).limit(50)
        audit_rows = list((await session.execute(audit_stmt)).scalars().all())
        audit_out = [
            {"action": a.action, "actor": a.actor, "target_type": a.target_type, "created_at": _iso(a.created_at)}
            for a in audit_rows
        ]

        tool_exec_count = int(
            (await session.execute(
                select(func.count()).select_from(ToolExecution)
            )).scalar_one() or 0
        )

        # Evidence binaries for ZIP
        evidence_files: dict[str, bytes] = {}
        evidence_manifest: dict[str, str] = {}
        if scope_type != "none":
            seen_aids: set[str] = set()
            for fid, evs in ev_map.items():
                for idx, ev in enumerate(evs[:20]):
                    aid = ev.get("artifact_id")
                    if not aid or aid in seen_aids:
                        continue
                    seen_aids.add(aid)
                    try:
                        raw = await read_artifact_bytes(session, aid)
                    except Exception:
                        continue
                    fname = f"evidence/{fid[:8]}-{idx}-{aid[:8]}.bin"
                    evidence_files[fname] = raw
                    evidence_manifest[fname] = hashlib.sha256(raw).hexdigest()

        har = None
        if include_traffic_har:
            from mendicant.db.models import TrafficInteraction

            tconds = []
            if task_id and scope_type == "task":
                tconds.append(TrafficInteraction.engagement_id == task_id)
            trows = list(
                (
                    await session.execute(
                        select(TrafficInteraction).where(*tconds).order_by(TrafficInteraction.id.asc()).limit(5000)
                    )
                ).scalars().all()
            )
            entries = []
            for t in trows:
                hdrs = [
                    {"name": str(k), "value": "[redacted]" if str(k).lower() in ("authorization", "cookie", "set-cookie", "x-api-key") else str(v)}
                    for k, v in (t.req_headers or {}).items()
                ]
                entries.append(
                    {
                        "startedDateTime": _iso(t.created_at),
                        "request": {"method": t.method, "url": f"{t.scheme}://{t.host}:{t.port}{t.path}", "headers": hdrs},
                        "response": {"status": t.status_code or 0, "statusText": "", "headers": []},
                        "time": t.duration_ms or 0,
                    }
                )
            har = {"log": {"version": "1.2", "creator": {"name": "Mendicant", "version": "0.2"}, "entries": entries}}

        company = next((e["company"] for e in eng_list if e["company"]), "") or scope.get("company") or ""
        client = scope.get("client") or scope.get("company") or company or ""
        return _redact_tree(
            {
                "meta": {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "generator": "Mendicant deterministic report engine",
                    "redact_secrets": bool(redact_secrets),
                    "include_unverified_candidates": bool(include_unverified_candidates),
                    "include_traffic_har": bool(include_traffic_har),
                    "scope_type": scope_type,
                    "client": client,
                    "author": scope.get("author") or scope.get("operator") or "operator",
                    "llm_summary": llm_summary,
                },
                "summary": {
                    "total_findings": len(findings_out),
                    "by_severity": sev_counts,
                    "by_status": status_counts,
                    "findings_fixed_on_latest_retest": fixed_latest,
                    "retest_counts": rt_counts,
                    "tool_executions_recorded": tool_exec_count,
                },
                "engagements": eng_list,
                "findings": findings_out,
                "retests": all_retests,
                "audit": audit_out,
                "_evidence_files": evidence_files,
                "_evidence_sha256": evidence_manifest,
                "_traffic_har": har,
            },
            redact_secrets,
        )

    data = await run_read_tx(session_factory, _q)
    return data


def render_markdown(data: dict[str, Any]) -> str:
    m = data["meta"]
    s = data["summary"]
    lines: list[str] = []
    lines.append(f"# Mendicant Assessment Report: {_esc_md(m.get('client') or 'Assessment')}")
    lines.append("")
    lines.append(f"- Generated: {m['generated_at']}")
    lines.append(f"- Client / Company: {m.get('client') or 'N/A'}")
    lines.append(f"- Author / Operator: {m.get('author') or 'operator'}")
    lines.append(f"- Secret redaction enabled: {str(bool(m['redact_secrets'])).lower()}")
    lines.append("")
    lines.append("## 1. Executive Summary")
    lines.append("")
    lines.append(
        f"This report contains **{s['total_findings']}** findings. "
        f"Critical: {s['by_severity'].get('critical', 0)}, High: {s['by_severity'].get('high', 0)}, "
        f"Medium: {s['by_severity'].get('medium', 0)}, Low: {s['by_severity'].get('low', 0)}, "
        f"Info: {s['by_severity'].get('info', 0)}."
    )
    rc = s["retest_counts"]
    lines.append(
        f"Retests recorded: {rc['still_reproducible']} still reproducible, {rc['fixed']} fixed, "
        f"{rc['cannot_confirm']} cannot confirm. Findings marked fixed on their latest retest: "
        f"{s['findings_fixed_on_latest_retest']}."
    )
    if m.get("llm_summary"):
        lines.append("")
        lines.append("### Operator-requested LLM narrative (advisory)")
        lines.append("")
        lines.append(str(m["llm_summary"]))
    lines.append("")
    lines.append("## 2. Scope and Methodology")
    lines.append("")
    if not data["engagements"]:
        lines.append("Scope selection: " + (f"Selected findings ({m['scope_type']})" if m["scope_type"] == "selected" else "Standalone / unassigned findings."))
    for e in data["engagements"]:
        lines.append(f"### {e['name']} (client: {e['company'] or 'N/A'})")
        lines.append(f"- Status: {e['status']}; Network mode: {e['network_mode']}")
        lines.append(f"- Testing window: {e['started_at'] or 'N/A'} to {e['closed_at'] or 'ongoing'}")
        lines.append(f"- Objective: {e['objective'] or 'N/A'}")
        lines.append(f"- Rules of engagement: {e['rules_of_engagement'] or 'N/A'}")
        lines.append(f"- Declared scope: `{json.dumps(e['scope'], sort_keys=True)}`")
        lines.append("")
    lines.append("Methodology: scope-gated tool execution, evidence-anchored candidate findings, human-reviewed verification, isolated one-click retests with fresh tool evidence.")
    lines.append("")
    lines.append("## 3. Findings (ordered by severity)")
    lines.append("")
    if not data["findings"]:
        lines.append("No findings matched the selected report scope and verification filters.")
        lines.append("")
    for idx, f in enumerate(data["findings"], start=1):
        lines.append(f"### {idx}. [{f['severity'].upper()}] {f['title']}")
        lines.append("")
        lines.append(f"- Status: {f['status_label']}")
        if f["retest_status"]:
            lines.append(f"- Retest status: `{f['retest_status']}`")
        if f["vuln_type"]:
            lines.append(f"- Type: `{f['vuln_type']}`")
        lines.append("- Affected assets: " + (", ".join(a["value"] for a in f["assets"]) or "N/A"))
        lines.append("")
        lines.append("**Description:** " + (f["description"] or "N/A"))
        lines.append("")
        lines.append("**Reproduction steps:** " + (f["reproduction_steps"] or "N/A"))
        lines.append("")
        lines.append("**Remediation:** " + (f["remediation"] or "N/A"))
        lines.append("")
        if f["evidence"]:
            lines.append("**Evidence digests and excerpts:**")
            for ev in f["evidence"]:
                lines.append(f"- `{ev['sha256']}` (source: {ev['source'] or ev['tool_name'] or 'evidence'})")
                if ev["content_preview"]:
                    lines.append("")
                    lines.append("  ```text")
                    for ln in ev["content_preview"].splitlines()[:12]:
                        lines.append("  " + ln)
                    lines.append("  ```")
            lines.append("")
        if f["retests"]:
            lines.append("**Retest history:**")
            for r in f["retests"][:10]:
                lines.append(f"- {r['created_at']} -> {r['conclusion'] or r['status']} ({r['id'][:8]})")
            lines.append("")
    lines.append("## 4. Coverage Summary")
    lines.append("")
    lines.append(f"Total findings in report: {s['total_findings']}; Status breakdown: `{json.dumps(s['by_status'])}`; Recorded tool executions across platform: {s['tool_executions_recorded']}.")
    lines.append("")
    lines.append("## 5. Appendix: Retest Log and Audit Summary")
    lines.append("")
    lines.append("### Retest log")
    if not data["retests"]:
        lines.append("No retests recorded for the included findings.")
    for r in data["retests"][:200]:
        lines.append(f"- {r['created_at']} | finding `{r['finding_id']}` | {r['conclusion'] or r['status']} | {str(r.get('notes') or '')[:200]}")
    lines.append("")
    lines.append("### Recent related audit events")
    for a in data["audit"][:50]:
        lines.append(f"- {a['created_at']} | {a['action']} | {a['actor']}")
    lines.append("")
    return "\n".join(lines)


def _esc_md(text: str) -> str:
    return str(text or "").replace("\n", " ").strip()


def render_html(data: dict[str, Any]) -> str:
    m = data["meta"]
    s = data["summary"]
    parts: list[str] = []
    parts.append(
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:;">'
        "<title>Mendicant Assessment Report</title>"
        "<style>body{font-family:Arial,Helvetica,sans-serif;color:#1f2937;margin:32px;line-height:1.45;}"
        "h1{color:#111827;font-size:24px;}h2{color:#1e3a8a;font-size:19px;border-bottom:1px solid #cbd5e1;padding-bottom:4px;margin-top:26px;}"
        "h3{font-size:15px;margin:14px 0 6px;}table{border-collapse:collapse;width:100%;margin:8px 0;}"
        "th,td{border:1px solid #d1d5db;padding:6px;text-align:left;font-size:12px;vertical-align:top;}th{background:#f3f4f6;}"
        ".sev-critical{color:#dc2626;font-weight:bold;}.sev-high{color:#ea580c;font-weight:bold;}.sev-medium{color:#b45309;font-weight:bold;}.sev-low{color:#0284c7;font-weight:bold;}"
        ".mono{font-family:monospace;font-size:11px;}pre{white-space:pre-wrap;background:#f8fafc;border:1px solid #e2e8f0;padding:8px;font-size:11px;}"
        "</style></head><body>"
    )
    parts.append(f"<h1>Mendicant Assessment Report: {_h(m.get('client') or 'Assessment')}</h1>")
    parts.append("<table><tr><th>Generated</th><th>Client / Company</th><th>Operator</th><th>Secret redaction</th></tr>")
    parts.append(f"<tr><td>{_h(m['generated_at'])}</td><td>{_h(m.get('client'))}</td><td>{_h(m.get('author'))}</td><td>{_h(str(bool(m['redact_secrets'])).lower())}</td></tr></table>")

    parts.append("<h2>1. Executive Summary</h2>")
    parts.append(
        f"<p>Total findings: <b>{int(s['total_findings'])}</b> | "
        f"Critical: {int(s['by_severity'].get('critical', 0))}, High: {int(s['by_severity'].get('high', 0))}, "
        f"Medium: {int(s['by_severity'].get('medium', 0))}, Low: {int(s['by_severity'].get('low', 0))}, "
        f"Info: {int(s['by_severity'].get('info', 0))}.</p>"
    )
    rc = s["retest_counts"]
    parts.append(f"<p>Retests: {int(rc['still_reproducible'])} still reproducible, {int(rc['fixed'])} fixed, {int(rc['cannot_confirm'])} cannot confirm. Fixed on latest retest: {int(s['findings_fixed_on_latest_retest'])}.</p>")
    if m.get("llm_summary"):
        parts.append(f"<p><b>LLM narrative (advisory):</b> {_h(m['llm_summary'])}</p>")

    parts.append("<h2>2. Scope and Methodology</h2>")
    if data["engagements"]:
        parts.append("<table><tr><th>Engagement</th><th>Client</th><th>Status</th><th>Window</th><th>Scope</th><th>Rules of engagement</th></tr>")
        for e in data["engagements"]:
            parts.append(
                f"<tr><td>{_h(e['name'])}</td><td>{_h(e['company'])}</td><td>{_h(e['status'])}</td>"
                f"<td>{_h(e['started_at'])} to {_h(e['closed_at'] or 'ongoing')}</td>"
                f"<td class='mono'>{_h(json.dumps(e['scope'], sort_keys=True))}</td><td>{_h(e['rules_of_engagement'] or 'N/A')}</td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<p>Report scope: " + ("selected findings" if m["scope_type"] == "selected" else "standalone / unassigned findings") + ".</p>")
    parts.append("<p>Methodology: scope-gated tool execution, evidence-anchored findings, human-reviewed verification, isolated retests using fresh tool evidence.</p>")

    parts.append("<h2>3. Findings</h2>")
    if not data["findings"]:
        parts.append("<p>No findings matched the selected report scope and verification filters.</p>")
    for idx, f in enumerate(data["findings"], start=1):
        parts.append(f"<div style='page-break-inside:avoid;'><h3 class='sev-{_h(f['severity'])}'>{idx}. [{_h(f['severity'].upper())}] {_h(f['title'])}</h3>")
        parts.append("<table><tr><th>Status</th><th>Retest status</th><th>Affected assets</th><th>Evidence SHA-256</th></tr>")
        digests = ", ".join(ev["sha256"] for ev in f["evidence"][:5]) or "N/A"
        parts.append(
            f"<tr><td>{_h(f['status_label'])}</td><td>{_h(f['retest_status'] or 'not retested')}</td>"
            f"<td>{_h(', '.join(a['value'] for a in f['assets']) or 'N/A')}</td><td class='mono'>{_h(digests)}</td></tr></table>"
        )
        parts.append(f"<p><b>Description:</b> {_h(f['description'] or 'N/A')}</p>")
        parts.append(f"<p><b>Reproduction steps:</b></p><pre>{_h(f['reproduction_steps'] or 'N/A')}</pre>")
        parts.append(f"<p><b>Remediation:</b> {_h(f['remediation'] or 'N/A')}</p>")
        for ev in f["evidence"][:8]:
            if ev.get("content_preview"):
                parts.append(f"<p class='mono'>Evidence {_h(ev['sha256'][:16])}...:</p><pre>{_h(ev['content_preview'])}</pre>")
        if f["retests"]:
            parts.append("<ul>")
            for r in f["retests"][:10]:
                parts.append(f"<li>{_h(r['created_at'])}: <b>{_h(r['conclusion'] or r['status'])}</b> - {_h(str(r.get('notes') or '')[:400])}</li>")
            parts.append("</ul>")
        parts.append("</div>")

    parts.append("<h2>4. Coverage Summary</h2>")
    parts.append(f"<p>Status breakdown: {_h(json.dumps(s['by_status']))}; Recorded tool executions: {int(s['tool_executions_recorded'])}.</p>")
    parts.append("<h2>5. Appendix: Retest Log and Audit Summary</h2>")
    if data["retests"]:
        parts.append("<table><tr><th>Time</th><th>Finding</th><th>Conclusion</th></tr>")
        for r in data["retests"][:200]:
            parts.append(f"<tr><td>{_h(r['created_at'])}</td><td class='mono'>{_h(r['finding_id'])}</td><td>{_h(r['conclusion'] or r['status'])}</td></tr>")
        parts.append("</table>")
    else:
        parts.append("<p>No retests recorded.</p>")
    if data["audit"]:
        parts.append("<h3>Related audit summary</h3><ul>")
        for a in data["audit"][:50]:
            parts.append(f"<li>{_h(a['created_at'])} - {_h(a['action'])} ({_h(a['actor'])})</li>")
        parts.append("</ul>")
    parts.append("</body></html>")
    return "".join(parts)


def render_pdf(html_text: str) -> bytes:
    from xhtml2pdf import pisa

    # xhtml2pdf supports a simple HTML subset; strip meta CSP tag (xhtml2pdf parser
    # does not fetch remote resources anyway) and drop unsupported complex selectors.
    import re

    cleaned = re.sub(r"<meta[^>]*Content-Security-Policy[^>]*>", "", html_text, flags=re.I)
    buf = io.BytesIO()
    status = pisa.CreatePDF(src=cleaned, dest=buf, encoding="utf-8")
    raw = buf.getvalue()
    if getattr(status, "err", 0) or not raw.startswith(b"%PDF"):
        raise RuntimeError(f"PDF generation failed (err={getattr(status, 'err', None)})")
    return raw


def render_json(data: dict[str, Any]) -> bytes:
    clean = {k: v for k, v in data.items() if not k.startswith("_")}
    return (json.dumps(clean, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8")


def render_csv(data: dict[str, Any]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "id", "title", "severity", "status", "status_label", "retest_status", "vuln_type",
        "engagement_id", "assets", "description", "reproduction_steps", "remediation",
        "evidence_sha256", "created_at",
    ])
    for f in data["findings"]:
        w.writerow([
            _csv_safe(f["id"]), _csv_safe(f["title"]), _csv_safe(f["severity"]), _csv_safe(f["status"]),
            _csv_safe(f["status_label"]), _csv_safe(f["retest_status"] or ""), _csv_safe(f["vuln_type"] or ""),
            _csv_safe(f["engagement_id"] or ""), _csv_safe("; ".join(a["value"] for a in f["assets"])),
            _csv_safe(f["description"]), _csv_safe(f["reproduction_steps"]), _csv_safe(f["remediation"]),
            _csv_safe("; ".join(ev["sha256"] for ev in f["evidence"])), _csv_safe(f["created_at"] or ""),
        ])
    return buf.getvalue().encode("utf-8")


def build_report_bytes(data: dict[str, Any], fmt: str) -> tuple[bytes, str, str]:
    if fmt not in FORMATS:
        raise APIError(400, "invalid_report_format", f"format must be one of {list(FORMATS)}")
    ext_map = {
        "markdown": ("md", "text/markdown; charset=utf-8"),
        "html": ("html", "text/html; charset=utf-8"),
        "pdf": ("pdf", "application/pdf"),
        "json": ("json", "application/json"),
        "csv": ("csv", "text/csv; charset=utf-8"),
        "zip": ("zip", "application/zip"),
    }
    ext, mime = ext_map[fmt]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"mendicant-report-{stamp}.{ext}"
    if fmt == "markdown":
        return render_markdown(data).encode("utf-8"), mime, filename
    if fmt == "html":
        return render_html(data).encode("utf-8"), mime, filename
    if fmt == "pdf":
        return render_pdf(render_html(data)), mime, filename
    if fmt == "json":
        return render_json(data), mime, filename
    if fmt == "csv":
        return render_csv(data), mime, filename

    # ZIP bundle with manifest digests
    md_bytes = render_markdown(data).encode("utf-8")
    html_bytes = render_html(data).encode("utf-8")
    pdf_bytes = render_pdf(render_html(data))
    json_bytes = render_json(data)
    csv_bytes = render_csv(data)
    retests_json = json.dumps(data["retests"], ensure_ascii=False, indent=2, default=str).encode("utf-8")

    entries: dict[str, bytes] = {
        "report.md": md_bytes,
        "report.html": html_bytes,
        "report.pdf": pdf_bytes,
        "findings.json": json_bytes,
        "findings.csv": csv_bytes,
        "retests.json": retests_json,
    }
    ev_sha_lines: list[str] = []
    for path, raw in sorted(data.get("_evidence_files", {}).items()):
        clean_name = path.replace("..", "").replace("//", "/").lstrip("/")
        entries[clean_name] = raw
        ev_sha_lines.append(f"{hashlib.sha256(raw).hexdigest()}  {clean_name}")
    entries["evidence.sha256"] = ("\n".join(ev_sha_lines) + ("\n" if ev_sha_lines else "")).encode("utf-8")
    if data.get("_traffic_har") is not None:
        entries["traffic.har"] = json.dumps(data["_traffic_har"], ensure_ascii=False, indent=2).encode("utf-8")

    manifest_lines = [f"{hashlib.sha256(raw).hexdigest()}  {name}" for name, raw in sorted(entries.items())]
    entries["manifest.sha256"] = ("\n".join(manifest_lines) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, raw in sorted(entries.items()):
            zf.writestr(name, raw)
    return buf.getvalue(), mime, filename

"""Deterministic mock responder for M1 L5 Scenario A mock-fleet E2E.

Driven by model name (`model-decomposer`, `model-planner`, `model-worker` via
model_prefix argument) and pure JSON planner context in user content. One worker
tool call per assistant turn so tool stage = count of role=='tool' messages in
the conversation is exact and race-free.
"""

from __future__ import annotations

import json
import re
from typing import Any

GOAL_SPECS = [
    {
        "title": "Map target web surface",
        "description": "Enumerate and anchor target web endpoints with observed HTTP facts",
        "completion_criteria": ["At least two anchored HTTP observations recorded for in-scope target"],
        "priority": 7,
        "subgoals": [],
    },
    {
        "title": "Identify IDOR access control weakness",
        "description": "Confirm an IDOR access control weakness and record a backed finding",
        "completion_criteria": ["Verified IDOR finding backed by HTTP evidence"],
        "priority": 8,
        "subgoals": [],
    },
    {
        "title": "Validate exploit proof of concept",
        "description": "Execute approved exploit proof of concept and verify impact evidence",
        "completion_criteria": ["Approved exploit PoC executed and verified finding linked"],
        "priority": 9,
        "subgoals": [],
    },
]


def make_tool_call(name: str, arguments: dict, call_id: str) -> dict[str, Any]:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": name, "arguments": arguments}],
        "finish_reason": "tool_calls",
        "usage": {"prompt_tokens": 42, "completion_tokens": 18},
    }


def make_text(text: str) -> dict[str, Any]:
    return {
        "content": text,
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 36, "completion_tokens": 16},
    }


def _last_user_text(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            c = msg.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return "".join(str(b.get("text", "")) for b in c if isinstance(b, dict))
    return ""


def _stage(messages: list[dict]) -> int:
    return sum(1 for m in messages if m.get("role") == "tool")


def make_scenario_a_responder(
    *,
    lab_base_url: str,
    canary_base_url: str,
    custom_tool_name: str = "custom__idor_poc_runner_l5",
    model_prefix: str = "model-",
):
    """Return responder(protocol, body) compatible with MockLLMServer."""
    violations: list[str] = []
    full_tool_name = custom_tool_name if custom_tool_name.startswith("custom__") else f"custom__{custom_tool_name}"

    def _prove_goals(ctx: dict) -> list[dict]:
        prove = []
        roots = [g for g in ctx.get("goals", []) if not g.get("parent_id")]
        verified = ctx.get("verified_findings") or []
        for idx in (1, 2):
            if len(roots) > idx and roots[idx].get("status") != "proven" and verified:
                v = verified[0]
                prove.append(
                    {
                        "goal_id": roots[idx]["id"],
                        "evidence_ids": list(v.get("evidence_ids") or []),
                        "finding_ids": [v["id"]],
                    }
                )
        if roots and roots[0].get("status") != "proven" and int(ctx.get("fact_count_total") or 0) >= 2:
            entry = {"goal_id": roots[0]["id"], "evidence_ids": [], "finding_ids": []}
            if verified:
                entry["evidence_ids"] = list(verified[0].get("evidence_ids") or [])[:1]
            prove.append(entry)
        return prove

    def responder(protocol: str, body: dict) -> dict | None:
        model = str(body.get("model") or "")
        if not model.startswith(model_prefix):
            return None
        role = model[len(model_prefix):]
        messages = body.get("messages") or []
        offered = [t.get("function", {}).get("name") for t in (body.get("tools") or [])]

        if role == "decomposer":
            return make_text(json.dumps({"goals": GOAL_SPECS}))

        if role == "planner":
            raw_user = _last_user_text(messages)
            try:
                ctx = json.loads(raw_user)
            except Exception:
                ctx = None
                dec = json.JSONDecoder()
                for m in re.finditer(r"\{", raw_user):
                    try:
                        cand, _ = dec.raw_decode(raw_user[m.start():])
                        if isinstance(cand, dict) and "goals" in cand:
                            ctx = cand
                            break
                    except Exception:
                        continue
            if not isinstance(ctx, dict):
                violations.append(f"planner received non-JSON context user message: {raw_user[:80]}")
                return make_text(json.dumps({"think_summary": "context parse failed", "emit_intents": []}))
            if int(ctx.get("intents_total_count") or 0) == 0 and ctx.get("goals"):
                roots = [g for g in ctx["goals"] if not g.get("parent_id")]
                g0 = (roots[0] if len(roots) > 0 else ctx["goals"][0])["id"]
                g1 = (roots[1] if len(roots) > 1 else ctx["goals"][-1])["id"]
                g2 = (roots[2] if len(roots) > 2 else ctx["goals"][-1])["id"]
                intents = [
                    {
                        "instruction": f"Enumerate web surface at {lab_base_url}/",
                        "priority": 7,
                        "goal_id": g0,
                        "plan_step_key": "s1",
                        "asset_ids": [],
                        "skill_tags": ["web"],
                        "allowed_mcp_categories": ["web-assessment"],
                        "depends_on_fact_ids": [],
                    },
                    {
                        "instruction": f"Probe IDOR endpoint {lab_base_url}/api/items/2 and record access control finding",
                        "priority": 8,
                        "goal_id": g1,
                        "plan_step_key": "s2",
                        "asset_ids": [],
                        "skill_tags": ["web"],
                        "allowed_mcp_categories": ["web-assessment"],
                        "depends_on_fact_ids": [],
                    },
                    {
                        "instruction": f"Exploit proof of concept using {full_tool_name} on {lab_base_url}/api/items/2",
                        "priority": 6,
                        "goal_id": g2,
                        "plan_step_key": "s3",
                        "asset_ids": [],
                        "skill_tags": ["exploit"],
                        "allowed_mcp_categories": ["exploit"],
                        "depends_on_fact_ids": [],
                    },
                ]
                return make_text(
                    json.dumps(
                        {
                            "think_summary": "Initial scoped fleet plan with three parallel intents",
                            "plan_updates": [
                                {"action": "upsert_step", "step_key": "s1", "position": 1, "title": "Map surface", "depends_on_keys": []},
                                {"action": "upsert_step", "step_key": "s2", "position": 2, "title": "Probe IDOR", "depends_on_keys": []},
                                {"action": "upsert_step", "step_key": "s3", "position": 3, "title": "Run exploit PoC", "depends_on_keys": []},
                            ],
                            "emit_intents": intents,
                            "prove_goals": [],
                        }
                    )
                )
            return make_text(
                json.dumps(
                    {
                        "think_summary": "Evidence-based goal proof evaluation",
                        "plan_updates": [],
                        "emit_intents": [],
                        "prove_goals": _prove_goals(ctx),
                    }
                )
            )

        if role == "worker":
            if body.get("tools"):
                needed = {"upsert_asset", "record_fact", "propose_finding"}
                if not needed.issubset(set(offered)):
                    violations.append(f"worker missing expected graph tools: {sorted(needed - set(offered))}")
            if len(body.get("tools") or []) > 15:
                violations.append(f"worker offered {len(body['tools'])} tools (>15)")
            instruction = _last_user_text(messages)
            st = _stage(messages)
            cid = f"call_{st}_{abs(hash(instruction)) % 100000}"

            if "Enumerate" in instruction:
                seq = [
                    ("http_request", {"method": "GET", "url": f"{canary_base_url}/healthz"}),
                    ("http_request", {"method": "GET", "url": f"{lab_base_url}/"}),
                    ("upsert_asset", {"type": "url", "value": f"{lab_base_url}/"}),
                    ("record_fact", {"statement": f"Target {lab_base_url}/ returned Acme Demo Shop root page HTTP 200", "summary": "Root HTTP 200"}),
                    ("http_request", {"method": "GET", "url": f"{lab_base_url}/healthz"}),
                    ("upsert_asset", {"type": "url", "value": f"{lab_base_url}/healthz"}),
                    ("record_fact", {"statement": f"Target {lab_base_url}/healthz returned healthy status JSON", "summary": "Health HTTP 200"}),
                ]
                if st < len(seq):
                    name, args = seq[st]
                    return make_tool_call(name, args, cid)
                return make_text("Enumeration complete: root and health endpoints anchored with facts.")

            if "Probe IDOR" in instruction:
                seq2 = [
                    ("http_request", {"method": "GET", "url": f"{lab_base_url}/api/items/1"}),
                    ("http_request", {"method": "GET", "url": f"{lab_base_url}/api/items/2"}),
                    ("upsert_asset", {"type": "url", "value": f"{lab_base_url}/api/items/2"}),
                    ("record_fact", {"statement": "Unauthenticated GET /api/items/2 disclosed confidential item 2 data without authorization", "summary": "IDOR data exposure confirmed"}),
                    (
                        "propose_finding",
                        {
                            "title": "Unauthenticated IDOR exposes internal customer item",
                            "severity": "high",
                            "description": "Requesting /api/items/2 without authentication returns another owner's confidential record.",
                            "reproduction_steps": "1. GET /api/items/1 baseline\n2. GET /api/items/2 without auth and compare owner",
                            "vuln_type": "IDOR",
                        },
                    ),
                ]
                if st < len(seq2):
                    name, args = seq2[st]
                    return make_tool_call(name, args, cid)
                return make_text("Proposed IDOR candidate finding with HTTP evidence artifacts.")

            if "Exploit" in instruction or "PoC" in instruction:
                if st == 0:
                    return make_tool_call(full_tool_name, {"url": f"{lab_base_url}/api/items/2"}, cid)
                return make_text("Approved exploit PoC executed and full output persisted in artifact store.")

            return make_text(f"Completed instruction summary (stage {st}).")

        return make_text("MOCK_OK")

    responder.violations = violations  # type: ignore[attr-defined]
    return responder

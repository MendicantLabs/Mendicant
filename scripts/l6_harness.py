#!/usr/bin/env python3
"""L6 Playwright local server harness (no Docker required).

Starts:
- MockLLMServer on 127.0.0.1 (handles connection probes, XSS chat prompts, and
  retest tool loops including submit_retest_verdict).
- VulnerableLab on 127.0.0.1 with a JSON control file watcher for patch toggles.
- Real ``mendicant serve --dev-local-executor`` subprocess with a fresh SQLite DB.

Writes state.json into --work-dir for Playwright tests and runs until SIGTERM.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tests.lab.serve_harness import RunningServeProcess  # noqa: E402
from tests.lab.vuln_lab import LAB_FLAG, VulnerableLab  # noqa: E402
from tests.support.mock_openai_server import MockLLMServer  # noqa: E402

XSS_ASSISTANT = (
    'Model output with payload: <img src=x onerror="window.__xss=1"> '
    "and link [click](javascript:alert(1)) plus <script>window.__xss=2</script>.\n\n"
    "Safe closing paragraph."
)


def make_responder(lab_base_url: str):
    def responder(protocol: str, body: dict) -> dict:
        messages = body.get("messages") or []
        tools = body.get("tools") or []
        tool_names = {
            ((t.get("function") or {}) if isinstance(t, dict) else {}).get("name")
            or (t.get("name") if isinstance(t, dict) else "")
            for t in tools
        }

        user_texts: list[str] = []
        for m in messages:
            if m.get("role") == "user":
                c = m.get("content")
                if isinstance(c, str):
                    user_texts.append(c)
                elif isinstance(c, list):
                    user_texts.extend(str(b.get("text", "")) for b in c if isinstance(b, dict))
        last_user = user_texts[-1] if user_texts else ""

        # LLM profile connection test probes.
        if "Reply with the single word" in last_user:
            return {"content": "OK", "finish_reason": "stop"}
        if "Use the get_weather tool" in last_user:
            return {
                "tool_calls": [{"id": "call_weather_1", "name": "get_weather", "arguments": {"city": "Paris"}}],
                "finish_reason": "tool_calls",
            }

        # Retest loop detection via submit_retest_verdict schema presence.
        if "submit_retest_verdict" in tool_names:
            call_names: dict[str, str] = {}
            for m in messages:
                if m.get("role") == "assistant":
                    for tc in m.get("tool_calls") or []:
                        call_names[tc.get("id")] = (tc.get("function") or {}).get("name")
            http_msgs: list[str] = []
            for m in messages:
                if m.get("role") == "tool":
                    nm = call_names.get(m.get("tool_call_id"), "")
                    if nm == "submit_retest_verdict":
                        return {"content": "Retest verdict recorded.", "finish_reason": "stop"}
                    if nm in ("http_request", "http__request"):
                        http_msgs.append(str(m.get("content") or ""))
            if not http_msgs:
                m_url = re.search(r"https?://127\.0\.0\.1:\d+/api/items/2", last_user)
                url = m_url.group(0) if m_url else f"{lab_base_url}/api/items/2"
                return {
                    "tool_calls": [{"id": "rt_http_1", "name": "http_request", "arguments": {"url": url, "method": "GET"}}],
                    "finish_reason": "tool_calls",
                }
            obs = http_msgs[-1]
            m_id = re.search(r"\[tool_execution_id=([^\]]+)\]", obs)
            cited = [m_id.group(1)] if m_id else []
            if "HTTP/200" in obs and LAB_FLAG in obs:
                concl = "still_reproducible"
            elif "HTTP/403" in obs:
                concl = "fixed"
            else:
                concl = "cannot_confirm"
            return {
                "tool_calls": [
                    {
                        "id": "rt_verdict_1",
                        "name": "submit_retest_verdict",
                        "arguments": {
                            "conclusion": concl,
                            "reasoning": f"L6 mock compared fresh response evidence: {concl}",
                            "evidence_step_ids": cited,
                        },
                    }
                ],
                "finish_reason": "tool_calls",
            }

        # Chat turns.
        if "xss" in last_user.lower():
            return {"content": XSS_ASSISTANT, "finish_reason": "stop"}
        return {"content": "Mock assistant reply: scope gate active and session healthy.", "finish_reason": "stop"}

    return responder


async def main_async(work_dir: Path, port: int) -> None:
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    control_path = work_dir / "lab_control.json"
    control_path.write_text(json.dumps({"patched": False}), encoding="utf-8")

    mock = MockLLMServer()
    lab = VulnerableLab(host="127.0.0.1").start()
    mock.responder = make_responder(lab.base_url)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    stop_watcher = threading.Event()

    def watch_lab() -> None:
        last_patched = False
        while not stop_watcher.is_set():
            try:
                data = json.loads(control_path.read_text(encoding="utf-8"))
                p = bool(data.get("patched", False))
                if p != last_patched:
                    lab.set_patched(p)
                    last_patched = p
            except Exception:
                pass
            time.sleep(0.2)

    wthread = threading.Thread(target=watch_lab, daemon=True)
    wthread.start()

    srv = RunningServeProcess(work_dir / "app.db", port, dev_local_executor=True)
    try:
        await srv.start(timeout_s=60.0)
        token_path = srv.token_file_path()
        for _ in range(200):
            if token_path.exists():
                break
            found = list(work_dir.rglob("setup_token.txt"))
            if found:
                token_path = found[0]
                break
            await asyncio.sleep(0.05)
        if not token_path.exists():
            raise RuntimeError("setup token file not found after server ready")
        state = {
            "base_url": srv.base_url,
            "db_file": str(srv.db_file),
            "token_file": str(token_path),
            "work_dir": str(work_dir),
            "lab_base_url": lab.base_url,
            "mock_base_url": mock.base_url,
            "pid": os.getpid(),
        }
        (work_dir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
        print(f"L6_HARNESS_READY {srv.base_url}", flush=True)
        await stop_event.wait()
    finally:
        stop_watcher.set()
        await srv.stop()
        lab.stop()
        mock.stop()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--work-dir", default=os.environ.get("L6_WORK_DIR", "/tmp/mendicant-l6"))
    p.add_argument("--port", type=int, default=int(os.environ.get("L6_PORT", "18987")))
    args = p.parse_args()
    asyncio.run(main_async(Path(args.work_dir).resolve(), args.port))


if __name__ == "__main__":
    main()

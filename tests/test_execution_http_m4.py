"""Phase 4 task-proxy HTTP and target outcome regression tests."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from mendicant.db.models import ToolExecution, TrafficInteraction
from mendicant.db.tx import run_read_tx
from mendicant.llm.types import ToolInvocation
from mendicant.proxy.service import MendicantMitmAddon
from mendicant.tools.gate import ToolGate
from tests.test_execution_readiness_m4 import _sandbox, _task

pytestmark = pytest.mark.asyncio


def _response(status: int = 200, body: bytes = b"ok", headers: dict | None = None, **extra) -> dict:
    return {
        "status_code": status,
        "reason": "fixture",
        "headers": headers or {},
        "body_b64": base64.b64encode(body).decode("ascii"),
        "truncated": False,
        "duration_ms": 2.0,
        **extra,
    }


def _allow_policy():
    class _Policy:
        async def evaluate(self, **_kwargs):
            return SimpleNamespace(
                allowed=True,
                requires_approval=False,
                reason="ok",
                safety_class="active_recon",
                category="http",
                targets=[],
                blocked_by_scope=False,
                status="allowed",
            )

    return _Policy()


def _context(task_id: str, scope_check):
    return SimpleNamespace(
        engagement_id=task_id,
        intent_id=None,
        scope=SimpleNamespace(allows=scope_check),
        mode="auto",
        revision=4,
        block_unreviewed_skills=False,
    )


async def _setup(session_factory, tmp_path, task_id: str, mode: str):
    await _task(session_factory, task_id, mode=mode, status="running")
    runtime, orch, sidecar, proxy = _sandbox(session_factory, tmp_path)
    await orch.ensure_task_sandbox(task_id)
    return runtime, orch, sidecar, proxy


@pytest.mark.parametrize("mode", ["bridge_egress", "proxy_only"])
async def test_http_redirect_uses_only_task_proxy_and_masks_headers(session_factory, tmp_path, monkeypatch, mode):
    task_id = f"http-{mode}"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, mode)

    def _behavior(*, call):
        url = call["payload"]["url"]
        if url.endswith("/start"):
            return _response(302, headers={"Location": "/final"})
        return _response(200, b"fixture-final", {"Set-Cookie": "response-secret", "X-Test": "safe"})

    proxy.http_behavior = _behavior

    class _NoDirectClient:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("sandbox HTTP must not use direct app egress")

    monkeypatch.setattr("mendicant.tools.runtime.httpx.AsyncClient", _NoDirectClient)
    result = await runtime.execute(
        "http_request",
        {"url": "http://127.0.0.1:8080/start", "headers": {"Authorization": "request-secret"}},
        engagement_id=task_id,
        scope_check=lambda url: url.startswith("http://127.0.0.1:8080/"),
    )
    assert result.exit_status == "success" and "fixture-final" in result.output
    assert [call["task_id"] for call in proxy.http_calls] == [task_id, task_id]
    assert [call["payload"]["url"] for call in proxy.http_calls] == [
        "http://127.0.0.1:8080/start", "http://127.0.0.1:8080/final"
    ]
    traffic = result.metadata["traffic"]
    assert len(traffic) == 2
    assert traffic[0]["req_headers"]["Authorization"] == "<redacted>"
    assert proxy.http_calls[1]["payload"]["headers"]["Authorization"] == "request-secret"
    assert traffic[-1]["res_headers"]["Set-Cookie"] == "<redacted>"
    assert "request-secret" not in result.output and "response-secret" not in result.output


async def test_redirect_denial_has_safe_scope_diagnostics(session_factory, tmp_path):
    task_id = "http-redirect-denied"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, "proxy_only")
    proxy.http_behavior = lambda *, call: _response(302, headers={"Location": "http://127.0.0.2:8080/next"})
    result = await runtime.execute(
        "http_request",
        {"url": "http://127.0.0.1:8080/start"},
        engagement_id=task_id,
        scope_check=lambda url: url.startswith("http://127.0.0.1:8080/"),
    )
    assert result.exit_status == "blocked" and result.metadata["scope_blocked"] is True
    assert len(proxy.http_calls) == 1
    diagnostic = result.metadata["diagnostics"]
    assert diagnostic["denial_layer"] == "scope_policy"
    assert diagnostic["reason"] == "redirect_out_of_scope"
    assert diagnostic["host"] == "127.0.0.2" and diagnostic["port"] == 8080
    assert diagnostic["redirect_hop"] == 1 and diagnostic["policy_revision"] == 1
    assert diagnostic["proxy_scope_snapshot_version"] == 1
    assert result.metadata["traffic_recorded_by_proxy"] is True


async def test_timeout_and_proxy_denial_persist_without_duplicate_toolgate_traffic(session_factory, tmp_path):
    task_id = "http-outcomes"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, "bridge_egress")
    proxy.http_behavior = lambda *, call: {"timed_out": True, "duration_ms": 3.0, "listener": {}}
    gate = ToolGate(session_factory, runtime=runtime, policy_gate=_allow_policy())
    context = _context(task_id, lambda _url: True)
    timeout = await gate.invoke(
        ToolInvocation(id="timeout", name="http_request", arguments={"url": "http://127.0.0.1/slow"}),
        context=context,
    )
    assert timeout.is_error and timeout.metadata["exit_status"] == "timeout"
    assert timeout.metadata["timed_out"] is True and timeout.metadata["exit_code"] is None

    proxy.http_behavior = lambda *, call: _response(
        403,
        b"denied",
        {"X-Mendicant-Proxy-Blocked": "out_of_scope"},
        proxy_denial={
            "code": "out_of_scope",
            "reason": "proxy ACL denied fixture",
            "host": "127.0.0.1",
            "port": 80,
            "scope_snapshot_version": 1,
        },
        listener={"last_block": {"code": "out_of_scope", "reason": "proxy ACL denied fixture", "host": "127.0.0.1", "port": 80}},
    )
    blocked = await gate.invoke(
        ToolInvocation(id="blocked", name="http_request", arguments={"url": "http://127.0.0.1/denied"}),
        context=context,
    )
    assert blocked.is_error and blocked.metadata["exit_status"] == "blocked"
    diagnostic = blocked.metadata["diagnostics"]
    assert diagnostic["denial_layer"] == "recording_proxy"
    assert diagnostic["reason"] == "proxy ACL denied fixture"
    assert diagnostic["proxy_scope_snapshot_version"] == 1
    assert diagnostic["last_block"]["code"] == "out_of_scope"

    async def _rows(session):
        executions = list((await session.execute(select(ToolExecution).order_by(ToolExecution.created_at))).scalars())
        traffic_count = await session.scalar(select(func.count()).select_from(TrafficInteraction))
        return executions, traffic_count

    executions, traffic_count = await run_read_tx(session_factory, _rows)
    assert traffic_count == 0, "ToolGate must not duplicate proxy-attributed interactions"
    assert [row.exit_status for row in executions] == ["timeout", "blocked"]
    assert executions[0].timed_out is True and executions[0].exit_code is None
    assert executions[1].diagnostics_json["denial_layer"] == "recording_proxy"


async def test_cross_origin_redirect_strips_origin_bound_credentials(session_factory, tmp_path):
    task_id = "http-cross-origin-credentials"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, "proxy_only")
    proxy.http_behavior = lambda *, call: (
        _response(302, headers={"Location": "http://127.0.0.2:8080/final"})
        if call["payload"]["url"].endswith("/start")
        else _response(200, b"cross-origin-ok")
    )
    original_headers = {
        "Authorization": "fixture-authorization",
        "Cookie": "fixture-cookie",
        "Proxy-Authorization": "fixture-proxy-authorization",
        "X-Api-Key": "fixture-api-key",
        "X-Trace": "safe-trace",
    }
    result = await runtime.execute(
        "http_request",
        {"url": "http://127.0.0.1:8080/start", "headers": original_headers},
        engagement_id=task_id,
        scope_check=lambda _url: True,
    )
    assert result.exit_status == "success"
    assert proxy.http_calls[0]["payload"]["headers"] == original_headers
    assert proxy.http_calls[1]["payload"]["headers"] == {"X-Trace": "safe-trace"}
    assert result.metadata["traffic"][1]["req_headers"] == {"X-Trace": "safe-trace"}


async def test_redirect_denial_does_not_duplicate_proxy_traffic_in_toolgate(session_factory, tmp_path):
    task_id = "http-redirect-denial-toolgate"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, "bridge_egress")
    proxy.http_behavior = lambda *, call: _response(302, headers={"Location": "http://127.0.0.2/next"})
    gate = ToolGate(session_factory, runtime=runtime, policy_gate=_allow_policy())
    result = await gate.invoke(
        ToolInvocation(id="redirect-blocked", name="http_request", arguments={"url": "http://127.0.0.1/start"}),
        context=_context(task_id, lambda url: url.startswith("http://127.0.0.1/")),
    )
    assert result.metadata["exit_status"] == "blocked"
    assert len(proxy.http_calls) == 1

    async def _traffic_count(session):
        return await session.scalar(select(func.count()).select_from(TrafficInteraction))

    assert await run_read_tx(session_factory, _traffic_count) == 0


async def test_local_redirect_strips_origin_bound_credentials(session_factory, monkeypatch):
    from mendicant.tools.runtime import RealToolRuntime

    class _Executor:
        async def which(self, _binary):
            return True

    calls = []

    class _Response:
        def __init__(self, status, headers):
            self.status_code = status
            self.headers = headers
            self.reason_phrase = "fixture"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def aiter_bytes(self):
            yield b"local-cross-origin-ok"

        async def aclose(self):
            return None

    class _Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, _method, url, *, headers, **_kwargs):
            calls.append({"url": url, "headers": dict(headers)})
            return _Response(
                302 if url.endswith("/start") else 200,
                {"location": "http://127.0.0.2:8080/final"} if url.endswith("/start") else {},
            )

    monkeypatch.setattr("mendicant.tools.runtime.httpx.AsyncClient", _Client)
    runtime = RealToolRuntime(session_factory, executor=_Executor())
    result = await runtime.execute(
        "http_request",
        {
            "url": "http://127.0.0.1:8080/start",
            "headers": {
                "Authorization": "fixture-authorization",
                "Cookie": "fixture-cookie",
                "Proxy-Authorization": "fixture-proxy-authorization",
                "X-Api-Key": "fixture-api-key",
                "X-Trace": "safe-trace",
            },
        },
        scope_check=lambda _url: True,
    )
    assert result.exit_status == "success"
    assert calls[1]["headers"] == {"X-Trace": "safe-trace"}


async def test_local_slow_drip_hits_overall_deadline(session_factory, monkeypatch):
    from mendicant.tools.runtime import RealToolRuntime

    class _Executor:
        async def which(self, _binary):
            return True

    class _SlowDripResponse:
        status_code = 200
        reason_phrase = "OK"
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def aiter_bytes(self):
            while True:
                await asyncio.sleep(0.005)
                yield b"chunk"

        async def aclose(self):
            return None

    class _SlowDripClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return _SlowDripResponse()

    real_wait_for = asyncio.wait_for
    deadlines = []

    async def _short_test_deadline(awaitable, *, timeout):
        deadlines.append(timeout)
        return await real_wait_for(awaitable, timeout=0.03)

    monkeypatch.setattr("mendicant.tools.runtime.httpx.AsyncClient", _SlowDripClient)
    monkeypatch.setattr("mendicant.tools.runtime.asyncio.wait_for", _short_test_deadline)
    runtime = RealToolRuntime(session_factory, executor=_Executor())
    result = await runtime.execute(
        "http_request", {"url": "http://127.0.0.1/slow", "timeout_s": 1.0}, scope_check=lambda _url: True
    )
    assert result.exit_status == "timeout" and result.timed_out is True
    assert result.exit_code is None and result.metadata["timeout_layer"] == "target_http"
    assert deadlines == [1.0]


async def test_origin_403_is_not_a_scope_denial(session_factory, tmp_path):
    task_id = "http-origin-403"
    runtime, _orch, _sidecar, proxy = await _setup(session_factory, tmp_path, task_id, "proxy_only")
    proxy.http_behavior = lambda *, call: _response(403, b"origin denied", {"X-Mendicant-Proxy-Blocked": "spoofed"})
    result = await runtime.execute(
        "http_request", {"url": "http://127.0.0.1/private"}, engagement_id=task_id, scope_check=lambda _url: True
    )
    # The proxy service strips the reserved origin header before returning evidence.
    # A fake response without structured proxy_denial is always an ordinary origin response.
    assert result.exit_status == "success"
    assert result.metadata["status_code"] == 403 and not result.metadata.get("scope_blocked")


async def test_reserved_proxy_header_cannot_spoof_or_suppress_evidence():
    recorded = []

    class _Spool:
        def prepare_item(self, item, req_raw, res_raw):
            return {**item, "req_raw": req_raw, "res_raw": res_raw}

        def record_prepared(self, item):
            recorded.append(item)

    listener = SimpleNamespace(task_id="task-a", engagement_id="task-a", stats={"captured": 0})
    runtime = SimpleNamespace(listener_for_sockname=lambda _sock: listener, spool=_Spool())
    addon = MendicantMitmAddon(runtime)
    response = SimpleNamespace(
        headers={"X-Mendicant-Proxy-Blocked": "spoofed", "X-Origin": "kept"},
        content=b"origin-body",
        status_code=403,
        timestamp_end=2.0,
    )
    request = SimpleNamespace(
        headers={},
        content=b"request-body",
        method="GET",
        scheme="http",
        host="127.0.0.1",
        port=80,
        path="/",
        pretty_url="http://127.0.0.1/",
        timestamp_start=1.0,
    )
    flow = SimpleNamespace(
        metadata={},
        request=request,
        response=response,
        client_conn=SimpleNamespace(sockname=("127.0.0.1", 18700)),
    )
    addon.response(flow)
    assert "X-Mendicant-Proxy-Blocked" not in response.headers
    assert len(recorded) == 1 and listener.stats["captured"] == 1
    assert recorded[0]["res_raw"] == b"origin-body"
    assert recorded[0]["res_headers"] == {"X-Origin": "kept"}


async def test_disabled_production_http_never_opens_direct_host_client(session_factory, monkeypatch):
    from mendicant.tools.runtime import RealToolRuntime

    class _NoDirectClient:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("disabled production attempted direct HTTP")

    monkeypatch.setattr("mendicant.tools.runtime.httpx.AsyncClient", _NoDirectClient)
    runtime = RealToolRuntime(session_factory)
    result = await runtime.execute("http_request", {"url": "http://127.0.0.1/"}, engagement_id=None)
    assert result.exit_status == "error"
    assert result.metadata["executor_disabled"] is True


async def test_proxy_timeout_result_is_distinct_from_control_errors():
    from mendicant.proxy.client import ProxyControlClient

    client = object.__new__(ProxyControlClient)
    calls = []

    async def _request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"timed_out": True, "duration_ms": 31.0}

    client._request = _request
    result = await client.execute_http("task-a", {"url": "http://127.0.0.1/"}, timeout_s=31.0)
    assert result["timed_out"] is True
    assert calls[0][2]["timeout"] == 46.0


async def test_target_slow_drip_hits_overall_deadline(monkeypatch):
    import httpx

    from mendicant.proxy.service import ProxyRuntime

    listener = SimpleNamespace(
        bind_ip="127.0.0.1",
        port=18700,
        last_block=None,
        scope_snapshot_version=1,
        summary=lambda: {"task_id": "task-a"},
    )
    service = object.__new__(ProxyRuntime)
    service.listeners = {"task-a": listener}
    service.ensure_ca = lambda: ("/fixture/public-ca.pem", None)

    class _SlowDripResponse:
        status_code = 200
        reason_phrase = "OK"
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def aiter_bytes(self):
            while True:
                # Every chunk arrives inside the per-read timeout. Only the
                # overall operation deadline can terminate this response.
                await asyncio.sleep(0.005)
                yield b"chunk"

    class _SlowDripClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def stream(self, *_args, **_kwargs):
            return _SlowDripResponse()

    real_wait_for = asyncio.wait_for
    deadlines = []

    async def _short_test_deadline(awaitable, *, timeout):
        deadlines.append(timeout)
        return await real_wait_for(awaitable, timeout=0.03)

    monkeypatch.setattr(httpx, "AsyncClient", _SlowDripClient)
    monkeypatch.setattr("mendicant.proxy.service.asyncio.wait_for", _short_test_deadline)
    result = await service.execute_http(
        "task-a", {"url": "http://127.0.0.1/slow", "timeout_s": 1.0}
    )
    assert result["timed_out"] is True
    assert deadlines == [1.0]


async def test_control_client_slow_drip_hits_separate_overall_deadline(monkeypatch):
    from mendicant.proxy.client import ProxyControlClient, ProxyControlUnavailableError

    client = object.__new__(ProxyControlClient)

    async def _slow_control_response(*_args, **_kwargs):
        while True:
            await asyncio.sleep(0.005)

    client._request = _slow_control_response
    real_wait_for = asyncio.wait_for
    deadlines = []

    async def _short_test_deadline(awaitable, *, timeout):
        deadlines.append(timeout)
        return await real_wait_for(awaitable, timeout=0.03)

    monkeypatch.setattr("mendicant.proxy.client.asyncio.wait_for", _short_test_deadline)
    with pytest.raises(ProxyControlUnavailableError, match="overall_timeout"):
        await client.execute_http("task-a", {"url": "http://127.0.0.1/"}, timeout_s=31.0)
    assert deadlines == [46.0]

"""Async HTTP client for the ``sandbox-manager`` sidecar (app-side).

Bearer token comes from ``MENDICANT_SANDBOX_TOKEN`` and is never logged or
included in exception strings.
"""

from __future__ import annotations

from typing import Any

import httpx


class SandboxSidecarError(RuntimeError):
    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(f"sandbox sidecar error {status_code}: {code} ({detail})")
        self.status_code = status_code
        self.code = code
        self.detail = detail


class SandboxUnavailableError(RuntimeError):
    pass


class SandboxSidecarClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 120.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s
        self._external_http = http_client is not None
        self._http = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s, connect=10.0),
            headers={"Authorization": f"Bearer {token}"},
        )
        if http_client is not None:
            # Caller owns transport (tests use ASGITransport / MockTransport).
            self._http.headers.setdefault("Authorization", f"Bearer {token}")

    async def aclose(self) -> None:
        if not self._external_http:
            await self._http.aclose()

    def _url(self, path: str) -> str:
        if self._external_http and str(self._http.base_url):
            return path
        return f"{self.base_url}{path}"

    async def _request(self, method: str, path: str, *, json_body: Any = None, timeout: float | None = None, params: dict | None = None) -> Any:
        url = self._url(path)
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            resp = await self._http.request(
                method,
                url,
                json=json_body,
                params=params,
                timeout=timeout or self.timeout_s,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise SandboxUnavailableError(f"sandbox-manager unreachable ({type(exc).__name__})") from exc
        if resp.status_code < 200 or resp.status_code >= 300:
            code = f"http_{resp.status_code}"
            detail = "sandbox-manager returned an error"
            try:
                data = resp.json()
                if isinstance(data, dict):
                    code = str(data.get("code") or data.get("detail") or code)[:120]
                    detail = str(data.get("detail") or "")[:300]
            except ValueError:
                pass
            raise SandboxSidecarError(resp.status_code, code, detail)
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    async def create_sandbox(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/sandboxes", json_body=payload, timeout=240.0)

    async def exec_argv(
        self,
        task_id: str,
        argv: list[str],
        *,
        cwd: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout_s: float = 120.0,
        max_output_bytes: int = 4 * 1024 * 1024,
        instance_id: str | None = None,
        exec_request_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "argv": list(argv),
            "cwd": cwd,
            "env": env or {},
            "timeout_s": timeout_s,
            "max_output_bytes": max_output_bytes,
        }
        if instance_id is not None:
            body["instance_id"] = instance_id
        if exec_request_id is not None:
            body["exec_request_id"] = exec_request_id
        return await self._request(
            "POST",
            f"/v1/sandboxes/{task_id}/exec",
            json_body=body,
            timeout=max(30.0, float(timeout_s) + 30.0),
        )

    async def cancel_exec(self, task_id: str, exec_request_id: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/v1/sandboxes/{task_id}/exec/{exec_request_id}/cancel",
            json_body={},
            timeout=15.0,
        )

    async def stop_sandbox(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/v1/sandboxes/{task_id}/stop", json_body={}, timeout=45.0)

    async def start_sandbox(self, task_id: str) -> dict[str, Any]:
        return await self._request("POST", f"/v1/sandboxes/{task_id}/start", json_body={}, timeout=45.0)

    async def destroy_sandbox(self, task_id: str, *, keep_volume: bool = True) -> dict[str, Any]:
        return await self._request(
            "DELETE",
            f"/v1/sandboxes/{task_id}",
            params={"keep_volume": "true" if keep_volume else "false"},
            timeout=60.0,
        )

    async def list_sandboxes(self, instance_id: str | None = None) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/sandboxes", params={"instance_id": instance_id} if instance_id else None, timeout=30.0)
        items = (data or {}).get("items") or []
        return [it for it in items if isinstance(it, dict)]

    async def check_binaries(self, image: str, tools: list[str]) -> dict[str, bool]:
        from urllib.parse import quote

        data = await self._request(
            "GET",
            f"/v1/images/{quote(image, safe='/:-')}/binaries",
            params={"tools": ",".join(tools)},
            timeout=60.0,
        )
        return {str(k): bool(v) for k, v in ((data or {}).get("binaries") or {}).items()}

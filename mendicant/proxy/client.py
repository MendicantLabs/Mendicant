"""App-side HTTP client for the proxy control API (over ``ingest-net``)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx


class ProxyControlError(RuntimeError):
    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(f"proxy control error {status_code}: {code} ({detail})")
        self.status_code = status_code
        self.code = code
        self.detail = detail


class ProxyControlUnavailableError(RuntimeError):
    pass


class ProxyControlClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_s: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s
        self._external_http = http_client is not None
        self._http = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_s, connect=5.0),
            headers={"Authorization": f"Bearer {token}"},
        )

    async def aclose(self) -> None:
        if not self._external_http:
            await self._http.aclose()

    def _url(self, path: str) -> str:
        if self._external_http and str(self._http.base_url):
            return path
        return f"{self.base_url}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        timeout: float | None = None,
        expect_json: bool = True,
    ) -> Any:
        try:
            resp = await self._http.request(
                method,
                self._url(path),
                json=json_body,
                timeout=timeout or self.timeout_s,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as exc:
            raise ProxyControlUnavailableError(f"proxy control unreachable ({type(exc).__name__})") from exc
        if resp.status_code < 200 or resp.status_code >= 300:
            code = f"http_{resp.status_code}"
            detail = resp.text[:200] if resp.status_code != 401 else "unauthorized"
            try:
                data = resp.json()
                if isinstance(data, dict):
                    code = str(data.get("code") or code)[:120]
                    detail = str(data.get("detail") or "")[:300]
            except ValueError:
                pass
            raise ProxyControlError(resp.status_code, code, detail)
        if not expect_json:
            return resp
        if resp.status_code == 204 or not resp.content:
            return {}
        return resp.json()

    async def register_listener(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/v1/listeners", json_body=payload, timeout=30.0)

    async def update_listener(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PUT", f"/v1/listeners/{task_id}", json_body=payload, timeout=30.0)

    async def delete_listener(self, task_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/v1/listeners/{task_id}", timeout=20.0)

    async def list_listeners(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/v1/listeners", timeout=15.0)
        return [it for it in ((data or {}).get("items") or []) if isinstance(it, dict)]

    async def execute_http(self, task_id: str, payload: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        # A target timeout is returned as data. This separate overall control
        # deadline also bounds slow-drip responses from the control service.
        deadline_s = max(30.0, float(timeout_s) + 15.0)
        try:
            return await asyncio.wait_for(
                self._request(
                    "POST",
                    f"/v1/listeners/{task_id}/http",
                    json_body=payload,
                    timeout=deadline_s,
                ),
                timeout=deadline_s,
            )
        except asyncio.TimeoutError as exc:
            raise ProxyControlUnavailableError("proxy control unreachable (overall_timeout)") from exc

    async def get_status(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/status", timeout=10.0)

    async def get_ca_cert_pem(self) -> str:
        resp = await self._request("GET", "/v1/ca-cert", timeout=10.0, expect_json=False)
        text = resp.text
        if "-----BEGIN CERTIFICATE-----" not in text or "PRIVATE KEY" in text:
            raise ProxyControlError(502, "invalid_ca_cert_response", "Proxy returned non-certificate payload")
        return text

"""Abstract base class for shared HTTP inference protocol adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

import httpx

from mendicant.llm.types import LLMCallResult, LLMError
from mendicant.inference.http_common import (
    HTTPFailure,
    check_cancel,
    raise_http_error,
    timeout_for,
    transport_exception,
    validate_llm_url,
    with_cancel,
)
from mendicant.inference.types import AdapterProfile, InferenceRequest, ModelInfo


class ProtocolAdapter(ABC):
    name: str
    label: str
    reserved_body_keys: frozenset[str] = frozenset({"model", "stream"})

    @property
    @abstractmethod
    def capabilities(self) -> dict[str, Any]:
        ...

    def validate_config(self, profile: AdapterProfile, *, require_model: bool = True) -> None:
        if not (profile.base_url or "").strip():
            raise LLMError("base_url is required for this inference protocol", kind="bad_request")
        validate_llm_url(self.inference_url(profile.base_url))
        if require_model and not (profile.model or "").strip():
            raise LLMError("model is required for inference requests", kind="bad_request")

    def validate_request(self, req: InferenceRequest) -> None:
        if not isinstance(req.messages, list) or not req.messages:
            raise LLMError("messages must be a non-empty list", kind="bad_request")

    @abstractmethod
    def inference_url(self, base_url: str) -> str:
        ...

    @abstractmethod
    def discovery_url(self, base_url: str) -> str:
        ...

    @abstractmethod
    def build_headers(self, profile: AdapterProfile, *, for_models: bool = False) -> dict[str, str]:
        ...

    @abstractmethod
    def serialize_request(
        self, profile: AdapterProfile, req: InferenceRequest, *, stream: bool
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def parse_response(self, data: dict[str, Any], profile: AdapterProfile) -> LLMCallResult:
        ...

    @abstractmethod
    async def parse_stream(
        self,
        resp: httpx.Response,
        profile: AdapterProfile,
        *,
        on_delta: Callable | None = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        ...

    @abstractmethod
    async def list_models(
        self, client: httpx.AsyncClient, profile: AdapterProfile, *, timeout_s: float = 30.0
    ) -> list[ModelInfo]:
        ...

    async def _post_stream(
        self,
        client: httpx.AsyncClient,
        profile: AdapterProfile,
        body: dict[str, Any],
        *,
        on_delta: Callable | None = None,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        url = validate_llm_url(self.inference_url(profile.base_url))
        headers = self.build_headers(profile)
        async with client.stream(
            "POST", url, json=body, headers=headers, timeout=timeout_for(profile)
        ) as resp:
            if resp.status_code >= 400:
                raise HTTPFailure(resp.status_code, await resp.aread())
            result = await self.parse_stream(
                resp, profile, on_delta=on_delta, cancel_event=cancel_event
            )
            result.profile_id = result.profile_id or profile.profile_id
            result.model = result.model or profile.model
            return result

    async def _post_nonstream(
        self,
        client: httpx.AsyncClient,
        profile: AdapterProfile,
        body: dict[str, Any],
        *,
        cancel_event: Any = None,
    ) -> LLMCallResult:
        url = validate_llm_url(self.inference_url(profile.base_url))
        headers = self.build_headers(profile)

        async def _do() -> LLMCallResult:
            resp = await client.post(
                url, json=body, headers=headers, timeout=timeout_for(profile)
            )
            if resp.status_code >= 400:
                raise HTTPFailure(resp.status_code, resp.content)
            try:
                data = resp.json()
            except ValueError as exc:
                raise LLMError(f"invalid JSON from {self.label} endpoint", kind="bad_request") from exc
            if not isinstance(data, dict):
                raise LLMError(f"unexpected non-object JSON from {self.label} endpoint", kind="bad_request")
            result = self.parse_response(data, profile)
            result.profile_id = result.profile_id or profile.profile_id
            result.model = result.model or profile.model
            return result

        return await with_cancel(_do(), cancel_event)

    async def complete(
        self,
        client: httpx.AsyncClient,
        profile: AdapterProfile,
        req: InferenceRequest,
        *,
        on_delta: Callable | None = None,
        cancel_event: Any = None,
        stream: bool = True,
    ) -> LLMCallResult:
        check_cancel(cancel_event)
        self.validate_config(profile)
        self.validate_request(req)
        try:
            if not stream:
                body = self.serialize_request(profile, req, stream=False)
                return await self._post_nonstream(client, profile, body, cancel_event=cancel_event)
            body = self.serialize_request(profile, req, stream=True)
            return await self._post_stream(
                client, profile, body, on_delta=on_delta, cancel_event=cancel_event
            )
        except HTTPFailure as exc:
            raise_http_error(exc.status, exc.body, profile.api_key)
        except LLMError:
            raise
        except Exception as exc:
            raise transport_exception(exc, self.label, profile.api_key) from exc

    async def _get_json(
        self, client: httpx.AsyncClient, url: str, headers: dict[str, str], profile: AdapterProfile, timeout_s: float
    ) -> dict[str, Any]:
        try:
            resp = await client.get(url, headers=headers, timeout=timeout_s)
        except Exception as exc:
            raise transport_exception(exc, f"{self.label} model discovery", profile.api_key) from exc
        if resp.status_code >= 400:
            raise_http_error(resp.status_code, resp.content, profile.api_key)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMError(f"{self.label} /models returned non-JSON response", kind="bad_request") from exc
        if not isinstance(data, dict):
            raise LLMError(f"{self.label} /models returned non-object JSON", kind="bad_request")
        return data

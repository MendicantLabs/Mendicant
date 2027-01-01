"""Shared multi-turn tool-calling runner with streaming delta bridging."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
from typing import Any, AsyncIterator, Callable

from mendicant.llm.types import LLMError, ToolDispatchResult, ToolInvocation, UsageLimitExceeded
from mendicant.security.redaction import redact_data, redact_text

logger = logging.getLogger("mendicant.llm.turn_runner")

_CTX_KWARG_NAMES = {
    "engagement_id",
    "session_id",
    "intent_id",
    "cancel_event",
    "mode",
    "profile_id",
}


class TurnRunner:
    """Drive LLM tool calls until a final answer, cap, failure, or cancellation.

    ``tool_dispatcher`` is called as ``dispatcher(invocation, **ctx_kwargs)`` where
    ``ctx_kwargs`` contains ``engagement_id``, ``session_id``, ``intent_id``,
    ``cancel_event``, ``mode``, and ``profile_id`` filtered to the parameter names
    accepted by ``inspect.signature(dispatcher)`` (callables with ``**kwargs``
    receive all of them). A plain one-argument ``dispatcher(invocation)`` works
    unchanged. ``event_sink`` is invoked (sync or async) immediately before each
    event is yielded, so callers can persist durable activity rows in short txs.
    """

    def __init__(self, pool, *, tool_dispatcher: Callable, event_sink: Callable | None = None) -> None:
        self.pool = pool
        self.tool_dispatcher = tool_dispatcher
        self.event_sink = event_sink
        self._accept_all_kwargs = False
        self._accepted_kwargs: set[str] = set()
        try:
            sig = inspect.signature(tool_dispatcher)
            params = list(sig.parameters.values())
            self._accept_all_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            self._accepted_kwargs = {
                p.name
                for p in params
                if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            }
        except (TypeError, ValueError):
            self._accept_all_kwargs = False

    async def _call_sink(self, event: dict) -> None:
        if self.event_sink is None:
            return
        result = self.event_sink(event)
        if inspect.isawaitable(result):
            await result

    async def _emit(self, event: dict) -> dict:
        await self._call_sink(event)
        return event

    async def _dispatch(self, invocation: ToolInvocation, ctx_kwargs: dict[str, Any]) -> ToolDispatchResult:
        kwargs = (
            ctx_kwargs
            if self._accept_all_kwargs
            else {k: v for k, v in ctx_kwargs.items() if k in self._accepted_kwargs}
        )
        raw = await self.tool_dispatcher(invocation, **kwargs)
        if isinstance(raw, ToolDispatchResult):
            return raw
        if isinstance(raw, str):
            return ToolDispatchResult(content=raw, is_error=False)
        if isinstance(raw, dict) and "content" in raw:
            return ToolDispatchResult(
                content=str(raw.get("content") or ""),
                is_error=bool(raw.get("is_error", False)),
                artifact_id=raw.get("artifact_id"),
                metadata=dict(raw.get("metadata") or {}),
            )
        return ToolDispatchResult(content=str(raw), is_error=False)

    async def run(
        self,
        *,
        role: str,
        system_prompt: str,
        messages: list[dict],
        tools: list[dict],
        profile_id: str | None = None,
        mode: str = "guided",
        engagement_id: str | None = None,
        session_id: str | None = None,
        intent_id: str | None = None,
        max_tool_calls: int = 48,
        cancel_event: asyncio.Event | None = None,
        operator_messages: asyncio.Queue | None = None,
        checkpoint_callback: Callable | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        task_config: dict | None = None,
    ) -> AsyncIterator[dict]:
        """Async generator yielding assistant_delta/tool/operator/terminal events."""
        history = [dict(m) for m in messages]
        failed_signatures: set[str] = set()
        tool_calls_made = 0
        total_in = 0
        total_out = 0
        max_model_turns = max(16, int(max_tool_calls or 0) * 4 + 16)
        model_turns = 0
        steer_continuations = 0
        max_steer_continuations = 8
        ctx_kwargs = {
            "engagement_id": engagement_id,
            "session_id": session_id,
            "intent_id": intent_id,
            "cancel_event": cancel_event,
            "mode": mode,
            "profile_id": profile_id,
        }

        async def _drain_operator_messages() -> AsyncIterator[str]:
            if operator_messages is None:
                return
            while True:
                try:
                    op_msg = operator_messages.get_nowait()
                except asyncio.QueueEmpty:
                    break
                text = str(op_msg)
                history.append({"role": "user", "content": f"[Operator steering]: {text}"})
                yield text

        while True:
            if cancel_event is not None and cancel_event.is_set():
                yield await self._emit({"type": "turn_cancelled", "reason": "operator_cancelled"})
                return
            if model_turns >= max_model_turns:
                yield await self._emit(
                    {
                        "type": "turn_completed",
                        "content": f"Reached turn iteration cap ({max_model_turns}).",
                        "finish_reason": "max_tool_calls",
                        "tool_calls_made": tool_calls_made,
                        "input_tokens": total_in,
                        "output_tokens": total_out,
                        "history": history,
                    }
                )
                return
            async for steer_text in _drain_operator_messages():
                yield await self._emit({"type": "operator_steer", "text": steer_text})

            model_turns += 1
            delta_q: asyncio.Queue[dict] = asyncio.Queue()

            async def on_delta(piece: str) -> None:
                await delta_q.put({"type": "assistant_delta", "text": piece, "delta": piece})

            llm_task = asyncio.create_task(
                self.pool.complete(
                    role=role,
                    messages=list(history),
                    tools=tools,
                    system_prompt=system_prompt,
                    profile_id=profile_id,
                    engagement_id=engagement_id,
                    session_id=session_id,
                    intent_id=intent_id,
                    cancel_event=cancel_event,
                    on_delta=on_delta,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    task_config=task_config,
                )
            )
            get_task: asyncio.Task | None = None
            try:
                while True:
                    if llm_task.done() and delta_q.empty():
                        break
                    get_task = asyncio.create_task(delta_q.get())
                    done, _ = await asyncio.wait(
                        {llm_task, get_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if get_task in done:
                        ev = get_task.result()
                        get_task = None
                        yield await self._emit(ev)
                    else:
                        if get_task is not None:
                            get_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await get_task
                            get_task = None
                        # Drain all queued deltas before terminal result handling.
                        while not delta_q.empty():
                            yield await self._emit(delta_q.get_nowait())
                        if llm_task.done():
                            break
                # Final non-blocking drain guarantee before task.result().
                while not delta_q.empty():
                    yield await self._emit(delta_q.get_nowait())
                resp = llm_task.result()
            except asyncio.CancelledError:
                if not llm_task.done():
                    llm_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await llm_task
                raise
            except UsageLimitExceeded:
                yield await self._emit(
                    {
                        "type": "turn_failed",
                        "error": "budget_exhausted",
                        "kind": "usage_limit",
                        "error_kind": "usage_limit",
                    }
                )
                return
            except LLMError as exc:
                if exc.kind == "cancelled":
                    yield await self._emit({"type": "turn_cancelled", "reason": "operator_cancelled"})
                else:
                    msg = redact_text(str(exc))
                    yield await self._emit(
                        {"type": "turn_failed", "error": msg, "kind": exc.kind, "error_kind": exc.kind}
                    )
                return
            except Exception as exc:
                msg = redact_text(str(exc))
                yield await self._emit(
                    {"type": "turn_failed", "error": msg, "kind": "internal", "error_kind": "internal"}
                )
                return
            finally:
                if get_task is not None and not get_task.done():
                    get_task.cancel()

            total_in += int(resp.input_tokens or 0)
            total_out += int(resp.output_tokens or 0)

            if resp.tool_calls:
                wire_calls = []
                for tc in resp.tool_calls:
                    arg_str = (
                        tc.raw_arguments
                        if (tc.raw_arguments is not None and tc.parse_error)
                        else json.dumps(tc.arguments)
                    )
                    wire_calls.append(
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": arg_str},
                        }
                    )
                assistant_entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": wire_calls,
                }
                if getattr(resp, "reasoning_blocks", None):
                    assistant_entry["reasoning_blocks"] = resp.reasoning_blocks
                history.append(assistant_entry)

                for tc in resp.tool_calls:
                    if tool_calls_made >= max_tool_calls:
                        yield await self._emit(
                            {
                                "type": "turn_completed",
                                "content": resp.content
                                or f"Reached tool call cap ({max_tool_calls}); stopping tool execution.",
                                "finish_reason": "max_tool_calls",
                                "tool_calls_made": tool_calls_made,
                                "input_tokens": total_in,
                                "output_tokens": total_out,
                                "assistant_message": history[-1],
                                "history": list(history),
                            }
                        )
                        return
                    if tc.parse_error:
                        history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": f"Error: invalid JSON arguments ({tc.parse_error}). Please re-emit the tool call with valid JSON arguments.",
                            }
                        )
                        continue
                    signature = hashlib.sha256(
                        (tc.name + ":" + json.dumps(tc.arguments, sort_keys=True, default=str)).encode()
                    ).hexdigest()
                    if signature in failed_signatures:
                        history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": "Duplicate identical failed tool call refused; do not repeat identical arguments. Duplicate failing tool call refused: change arguments or approach.",
                            }
                        )
                        continue
                    tool_calls_made += 1
                    yield await self._emit(
                        {
                            "type": "tool_started",
                            "tool_name": tc.name,
                            "tool_call_id": tc.id,
                            "call_id": tc.id,
                            "args_preview": str(redact_data(tc.arguments))[:300],
                        }
                    )
                    try:
                        result = await self._dispatch(tc, ctx_kwargs)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        result = ToolDispatchResult(
                            content=f"Tool execution error: {redact_text(str(exc))}", is_error=True
                        )
                    if result.is_error:
                        failed_signatures.add(signature)
                    content = result.content
                    if result.artifact_id and "artifact_id=" not in content:
                        content += f"\n[full output artifact_id={result.artifact_id}]"
                    history.append({"role": "tool", "tool_call_id": tc.id, "content": content})
                    if checkpoint_callback is not None:
                        try:
                            cp = checkpoint_callback(
                                {
                                    "tool_name": tc.name,
                                    "tool_call_id": tc.id,
                                    "history": list(history),
                                }
                            )
                            if inspect.isawaitable(cp):
                                await cp
                        except Exception:
                            logger.warning("checkpoint callback failed", exc_info=True)
                    yield await self._emit(
                        {
                            "type": "tool_finished",
                            "tool_name": tc.name,
                            "tool_call_id": tc.id,
                            "call_id": tc.id,
                            "is_error": result.is_error,
                            "artifact_id": result.artifact_id,
                            "summary": result.content[:200],
                            "preview_length": len(result.content),
                        }
                    )
                    if cancel_event is not None and cancel_event.is_set():
                        yield await self._emit({"type": "turn_cancelled", "reason": "operator_cancelled"})
                        return
            else:
                history.append({"role": "assistant", "content": resp.content or ""})
                final_steers: list[str] = []
                async for steer_text in _drain_operator_messages():
                    final_steers.append(steer_text)
                for steer_text in final_steers:
                    yield await self._emit({"type": "operator_steer", "text": steer_text})
                if final_steers and steer_continuations < max_steer_continuations:
                    steer_continuations += 1
                    continue
                yield await self._emit(
                    {
                        "type": "turn_completed",
                        "content": resp.content or "",
                        "finish_reason": resp.finish_reason or "stop",
                        "tool_calls_made": tool_calls_made,
                        "input_tokens": total_in,
                        "output_tokens": total_out,
                        "assistant_message": {"role": "assistant", "content": resp.content or ""},
                        "history": list(history),
                    }
                )
                return

    async def run_collect(self, **kwargs: Any) -> dict[str, Any]:
        """Consume ``run`` and return a compact summary plus all emitted events."""
        events = [ev async for ev in self.run(**kwargs)]
        terminal = next(
            (ev for ev in reversed(events) if ev.get("type") in ("turn_completed", "turn_failed", "turn_cancelled")),
            {},
        )
        content = terminal.get("content", "")
        if not content:
            content = next(
                (ev.get("text", "") for ev in reversed(events) if ev.get("type") == "assistant_delta"),
                "",
            )
        return {
            "content": content,
            "finish_reason": terminal.get("finish_reason", terminal.get("type", "")),
            "tool_calls_made": terminal.get("tool_calls_made", 0),
            "input_tokens": terminal.get("input_tokens", 0),
            "output_tokens": terminal.get("output_tokens", 0),
            "events": events,
        }


__all__ = ["ToolDispatchResult", "TurnRunner"]

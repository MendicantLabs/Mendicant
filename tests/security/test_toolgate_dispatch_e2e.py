"""Section 11.3 item 3: ToolGate end-to-end dispatch test (not PolicyGate alone).

Calls ToolGate.invoke() for a custom__ tool whose arguments are out of scope,
with a stub runtime that records every method call. Verifies the full F-01
fail-closed chain end to end:

- the policy decision blocks with blocked_by_scope=True,
- the stub runtime's execution entrypoints (_exec_custom / run_argv) are
  never reached -- the gate returns before dispatch,
- a ToolExecution audit row is persisted with blocked_by_scope=True and
  exit_status="blocked".

On the unpatched baseline this is RED: custom tools classified local_write
were exempt from scope checks, so the runtime would have been invoked and no
blocked_by_scope row would exist.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from mendicant.agents.scope import EngagementScope
from mendicant.db.base import make_engine
from mendicant.db.migrate import async_upgrade_database
from mendicant.db.models import ToolExecution
from mendicant.llm.types import ToolInvocation
from mendicant.tools.gate import ToolGate
from mendicant.tools.policy_gate import PolicyContext, PolicyGate

SCOPE = EngagementScope.from_dict({"allowed_networks": ["10.10.0.0/16"]})


class RecordingRuntime:
    """Stub runtime that records every call and fails loudly if any execution
    entrypoint is ever reached for a blocked invocation."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        # ToolGate reads sandbox_router defensively; None keeps the block
        # path on its plain persistence branch.
        self.sandbox_router = None

    async def get_tool_def(self, name, *, engagement_id=None, apply_readiness=False):
        # Metadata lookup is allowed; it is not execution.
        self.calls.append(f"get_tool_def:{name}")
        return None  # no registered def -> gate proceeds with category="custom"

    async def _exec_custom(self, *args, **kwargs):
        self.calls.append("_exec_custom")
        raise AssertionError(
            "runtime._exec_custom must not run for a scope-blocked tool"
        )

    async def run_argv(self, *args, **kwargs):
        self.calls.append("run_argv")
        raise AssertionError(
            "runtime.run_argv must not run for a scope-blocked tool"
        )


@pytest.mark.asyncio
async def test_toolgate_custom_tool_out_of_scope_never_reaches_runtime(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'toolgate_e2e.db'}"
    await async_upgrade_database(url)
    engine = make_engine(url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    runtime = RecordingRuntime()
    gate = ToolGate(session_factory, runtime=runtime, policy_gate=PolicyGate(None))
    context = PolicyContext(engagement_id=f"e2e-{uuid.uuid4().hex[:8]}", scope=SCOPE)
    invocation = ToolInvocation(
        id=str(uuid.uuid4()),
        name="custom__probe",
        arguments={"target": "10.0.0.5"},  # outside 10.10.0.0/16
    )

    result = await gate.invoke(invocation, context=context)

    # The gate fails closed and reports the block to the caller.
    assert result.is_error is True
    assert result.metadata.get("blocked_by_scope") is True

    # No execution entrypoint was ever reached (get_tool_def is metadata only).
    assert "_exec_custom" not in runtime.calls
    assert "run_argv" not in runtime.calls

    # The block is persisted as an audit row.
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(ToolExecution).where(ToolExecution.tool_name == "custom__probe")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    row = rows[0]
    assert row.blocked_by_scope is True
    assert row.exit_status == "blocked"
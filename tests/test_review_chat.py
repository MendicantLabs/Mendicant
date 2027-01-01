from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mendicant.api.routers.reports import router
from mendicant.api.errors import register_error_handlers
from mendicant.db.models import Engagement, WorkerRuntime, Finding, FindingRetest
from mendicant.db.tx import run_write_tx


@pytest.mark.asyncio
async def test_review_is_scoped_and_tool_free(session_factory):
    async def seed(s):
        a,b = [Engagement(name=x,company="Fixture",scope_json={}) for x in ("A","B")]
        s.add_all([a,b])
        await s.flush()
        s.add(WorkerRuntime(engagement_id=a.id,worker_id="w-1",status="idle",error="not-for-model"))
        f=Finding(engagement_id=a.id,title="not-for-model")
        s.add(f)
        await s.flush()
        r=FindingRetest(finding_id=f.id,status="completed",notes="not-for-model")
        s.add(r)
        await s.flush()
        return a.id,b.id,r.id

    a,b,r=await run_write_tx(session_factory,seed)
    app=FastAPI()
    app.include_router(router)
    register_error_handlers(app)
    app.state.session_factory=session_factory
    complete=AsyncMock(return_value=SimpleNamespace(content="Review only"))
    app.state.llm_pool=SimpleNamespace(complete=complete)
    async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test") as client:
        for role,subject in (("worker","w-1"),("retester",r),("reporter",a)):
            body=dict(role=role,subject=subject,question="Status?",history=["Hello","Hi"])
            wrong=await client.post(f"/api/tasks/{b}/review-chat",json=body)
            assert wrong.status_code in (400,404)
            ok=await client.post(f"/api/tasks/{a}/review-chat",json=body)
            assert ok.status_code==200 and ok.json()=={"answer":"Review only"}
            args=complete.await_args.kwargs
            assert args["tools"]==[] and args["engagement_id"]==a and args["role"]==role
            assert "not-for-model" not in str(args)
            assert "session_id" not in args and "intent_id" not in args
        assert complete.await_count==3

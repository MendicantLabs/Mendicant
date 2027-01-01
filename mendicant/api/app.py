"""FastAPI application factory for Mendicant (M1 shell with security middleware).

Exposes liveness/readiness probes, setup/session auth, SSE outbox stream, system
settings/backups/metrics, and dashboard summary. All database access is
SQLite-only via SQLAlchemy async sessions in short transactions.
"""

from __future__ import annotations

import inspect as py_inspect
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from mendicant import __version__
from mendicant.api.errors import register_error_handlers
from mendicant.api.routers import (
    approvals,
    assets,
    auth,
    chat,
    dashboard,
    events,
    findings,
    graphs,
    internal,
    llm,
    mcp_tools,
    oversight,
    proxy_ca,
    reports,
    skill_library,
    retests,
    system,
    tasks,
    traffic_actions,
    traffic_read,
    workspace,
)
from mendicant.db.base import make_engine, normalize_database_url, session_factory as make_session_factory
from mendicant.security.middleware import SecurityMiddleware
from mendicant.security.ratelimit import AuthRateLimiter

logger = logging.getLogger("mendicant.api")


def create_app(
    database_url: str | None = None,
    *,
    fixture: bool = False,
    session_factory=None,
    llm_pool=None,
    allow_local_executor: bool | None = None,
    mcp_manager=None,
    tool_runtime=None,
) -> FastAPI:
    """Build the Mendicant FastAPI app bound to a SQLite database URL.

    ``session_factory`` and ``llm_pool`` may be injected by the caller or test;
    externally owned engines are never disposed on shutdown. ``recover_platform_state``
    and ``ensure_setup_token`` are intentionally NOT invoked here so parallel apps
    sharing a SQLite file cannot interrupt each other; ``mendicant serve`` wires them.
    """
    normalized_url = normalize_database_url(database_url)
    local_exec_flag = (
        os.environ.get("MENDICANT_DEV_LOCAL_EXECUTOR") == "1"
        if allow_local_executor is None
        else bool(allow_local_executor)
    )

    async def _cleanup_lazy_singletons(app: FastAPI) -> None:
        for key, method in (("task_manager", "aclose"), ("chat_manager", "aclose"), ("retest_manager", "aclose")):
            obj = getattr(app.state, key, None)
            fn = getattr(obj, method, None) if obj is not None else None
            if fn is not None:
                try:
                    res = fn()
                    if py_inspect.isawaitable(res):
                        await res
                except Exception:  # noqa: BLE001 - shutdown must continue
                    logger.exception("shutdown cleanup failed for %s", key)

    async def _setup_runtime_state(app: FastAPI, sf) -> tuple[object, object, bool]:
        from mendicant.llm.pool import LLMProfilePool
        from mendicant.tools.mcp_runtime import MCPClientManager
        from mendicant.tools.runtime import RealToolRuntime

        pool = llm_pool if llm_pool is not None else app.state.llm_pool
        pool_owned = pool is None
        if pool is None:
            pool = LLMProfilePool(sf)
        try:
            await pool.reload_from_db()
        except Exception:  # noqa: BLE001 - migrations/tests may not have seeded profiles
            logger.debug("initial LLM pool reload skipped", exc_info=True)
        app.state.llm_pool = pool

        mcp = mcp_manager if mcp_manager is not None else getattr(app.state, "mcp_manager", None)
        if mcp is None:
            mcp = MCPClientManager(sf)
        app.state.mcp_manager = mcp

        runtime = tool_runtime if tool_runtime is not None else getattr(app.state, "tool_runtime", None)
        if runtime is None:
            sandbox_orch = getattr(app.state, "sandbox_orchestrator", None)
            if sandbox_orch is None and not app.state.allow_local_executor:
                from mendicant.sandbox.orchestrator import SandboxOrchestrator

                tag_map = getattr(app.state, "task_tag_map", None)
                if not isinstance(tag_map, dict):
                    tag_map = {}
                    app.state.task_tag_map = tag_map
                sandbox_orch = SandboxOrchestrator(sf, tag_map=tag_map)
            app.state.sandbox_orchestrator = sandbox_orch
            runtime = RealToolRuntime(
                sf,
                allow_local_executor=app.state.allow_local_executor,
                mcp_manager=mcp,
                sandbox_router=sandbox_orch,
            )
        app.state.tool_runtime = runtime

        task_manager = getattr(app.state, "task_manager", None)
        if task_manager is None:
            from mendicant.engine.manager import TaskManager

            sandbox_orch = getattr(app.state, "sandbox_orchestrator", None)
            task_manager = TaskManager(
                sf,
                pool=pool,
                tool_runtime=runtime,
                mcp_manager=mcp,
                dev_local_executor=app.state.allow_local_executor,
                sandbox_orchestrator=sandbox_orch if (sandbox_orch is not None and sandbox_orch.enabled) else None,
            )
        app.state.task_manager = task_manager

        chat_manager = getattr(app.state, "chat_manager", None)
        if chat_manager is None:
            from mendicant.engine.chat import ChatManager

            chat_manager = ChatManager(
                sf,
                pool=pool,
                tool_runtime=runtime,
                mcp_manager=mcp,
            )
        chat_manager.task_waker = task_manager.notify_task
        app.state.chat_manager = chat_manager
        from mendicant.retest.runner import RetestManager

        retest_manager = getattr(app.state, "retest_manager", None)
        if retest_manager is None:
            retest_manager = RetestManager(sf, pool=pool, tool_runtime=runtime)
        app.state.retest_manager = retest_manager
        return pool, mcp, pool_owned

    async def _teardown_runtime_state(app: FastAPI, pool, mcp, pool_owned: bool) -> None:
        await _cleanup_lazy_singletons(app)
        try:
            await mcp.stop_all()
        except Exception:  # noqa: BLE001
            logger.debug("mcp stop_all during shutdown raised", exc_info=True)
        if pool_owned:
            try:
                await pool.aclose()
            except Exception:  # noqa: BLE001
                logger.debug("llm pool aclose during shutdown raised", exc_info=True)

    async def _sandbox_bg_loop(app: FastAPI, orch) -> None:
        import asyncio as _asyncio

        await _asyncio.sleep(0.5)
        while True:
            try:
                await orch.reconcile_once()
                await orch.re_register_running_listeners()
            except Exception:
                pass
            try:
                await _asyncio.sleep(60.0)
            except _asyncio.CancelledError:
                raise

    def _start_sandbox_bg(app: FastAPI) -> None:
        import asyncio as _asyncio

        orch = getattr(app.state, "sandbox_orchestrator", None)
        if orch is not None and getattr(orch, "enabled", False):
            existing = getattr(app.state, "_sandbox_bg_task", None)
            if existing is None or existing.done():
                app.state._sandbox_bg_task = _asyncio.create_task(
                    _sandbox_bg_loop(app, orch), name="mendicant-sandbox-reconcile"
                )

    async def _stop_sandbox_bg(app: FastAPI) -> None:
        import asyncio as _asyncio
        import contextlib as _contextlib

        task = getattr(app.state, "_sandbox_bg_task", None)
        app.state._sandbox_bg_task = None
        if task is not None:
            task.cancel()
            with _contextlib.suppress(_asyncio.CancelledError, Exception):
                await task
        orch = getattr(app.state, "sandbox_orchestrator", None)
        if orch is not None and hasattr(orch, "aclose"):
            with _contextlib.suppress(Exception):
                await orch.aclose()

    def _start_maintenance(app: FastAPI, sf) -> None:
        from mendicant.db.seed import database_path_from_session_factory
        from mendicant.maintenance import start_maintenance_background

        start_maintenance_background(app, sf, database_path_from_session_factory(sf))

    async def _stop_maintenance(app: FastAPI) -> None:
        from mendicant.maintenance import stop_maintenance_background

        await stop_maintenance_background(app)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if session_factory is not None:
            app.state.session_factory = session_factory
            bind = (getattr(session_factory, "kw", None) or {}).get("bind")
            if bind is not None:
                app.state.engine = bind
            pool, mcp, pool_owned = await _setup_runtime_state(app, session_factory)
            _start_sandbox_bg(app)
            _start_maintenance(app, session_factory)
            try:
                yield
            finally:
                await _stop_maintenance(app)
                await _stop_sandbox_bg(app)
                await _teardown_runtime_state(app, pool, mcp, pool_owned)
            return
        engine = make_engine(normalized_url)
        app.state.engine = engine
        sf = make_session_factory(engine)
        app.state.session_factory = sf
        pool, mcp, pool_owned = await _setup_runtime_state(app, sf)
        _start_sandbox_bg(app)
        _start_maintenance(app, sf)
        try:
            yield
        finally:
            await _stop_maintenance(app)
            await _stop_sandbox_bg(app)
            await _teardown_runtime_state(app, pool, mcp, pool_owned)
            await engine.dispose()

    app = FastAPI(
        title="Mendicant",
        version=__version__,
        description=(
            "Mendicant provider-agnostic red-team assessment API with full React GUI, retests, and reports."
        ),
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.database_url = normalized_url
    app.state.fixture = fixture
    app.state.llm_pool = llm_pool
    app.state.allow_local_executor = local_exec_flag
    app.state.auth_rate_limiter = AuthRateLimiter()

    register_error_handlers(app)
    app.include_router(auth.router)
    app.include_router(events.router)
    app.include_router(system.router)
    app.include_router(dashboard.router)
    app.include_router(graphs.router)
    app.include_router(assets.router)
    app.include_router(findings.router)
    app.include_router(approvals.router)
    app.include_router(llm.router)
    app.include_router(mcp_tools.router)
    app.include_router(skill_library.router)
    app.include_router(proxy_ca.router)
    app.include_router(traffic_read.router)
    app.include_router(workspace.router)
    app.include_router(chat.router)
    app.include_router(tasks.router)
    app.include_router(internal.router)
    app.include_router(traffic_actions.router)
    app.include_router(retests.router)
    app.include_router(reports.router)
    app.include_router(oversight.router)
    app.add_middleware(SecurityMiddleware)

    @app.get("/api/health")
    async def health() -> dict:
        return {"status": "ok", "version": __version__}

    def _web_dist() -> Path | None:
        _P = Path

        candidates = []
        env_dir = os.environ.get("MENDICANT_WEB_DIST")
        if env_dir:
            candidates.append(_P(env_dir))
        candidates.extend(
            [
                _P.cwd() / "web" / "dist",
                _P("/opt/mendicant/web/dist"),
                _P(__file__).resolve().parents[2] / "web" / "dist",
            ]
        )
        for d in candidates:
            if (d / "index.html").is_file():
                return d.resolve()
        return None

    @app.get("/", response_model=None)
    async def root():
        from fastapi.responses import FileResponse

        dist = _web_dist()
        if dist is not None:
            return FileResponse(dist / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})
        return {
            "name": "Mendicant",
            "version": __version__,
            "docs": "/api/docs",
            "health": "/api/health",
        }

    @app.get("/api/ready", response_model=None)
    async def ready(request: Request):
        engine = getattr(request.app.state, "engine", None)
        not_ready = {
            "status": "not_ready",
            "ready": False,
            "version": __version__,
            "database": "sqlite",
            "fixture": fixture,
        }
        if engine is None:
            return JSONResponse(status_code=503, content=not_ready)
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                tables = await conn.run_sync(
                    lambda sync_conn: set(inspect(sync_conn).get_table_names())
                )
                if "alembic_version" not in tables:
                    return JSONResponse(status_code=503, content=not_ready)
                await conn.execute(text("SELECT version_num FROM alembic_version"))

                setup_required = True
                if "admin_users" in tables:
                    try:
                        count = (
                            await conn.execute(text("SELECT count(*) FROM admin_users"))
                        ).scalar_one()
                        setup_required = int(count) == 0
                    except SQLAlchemyError:
                        # Table shape still settling across milestone migrations;
                        # report setup required rather than failing readiness.
                        setup_required = True
        except Exception as exc:  # noqa: BLE001 - DBAPI/driver/OS errors become 503, never 500
            logger.warning("readiness check failed (%s)", type(exc).__name__)
            return JSONResponse(status_code=503, content=not_ready)

        return {
            "status": "ok",
            "ready": True,
            "version": __version__,
            "database": "sqlite",
            "fixture": fixture,
            "setup_required": setup_required,
        }

    from starlette.routing import Match, Route

    async def _spa_serve(full_path: str):
        from fastapi.responses import FileResponse

        dist = _web_dist()
        if dist is None:
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        if full_path:
            candidate = (dist / full_path).resolve()
            if candidate.is_relative_to(dist) and candidate.is_file():
                cache_hdr = "public, max-age=31536000, immutable" if full_path.startswith("assets/") else "no-cache"
                return FileResponse(
                    candidate,
                    headers={"Cache-Control": cache_hdr, "X-Content-Type-Options": "nosniff"},
                )
        return FileResponse(
            dist / "index.html",
            media_type="text/html",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    class _SpaCatchAllRoute(Route):
        """SPA fallback that never shadows API routes or trailing-slash redirects."""

        def matches(self, scope):  # noqa: D102
            if scope["type"] != "http":
                return Match.NONE, {}
            path = scope.get("path", "")
            method = scope.get("method", "GET")
            if method not in ("GET", "HEAD"):
                return Match.NONE, {}
            clean = path.lstrip("/")
            if clean == "api" or clean.startswith("api/") or clean == "internal" or clean.startswith("internal/"):
                return Match.NONE, {}
            return super().matches(scope)

    async def _spa_endpoint(request):
        return await _spa_serve(request.path_params["full_path"])

    spa_route = _SpaCatchAllRoute(
        "/{full_path:path}",
        _spa_endpoint,
        methods=["GET", "HEAD"],
    )
    app.router.routes.append(spa_route)

    return app

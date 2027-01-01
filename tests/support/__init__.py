"""Shared test support helpers (also importable as `support.*` when tests/ is on sys.path)."""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent.parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


def build_test_app(session_factory, *router_modules):
    """Standalone FastAPI app with error handlers and session_factory for router tests."""
    from fastapi import FastAPI

    from mendicant.api.errors import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)
    app.state.session_factory = session_factory
    for mod in router_modules:
        app.include_router(mod.router)
    return app

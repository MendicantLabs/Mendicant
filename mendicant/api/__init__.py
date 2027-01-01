"""Mendicant HTTP API package (FastAPI).

``create_app`` is exposed lazily so importing submodules such as
``mendicant.api.errors`` or ``mendicant.api.deps`` from engine/report/retest
modules never eagerly imports the whole FastAPI router graph.
"""

__all__ = ["create_app"]


def __getattr__(name: str):
    if name == "create_app":
        from mendicant.api.app import create_app

        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

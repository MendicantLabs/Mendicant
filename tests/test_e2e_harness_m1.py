"""Smoke test for lead E2E server/auth/SSE harness and cross-process SSE delivery."""

from __future__ import annotations

from pathlib import Path

import pytest

from mendicant.db.base import make_engine, session_factory as msf
from mendicant.db.tx import run_write_tx
from mendicant.events.outbox import record_event
from tests.lab.serve_harness import RunningServeProcess, SSECollector
from tests.m1_auth_helpers import free_port


@pytest.mark.asyncio
async def test_harness_boot_setup_and_cross_process_sse(tmp_path: Path) -> None:
    db_file = tmp_path / "harness.db"
    srv = RunningServeProcess(db_file, free_port(), dev_local_executor=True)
    await srv.start()
    try:
        admin, _pw = await srv.setup_admin()
        try:
            collector = SSECollector(
                srv.base_url, admin.cookies.get("mendicant_session") or "", query="last_event_id=0"
            )
            await collector.start()
            try:
                url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
                engine = make_engine(url)
                try:
                    sf = msf(engine)

                    async def _tx(s):
                        ev = await record_event(
                            s, "task.status_changed", payload={"task_id": "smoke-t1", "to_status": "running"}
                        )
                        return ev.id

                    expected_id = await run_write_tx(sf, _tx)
                finally:
                    await engine.dispose()

                got = await collector.wait_for_kind(
                    "task.status_changed",
                    timeout_s=6.0,
                    predicate=lambda e: (e["data"] or {}).get("id") == expected_id
                    or (isinstance(e.get("id"), int) and e["id"] == expected_id),
                )
                assert got["data"]["payload"]["task_id"] == "smoke-t1"
            finally:
                await collector.close()
        finally:
            await admin.aclose()
    finally:
        rc = await srv.stop(sigkill=False)
    assert rc == 0

from __future__ import annotations

import os

import httpx
import pytest

from mendicant.api.routers import mcp_tools, traffic_read, workspace
from mendicant.db.models import Engagement, TrafficInteraction
from mendicant.db.tx import run_write_tx
from mendicant.evidence.artifacts import save_artifact
from mendicant.db.tx import run_read_tx
from mendicant.tools.executors import data_dir_for_session_factory, workspace_root_for
from tests.support import build_test_app

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ws_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MENDICANT_SECRET_KEY", "t3-test-master-key-0123456789abcdef")
    monkeypatch.setenv("MENDICANT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    return tmp_path


async def test_workspace_upload_list_download_security_and_delete(session_factory, ws_env):
    eid = "ws-task-1"
    async def _add_eng(s):
        s.add(Engagement(id=eid, name="ws task", objective="o", rules_of_engagement="r", status="running"))
    await run_write_tx(session_factory, _add_eng)
    app = build_test_app(session_factory, workspace)
    root = workspace_root_for(eid, data_dir_for_session_factory(session_factory))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        up = await client.post("/api/workspace/upload", params={"task_id": eid, "path": "reports"}, files={"file": ("note.txt", b"hello workspace bytes")})
        assert up.status_code == 200, up.text
        assert up.json()["path"] == "reports/note.txt" and up.json()["size"] == len(b"hello workspace bytes")

        ls = await client.get("/api/workspace", params={"task_id": eid})
        assert ls.status_code == 200 and any(i["path"] == "reports/note.txt" for i in ls.json()["items"])
        assert "workspaces" not in ls.json()["root"] or ls.json()["root"] == eid

        dl = await client.get("/api/workspace/file", params={"task_id": eid, "path": "reports/note.txt"})
        assert dl.status_code == 200 and dl.content == b"hello workspace bytes"
        assert dl.headers["x-content-type-options"] == "nosniff" and "attachment" in dl.headers["content-disposition"]

        trav = await client.get("/api/workspace/file", params={"task_id": eid, "path": "../../etc/passwd"})
        assert trav.status_code == 400 and b"root:" not in trav.content

        outside = ws_env / "outside_secret.txt"
        outside.write_bytes(b"TOP_SECRET_OUTSIDE")
        os.symlink(outside, root / "link.txt")
        sl = await client.get("/api/workspace/file", params={"task_id": eid, "path": "link.txt"})
        assert sl.status_code == 400 and b"TOP_SECRET_OUTSIDE" not in sl.content

        (root / ".artifacts").mkdir(exist_ok=True)
        (root / ".artifacts" / "protected.txt").write_text("protected")
        dl_prot = await client.delete("/api/workspace/file", params={"task_id": eid, "path": ".artifacts/protected.txt"})
        assert dl_prot.status_code == 400 and (root / ".artifacts" / "protected.txt").exists()

        big = await client.post("/api/workspace/upload", params={"task_id": eid}, files={"file": ("big.bin", b"tiny")}, headers={"Content-Length": str(52 * 1024 * 1024)})
        assert big.status_code == 413 and not (root / "big.bin").exists()

        dele = await client.delete("/api/workspace/file", params={"task_id": eid, "path": "reports/note.txt"})
        assert dele.status_code == 200 and dele.json()["deleted"] is True and not (root / "reports" / "note.txt").exists()


async def test_traffic_read_masking_reveal_audit_and_har(session_factory, ws_env):
    app = build_test_app(session_factory, mcp_tools, traffic_read)

    async def _seed(session):
        art = await save_artifact(session, b"response-body-evidence", engagement_id=None, kind="http_res_body", mime_type="text/plain")
        ti = TrafficInteraction(engagement_id=None, method="GET", scheme="http", host="example.test", port=80, path="/items/1", status_code=200, req_headers={"Authorization": "Bearer super-secret-bearer-token-123", "Accept": "application/json"}, res_headers={"Set-Cookie": "session=abc-secret-cookie", "Content-Type": "text/plain"}, res_body_artifact_id=art.id, duration_ms=12.5)
        session.add(ti)
        await session.flush()
        return ti.id

    tid = await run_write_tx(session_factory, _seed)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        ls = await client.get("/api/traffic")
        assert ls.status_code == 200 and ls.json()["total"] == 1 and "super-secret" not in ls.text

        det = await client.get(f"/api/traffic/{tid}")
        assert det.status_code == 200
        assert det.json()["req_headers"]["Authorization"] == "<redacted>" and det.json()["res_headers"]["Set-Cookie"] == "<redacted>"
        assert "super-secret-bearer-token-123" not in det.text

        rev = await client.get(f"/api/traffic/{tid}", params={"reveal_headers": 1})
        assert rev.status_code == 200 and rev.json()["req_headers"]["Authorization"] == "Bearer super-secret-bearer-token-123"

        audits = await run_read_tx(session_factory, lambda s: _audit_actions(s))
        assert "traffic.headers_revealed" in audits

        har = await client.get("/api/traffic/export.har")
        assert har.status_code == 200 and "super-secret-bearer-token-123" not in har.text
        hj = har.json()
        assert hj["log"]["version"] == "1.2" and len(hj["log"]["entries"]) == 1
        assert hj["log"]["entries"][0]["response"]["content"]["text"] == "response-body-evidence"
        assert any(h["name"] == "Authorization" and h["value"] == "<redacted>" for h in hj["log"]["entries"][0]["request"]["headers"])


async def _audit_actions(session):
    from mendicant.db.models import AuditLog
    from sqlalchemy import select

    return list((await session.execute(select(AuditLog.action))).scalars())

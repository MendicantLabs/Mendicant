"""Proxy traffic batching, body capture policy, and bounded disk spool (PRD 11.4/risk).

Batch limits reconcile with the app's ingest limits:
- <= 200 flows per POST (PRD risk table).
- <= 3 MiB serialized body per POST (below SecurityMiddleware's 4 MiB cap).
- Body payloads are hashed at capture; bodies larger than the app's 2 MiB
  per-body ingest cap are sent truncated with ``req_truncated``/``res_truncated``
  set and full byte counts retained in the item.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

BATCH_MAX_FLOWS = 200
BATCH_MAX_BYTES = 3 * 1024 * 1024
INGEST_BODY_SEND_LIMIT = 2 * 1024 * 1024
BODY_HASH_CAP_BYTES = 25 * 1024 * 1024
MAX_SPOOL_BYTES_DEFAULT = 2 * 1024**3
FLUSH_INTERVAL_S = 2.0

DEFAULT_SKIP_EXTENSIONS = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".avif",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".mp4", ".mp3", ".avi", ".mov", ".webm", ".wav",
        ".zip", ".gz", ".7z", ".css",
    }
)
DEFAULT_SKIP_CONTENT_TYPES = frozenset(
    {"text/css", "image/svg+xml"}
)
DEFAULT_SKIP_CT_PREFIXES = ("image/", "video/", "audio/", "font/")


def _ci_header(headers: dict[str, Any], name: str) -> str:
    target = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == target:
            return str(v)
    return ""


class BodyCapturePolicy:
    def __init__(
        self,
        *,
        skip_extensions: set[str] | frozenset[str] | None = None,
        extra_skip_extensions: set[str] | None = None,
        send_limit: int = INGEST_BODY_SEND_LIMIT,
    ) -> None:
        exts = set(skip_extensions if skip_extensions is not None else DEFAULT_SKIP_EXTENSIONS)
        if extra_skip_extensions:
            exts.update(e.lower() if e.startswith(".") else "." + e.lower() for e in extra_skip_extensions)
        self.skip_extensions = exts
        self.send_limit = send_limit

    def should_skip_body(self, headers: dict[str, Any], path: str) -> bool:
        ct = _ci_header(headers, "content-type").split(";")[0].strip().lower()
        if ct in DEFAULT_SKIP_CONTENT_TYPES or any(ct.startswith(p) for p in DEFAULT_SKIP_CT_PREFIXES):
            return True
        p = (path or "").split("?", 1)[0].lower()
        ext = os.path.splitext(p)[1]
        return ext in self.skip_extensions

    def process(
        self,
        raw: bytes,
        headers: dict[str, Any],
        path: str,
    ) -> tuple[bytes, bool, bool, int, str]:
        """Return (send_bytes, truncated, skipped, full_size, sha256_of_raw)."""
        raw = raw or b""
        full_size = len(raw)
        sha = hashlib.sha256(raw[:BODY_HASH_CAP_BYTES]).hexdigest() if full_size else ""
        if full_size and self.should_skip_body(headers, path):
            return b"", False, True, full_size, sha
        if full_size > self.send_limit:
            return raw[: self.send_limit], True, False, full_size, sha
        return raw, False, False, full_size, sha


class SpoolBuffer:
    def __init__(
        self,
        spool_dir: Path | str,
        ingest_url: str,
        internal_token: str,
        *,
        max_spool_bytes: int = MAX_SPOOL_BYTES_DEFAULT,
        batch_max_flows: int = BATCH_MAX_FLOWS,
        batch_max_bytes: int = BATCH_MAX_BYTES,
        flush_interval_s: float = FLUSH_INTERVAL_S,
        sender: Callable[[list[dict[str, Any]]], Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        body_policy: BodyCapturePolicy | None = None,
    ) -> None:
        self.spool_dir = Path(spool_dir)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.dead_dir = self.spool_dir / "deadletter"
        self.ingest_url = ingest_url
        self.token = internal_token
        self.max_spool_bytes = max(1024 * 1024, int(max_spool_bytes))
        self.batch_max_flows = max(1, min(BATCH_MAX_FLOWS, int(batch_max_flows)))
        self.batch_max_bytes = max(16384, int(batch_max_bytes))
        self.flush_interval_s = max(0.05, float(flush_interval_s))
        self.sender = sender
        self._external_http = http_client is not None
        self._http = http_client or httpx.AsyncClient()
        self.body_policy = body_policy or BodyCapturePolicy()

        import threading

        self._lock = threading.RLock()
        self._queue: deque[dict[str, Any]] = deque()
        self._queue_est_bytes = 0
        self.dropped_flows = 0
        self.sent_flows = 0
        self.skipped_bodies = 0
        self.deadlettered_flows = 0
        self.batches_sent = 0
        self._state_path = self.spool_dir / "spool_state.json"
        self._load_state()

        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None

    def _load_state(self) -> None:
        try:
            if self._state_path.is_file():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                self.dropped_flows = int(data.get("dropped_flows") or 0)
                self.skipped_bodies = int(data.get("skipped_bodies") or 0)
                self.deadlettered_flows = int(data.get("deadlettered_flows") or 0)
        except Exception:
            pass

    def _save_state(self) -> None:
        tmp = self.spool_dir / f"spool_state.json.{uuid.uuid4().hex[:8]}.tmp"
        payload = {
            "dropped_flows": self.dropped_flows,
            "skipped_bodies": self.skipped_bodies,
            "deadlettered_flows": self.deadlettered_flows,
        }
        try:
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._state_path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def prepare_item(self, item: dict[str, Any], req_raw: bytes, res_raw: bytes) -> dict[str, Any]:
        """Apply body capture policy to raw bodies before enqueueing."""
        out = dict(item)
        req_headers = out.get("req_headers") or {}
        res_headers = out.get("res_headers") or {}
        path = str(out.get("path") or "/")
        req_send, req_trunc, req_skip, req_size, req_sha = self.body_policy.process(req_raw, req_headers, path)
        res_send, res_trunc, res_skip, res_size, res_sha = self.body_policy.process(res_raw, res_headers, path)

        out.pop("req_body_b64", None)
        out.pop("res_body_b64", None)
        out["req_body"] = req_send.decode("utf-8", errors="replace") if req_send else ""
        out["res_body"] = res_send.decode("utf-8", errors="replace") if res_send else ""
        out["req_truncated"] = bool(req_trunc)
        out["res_truncated"] = bool(res_trunc)
        # Binary bodies (non-UTF-8) are base64 encoded when they exceed plain text safety.
        if req_send and any(b < 9 or (13 < b < 32) or b == 0 for b in req_send[:512]):
            import base64

            out.pop("req_body", None)
            out["req_body_b64"] = base64.b64encode(req_send).decode("ascii")
        if res_send and any(b < 9 or (13 < b < 32) or b == 0 for b in res_send[:512]):
            import base64

            out.pop("res_body", None)
            out["res_body_b64"] = base64.b64encode(res_send).decode("ascii")
        out["proxy_meta"] = {
            "req_full_bytes": req_size,
            "res_full_bytes": res_size,
            "req_sha256": req_sha,
            "res_sha256": res_sha,
            "body_skipped": bool(req_skip or res_skip),
        }
        with self._lock:
            if req_skip:
                self.skipped_bodies += 1
            if res_skip:
                self.skipped_bodies += 1
            self._save_state()
        return out

    def record_prepared(self, item: dict[str, Any]) -> None:
        with self._lock:
            self._queue.append(item)
            self._queue_est_bytes += len(json.dumps(item, default=str))
            should_wake = len(self._queue) >= self.batch_max_flows or self._queue_est_bytes >= self.batch_max_bytes
        if should_wake and self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._wake_event.set)

    def record(self, item: dict[str, Any]) -> None:
        """Enqueue an already-prepared item (or raw string fields without binary bodies)."""
        with self._lock:
            self._queue.append(item)
            self._queue_est_bytes += len(json.dumps(item, default=str))
            should_wake = len(self._queue) >= self.batch_max_flows or self._queue_est_bytes >= self.batch_max_bytes
        if should_wake and self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._wake_event.set)

    def _spool_files(self) -> list[Path]:
        return sorted(p for p in self.spool_dir.glob("batch-*.json") if p.is_file())

    def _write_spool_file(self, items: list[dict[str, Any]]) -> Path:
        path = self.spool_dir / f"batch-{time.time_ns()}-{uuid.uuid4().hex[:8]}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, default=str), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return path

    def _enforce_spool_cap(self, protected: set[Path] | None = None) -> int:
        protected = protected or set()
        files = self._spool_files()
        sizes = {p: p.stat().st_size for p in files if p.exists()}
        total = sum(sizes.values())
        dropped = 0
        for p in files:
            if total <= self.max_spool_bytes:
                break
            if p in protected or not p.exists():
                continue
            try:
                items = json.loads(p.read_text(encoding="utf-8"))
                count = len(items) if isinstance(items, list) else 1
            except Exception:
                count = 1
            size = sizes.get(p, p.stat().st_size if p.exists() else 0)
            p.unlink(missing_ok=True)
            total -= size
            self.dropped_flows += count
            dropped += count
        if dropped:
            self._save_state()
            logger.warning("proxy spool over cap: dropped %s oldest flows (dropped_flows=%s)", dropped, self.dropped_flows)
        return dropped

    def _drain_queue_to_spool(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    return
                batch: list[dict[str, Any]] = []
                size_est = 0
                while self._queue and len(batch) < self.batch_max_flows:
                    item = self._queue[0]
                    item_size = len(json.dumps(item, default=str))
                    if batch and size_est + item_size > self.batch_max_bytes:
                        break
                    self._queue.popleft()
                    batch.append(item)
                    size_est += item_size
                self._queue_est_bytes = max(0, self._queue_est_bytes - size_est)
            path = self._write_spool_file(batch)
            self._enforce_spool_cap(protected={path})

    async def _send_batch(self, items: list[dict[str, Any]]) -> tuple[bool, bool]:
        """Return (sent_ok, permanent_failure)."""
        try:
            if self.sender is not None:
                res = self.sender(items)
                if asyncio.iscoroutine(res):
                    res = await res
                if isinstance(res, int):
                    ok = 200 <= res < 300
                    perm = res == 400
                    return ok, perm
                return bool(res), False
            resp = await self._http.post(
                self.ingest_url,
                json={"batch": items},
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                timeout=15.0,
            )
            ok = 200 <= resp.status_code < 300
            perm = resp.status_code == 400
            return ok, perm
        except Exception as exc:
            logger.debug("proxy ingest post failed: %s", type(exc).__name__)
            return False, False

    async def flush_once(self, *, force_all: bool = False, max_files_per_tick: int = 5) -> dict[str, Any]:
        with self._lock:
            self._drain_queue_to_spool()
            files = self._spool_files()

        processed = 0
        for path in files:
            if not force_all and processed >= max_files_per_tick:
                break
            if not path.exists():
                continue
            try:
                items = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                path.unlink(missing_ok=True)
                continue
            ok, perm = await self._send_batch(items if isinstance(items, list) else [])
            processed += 1
            if ok:
                path.unlink(missing_ok=True)
                with self._lock:
                    self.sent_flows += len(items) if isinstance(items, list) else 0
                    self.batches_sent += 1
            elif perm:
                # Poison batch: move to deadletter so it never starves later flows.
                self.dead_dir.mkdir(parents=True, exist_ok=True)
                target = self.dead_dir / path.name
                os.replace(path, target)
                with self._lock:
                    self.deadlettered_flows += len(items) if isinstance(items, list) else 0
                    self._save_state()
            else:
                break

        remaining = self._spool_files()
        return {
            "sent_flows": self.sent_flows,
            "pending_files": len(remaining),
            "queued": len(self._queue),
            "dropped_flows": self.dropped_flows,
        }

    def stats(self) -> dict[str, Any]:
        files = self._spool_files()
        total_bytes = sum(p.stat().st_size for p in files if p.exists())
        return {
            "queued": len(self._queue),
            "spool_files": len(files),
            "pending_files": len(files),
            "spool_bytes": total_bytes,
            "max_spool_bytes": self.max_spool_bytes,
            "sent_flows": self.sent_flows,
            "dropped_flows": self.dropped_flows,
            "skipped_bodies": self.skipped_bodies,
            "deadlettered_flows": self.deadlettered_flows,
            "batches_sent": self.batches_sent,
        }

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.flush_interval_s)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            await self.flush_once()

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run(), name="mendicant-proxy-spool")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15.0)
            except Exception:
                pass
            self._task = None
        try:
            await self.flush_once(force_all=True)
        except Exception:
            pass
        if not self._external_http:
            await self._http.aclose()

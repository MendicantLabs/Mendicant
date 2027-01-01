"""First-run setup token bootstrap and restart state recovery helpers (M1)."""

from __future__ import annotations

import hmac
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url

from mendicant.db.base import default_data_dir
from mendicant.db.models import (
    AdminUser,
    AppSetting,
    ChatRun,
    Engagement,
    Intent,
    OversightMessage,
    WorkerDirective,
    WorkerRuntime,
)
from mendicant.db.recovery import RECOVERY_NOTE
from mendicant.db.tx import run_read_tx, run_write_tx
from mendicant.events.outbox import record_event
from mendicant.security.passwords import generate_token, hash_token

SETUP_TOKEN_HASH_KEY = "setup_token_hash"
SETUP_TOKEN_EXPIRES_KEY = "setup_token_expires_at"
SETUP_TOKEN_TTL = timedelta(hours=24)
CHAT_INTERRUPT_NOTE = "process restarted; run interrupted and not replayed"


def get_data_dir_from_session_factory(session_factory: Any) -> Path:
    """Resolve directory beside the SQLite DB so parallel test DBs never collide."""
    bind = None
    kw = getattr(session_factory, "kw", None)
    if isinstance(kw, dict):
        bind = kw.get("bind")
    url = getattr(bind, "url", None)
    database = getattr(url, "database", None)
    if database and database != ":memory:":
        return Path(database).expanduser().resolve().parent
    return default_data_dir()


def _write_token_file(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    return path


async def _admin_exists(session_factory: Any) -> bool:
    async def _q(session):
        return int((await session.execute(select(func.count()).select_from(AdminUser))).scalar_one()) > 0

    return await run_read_tx(session_factory, _q)


async def _read_token_settings(session_factory: Any) -> tuple[str | None, str | None]:
    async def _q(session):
        rows = (
            await session.execute(
                select(AppSetting).where(AppSetting.key.in_([SETUP_TOKEN_HASH_KEY, SETUP_TOKEN_EXPIRES_KEY]))
            )
        ).scalars().all()
        values: dict[str, Any] = {}
        for row in rows:
            payload = row.value_json if isinstance(row.value_json, dict) else {}
            values[row.key] = payload.get("v")
        return values.get(SETUP_TOKEN_HASH_KEY), values.get(SETUP_TOKEN_EXPIRES_KEY)

    return await run_read_tx(session_factory, _q)


async def _store_token_hash(session_factory: Any, token: str, expires_at: datetime) -> None:
    digest = hash_token(token)
    expires_iso = expires_at.isoformat()

    async def _tx(session):
        for key, val, secret in (
            (SETUP_TOKEN_HASH_KEY, digest, True),
            (SETUP_TOKEN_EXPIRES_KEY, expires_iso, False),
        ):
            row = await session.get(AppSetting, key)
            if row is None:
                session.add(AppSetting(key=key, value_json={"v": val}, is_secret=secret))
            else:
                row.value_json = {"v": val}
                row.is_secret = secret

    await run_write_tx(session_factory, _tx)


async def ensure_setup_token(session_factory: Any, data_dir: Path | None = None) -> Path:
    """Ensure an unexpired setup token exists for an uninitialized instance.

    Idempotent across restarts: when the existing token file's SHA-256 matches
    the unexpired DB hash, the existing plaintext is kept untouched.
    """
    directory = Path(data_dir) if data_dir is not None else get_data_dir_from_session_factory(session_factory)
    token_path = directory / "setup_token.txt"
    if await _admin_exists(session_factory):
        return token_path

    stored_hash, expires_raw = await _read_token_settings(session_factory)
    now = datetime.now(timezone.utc)
    if stored_hash and expires_raw:
        try:
            expires_at = datetime.fromisoformat(expires_raw)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
        except ValueError:
            expires_at = now - timedelta(seconds=1)
        if expires_at > now and token_path.is_file():
            file_token = token_path.read_text(encoding="utf-8").strip()
            if file_token and hmac.compare_digest(hash_token(file_token), stored_hash):
                try:
                    os.chmod(token_path, 0o600)
                except OSError:
                    pass
                return token_path

    env_token = os.environ.get("MENDICANT_SETUP_TOKEN", "").strip()
    token = env_token if (env_token and not stored_hash) else generate_token(32)
    await _store_token_hash(session_factory, token, now + SETUP_TOKEN_TTL)
    return _write_token_file(token_path, token)


async def regenerate_setup_token(session_factory: Any, data_dir: Path | None = None) -> Path:
    """Force a fresh setup token before setup completes; refuse once admin exists."""
    if await _admin_exists(session_factory):
        raise ValueError("setup already completed; cannot regenerate setup token")
    directory = Path(data_dir) if data_dir is not None else get_data_dir_from_session_factory(session_factory)
    token = generate_token(32)
    await _store_token_hash(session_factory, token, datetime.now(timezone.utc) + SETUP_TOKEN_TTL)
    return _write_token_file(directory / "setup_token.txt", token)


async def recover_platform_state(session_factory: Any) -> dict[str, int]:
    """Interrupt stale running work in ONE short write tx; never requeue or replay.

    Called by the ``serve`` entrypoint (wired by lead), never automatically from
    ``create_app`` lifespan so parallel test apps on a shared SQLite file cannot
    interrupt a sibling server's live runs.
    """
    now = datetime.now(timezone.utc)

    async def _tx(session):
        chat_res = await session.execute(
            update(ChatRun)
            .where(ChatRun.status.in_(("queued", "running")))
            .values(status="interrupted", finished_at=now, error=CHAT_INTERRUPT_NOTE)
        )
        intent_res = await session.execute(
            update(Intent)
            .where(Intent.status == "running")
            .values(
                status="interrupted",
                finished_at=now,
                error=RECOVERY_NOTE,
                state_version=Intent.state_version + 1,
            )
        )
        eng_res = await session.execute(
            update(Engagement)
            .where(Engagement.status.in_(("starting", "running", "pausing")))
            .values(
                status="interrupted",
                status_reason="process_restarted",
                state_version=Engagement.state_version + 1,
            )
        )
        from mendicant.db.models import FindingRetest

        retest_res = await session.execute(
            update(FindingRetest)
            .where(FindingRetest.status == "running")
            .values(status="failed", finished_at=now, notes="process restarted; retest not replayed")
        )
        oversight_res = await session.execute(
            update(OversightMessage)
            .where(
                OversightMessage.role == "user",
                OversightMessage.delivery_status == "processing",
            )
            .values(
                delivery_status="failed",
                status_detail="interrupted_by_restart",
                updated_at=now,
            )
        )
        unfinished_directives = list(
            (
                await session.execute(
                    select(WorkerDirective.id, WorkerDirective.operator_message_id).where(
                        WorkerDirective.state.in_(("queued", "consumed"))
                    )
                )
            ).all()
        )
        if unfinished_directives:
            await session.execute(
                update(OversightMessage)
                .where(
                    OversightMessage.id.in_(
                        [row.operator_message_id for row in unfinished_directives]
                    )
                )
                .values(
                    delivery_status="expired",
                    status_detail="process_restarted",
                    updated_at=now,
                )
            )
        directive_res = await session.execute(
            update(WorkerDirective)
            .where(WorkerDirective.state.in_(("queued", "consumed")))
            .values(
                state="expired", status_detail="process_restarted", updated_at=now
            )
        )
        runtime_res = await session.execute(
            update(WorkerRuntime)
            .where(WorkerRuntime.status.not_in(("stopped", "disconnected")))
            .values(
                status="disconnected", current_intent_id=None, updated_at=now
            )
        )
        counts = {
            "chat_runs": int(chat_res.rowcount or 0),
            "engagements": int(eng_res.rowcount or 0),
            "intents": int(intent_res.rowcount or 0),
            "finding_retests": int(retest_res.rowcount or 0),
            "oversight_messages": int(oversight_res.rowcount or 0),
            "worker_directives": int(directive_res.rowcount or 0),
            "worker_runtimes": int(runtime_res.rowcount or 0),
        }
        if sum(counts.values()) > 0:
            await record_event(
                session,
                "system.recovered",
                actor="system",
                payload=counts,
            )
        return counts

    counts = await run_write_tx(session_factory, _tx)
    return {
        **counts,
        "chat_runs_interrupted": counts["chat_runs"],
        "engagements_paused_or_interrupted": counts["engagements"],
        "intents_interrupted": counts["intents"],
        "oversight_messages_failed": counts["oversight_messages"],
        "worker_directives_expired": counts["worker_directives"],
        "worker_runtimes_disconnected": counts["worker_runtimes"],
    }


def database_path_from_session_factory(session_factory: Any) -> Path | None:
    """Return resolved SQLite file path for backup/version helpers."""
    bind = (getattr(session_factory, "kw", None) or {}).get("bind")
    url = getattr(bind, "url", None)
    if url is None:
        return None
    try:
        parsed = make_url(str(url))
    except Exception:  # noqa: BLE001
        return None
    db = parsed.database
    if not db or db == ":memory:":
        return None
    return Path(db).expanduser().resolve()

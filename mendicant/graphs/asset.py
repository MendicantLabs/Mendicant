"""Asset graph canonicalization and idempotent node/edge writes (PRD 7.5).

Canonical URL rule: scheme and IDNA hostname lowercase, default ports stripped,
userinfo dropped, path case preserved, and a bare-origin trailing slash removed
(``http://Example.com:80/`` -> ``http://example.com``) while query strings stay.
"""

from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mendicant.db.models import ASSET_NODE_TYPES, AssetEdge, AssetNode, EngagementAsset
from mendicant.events.outbox import record_event

_DOMAIN_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _domain_norm(raw: str, *, allow_single_label: bool) -> str:
    value = raw.strip()
    if not value or any(ch.isspace() for ch in value) or "/" in value:
        raise ValueError(f"invalid domain value: {raw!r}")
    ascii_name = value.encode("idna").decode("ascii").lower()
    if ascii_name.endswith("."):
        ascii_name = ascii_name[:-1]
    if not ascii_name or len(ascii_name) > 253:
        raise ValueError(f"invalid domain value: {raw!r}")
    labels = ascii_name.split(".")
    if not allow_single_label and len(labels) < 2:
        raise ValueError(f"domain must contain a label and suffix: {raw!r}")
    for label in labels:
        if not _DOMAIN_LABEL.match(label):
            raise ValueError(f"invalid domain label in {raw!r}")
    return ascii_name


def _canon_host(raw: str) -> str:
    value = raw.strip().strip("[]")
    try:
        addr = ipaddress.ip_address(value)
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr)
    except ValueError:
        return _domain_norm(raw, allow_single_label=True)


def _canon_url(raw: str) -> str:
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid URL: {raw!r}") from exc
    if not parts.scheme or not host:
        raise ValueError(f"URL requires scheme and hostname: {raw!r}")
    scheme = parts.scheme.lower()
    try:
        ip = ipaddress.ip_address(host)
        mapped = getattr(ip, "ipv4_mapped", None)
        canon_host = str(mapped if mapped is not None else ip)
        if ":" in canon_host:
            canon_host = f"[{canon_host}]"
    except ValueError:
        canon_host = _domain_norm(host, allow_single_label=True)
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        if port < 1 or port > 65535:
            raise ValueError(f"invalid URL port: {port}")
        netloc = f"{canon_host}:{port}"
    else:
        netloc = canon_host
    path = parts.path or ""
    if path == "/":
        path = ""
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def normalize_asset(node_type: str, raw_value: str) -> str:
    if node_type not in ASSET_NODE_TYPES:
        raise ValueError(f"unknown asset node type: {node_type!r}")
    if raw_value is None or not str(raw_value).strip():
        raise ValueError("asset value must not be empty")
    value = str(raw_value).strip()

    if node_type == "ip":
        if "/" in value:
            return str(ipaddress.ip_network(value, strict=False))
        addr = ipaddress.ip_address(value.strip("[]"))
        mapped = getattr(addr, "ipv4_mapped", None)
        return str(mapped if mapped is not None else addr)

    if node_type in ("domain", "root_domain", "subdomain"):
        return _domain_norm(value, allow_single_label=False)

    if node_type == "host":
        return _canon_host(value)

    if node_type in ("url", "endpoint") or (node_type in ("service", "app") and "://" in value):
        if value.startswith(("http://", "https://")) or "://" in value:
            return _canon_url(value)
        if node_type == "url":
            raise ValueError(f"URL asset must include scheme: {value!r}")

    if node_type == "port":
        if ":" in value or value.startswith("["):
            host_part, sep, port_part = value.rpartition(":")
            host_part = host_part.strip("[]")
            if not sep or not port_part.isdigit():
                raise ValueError(f"invalid host:port value: {value!r}")
            port = int(port_part)
            if not 1 <= port <= 65535:
                raise ValueError(f"port out of range: {port}")
            return f"{_canon_host(host_part)}:{port}"
        if not value.isdigit():
            raise ValueError(f"port value must be numeric: {value!r}")
        port = int(value)
        if not 1 <= port <= 65535:
            raise ValueError(f"port out of range: {port}")
        return str(port)

    if "/" in value and node_type not in ("service", "app"):
        return str(ipaddress.ip_network(value, strict=False))

    if node_type in ("service", "app"):
        return "".join(value.lower().split())

    return value


async def upsert_asset(
    session: AsyncSession,
    node_type: str,
    value: str,
    *,
    company: str = "",
    metadata: dict | None = None,
    in_scope: bool = True,
    source_intent_id: str | None = None,
    engagement_id: str | None = None,
    anchor_to_engagement: bool = True,
) -> AssetNode:
    if node_type == "credential" or node_type not in ASSET_NODE_TYPES:
        raise ValueError(f"unknown asset node type: {node_type!r}")
    canonical = normalize_asset(node_type, value)
    raw_value = str(value).strip()
    meta_in = dict(metadata or {})
    meta_insert = {**meta_in, "raw_value": raw_value}
    meta_update_json = json.dumps({k: v for k, v in meta_in.items() if k != "raw_value"})
    now = datetime.now(timezone.utc)

    node_meta_col = AssetNode.__table__.c.metadata
    stmt = sqlite_insert(AssetNode).values(
        company=company or "",
        node_type=node_type,
        value=canonical,
        metadata=meta_insert,
        in_scope=bool(in_scope),
        source_intent_id=source_intent_id,
        last_seen_at=now,
    )
    set_values: dict[str, Any] = {
        "metadata": func.json_patch(node_meta_col, literal(meta_update_json)),
        "last_seen_at": now,
        "in_scope": bool(in_scope),
    }
    if source_intent_id is not None:
        set_values["source_intent_id"] = stmt.excluded.source_intent_id
    stmt = stmt.on_conflict_do_update(
        index_elements=["company", "node_type", "value"],
        set_=set_values,
    ).returning(AssetNode.id)
    node_id = (await session.execute(stmt)).scalar_one()
    node = (
        await session.execute(
            select(AssetNode).where(AssetNode.id == node_id).execution_options(populate_existing=True)
        )
    ).scalar_one()

    if engagement_id and anchor_to_engagement:
        ea_stmt = (
            sqlite_insert(EngagementAsset)
            .values(
                engagement_id=engagement_id,
                asset_node_id=node.id,
                source="agent",
                in_scope=bool(in_scope),
                first_seen_at=now,
            )
            .on_conflict_do_update(
                index_elements=["engagement_id", "asset_node_id"],
                set_={"in_scope": bool(in_scope), "source": "agent"},
            )
        )
        await session.execute(ea_stmt)

    await record_event(
        session,
        "asset.upserted",
        engagement_id=engagement_id,
        payload={
            "asset_id": node.id,
            "node_type": node_type,
            "value": canonical,
            "company": company or "",
            "in_scope": bool(in_scope),
        },
    )
    _ = (node.id, node.value, node.metadata_json)
    return node


async def link_asset_edge(
    session: AsyncSession,
    src_id: str,
    dst_id: str,
    edge_type: str,
    *,
    company: str = "",
    metadata: dict | None = None,
) -> AssetEdge:
    src = await session.get(AssetNode, src_id)
    dst = await session.get(AssetNode, dst_id)
    if src is None or dst is None:
        raise ValueError(f"asset edge endpoint missing: {src_id!r} -> {dst_id!r}")
    if not edge_type or not edge_type.strip():
        raise ValueError("edge_type must not be empty")
    edge_type = edge_type.strip()[:64]
    meta = dict(metadata or {})
    edge_meta_col = AssetEdge.__table__.c.metadata
    stmt = sqlite_insert(AssetEdge).values(
        src_id=src_id, dst_id=dst_id, edge_type=edge_type, metadata=meta, company=company or ""
    )
    stmt = (
        stmt.on_conflict_do_update(
            index_elements=["src_id", "dst_id", "edge_type"],
            set_={"metadata": func.json_patch(edge_meta_col, stmt.excluded.metadata)},
        )
        .returning(AssetEdge.id)
    )
    edge_id = (await session.execute(stmt)).scalar_one()
    edge = (
        await session.execute(
            select(AssetEdge).where(AssetEdge.id == edge_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    _ = (edge.id, edge.src_id, edge.dst_id, edge.edge_type)
    return edge

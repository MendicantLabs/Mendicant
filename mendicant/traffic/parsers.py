"""Safe parsers for Nmap XML, Burp XML, nuclei JSONL, CSV, and JSON inputs.

XML parsing uses defusedxml exclusively. XML files are parsed completely in
memory before any database write so XXE/malformed documents commit zero rows.
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError as ET_ParseError

import defusedxml.ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

SUPPORTED_FORMATS = frozenset({"nmap_xml", "burp_xml", "nuclei_jsonl", "csv", "json"})


@dataclass
class ParseResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    links: list[tuple[str, str, str]] = field(default_factory=list)

    def __iter__(self):
        yield self.records
        yield self.warnings


def _key(node_type: str, value: str) -> str:
    return f"{node_type}|{str(value).strip()}"


def _rec(node_type: str, value: Any, *, metadata: dict | None = None, company: str = "") -> dict[str, Any]:
    text = str(value or "").strip()
    return {
        "key": _key(node_type, text),
        "node_type": node_type,
        "value": text,
        "metadata": dict(metadata or {}),
        "company": company or "",
    }


def _xml_root(content: bytes | str):
    try:
        return DefusedET.fromstring(content)
    except (DefusedXmlException, ET_ParseError, ValueError, TypeError) as exc:
        raise ValueError("unsafe or malformed XML") from exc


def _decode_burp_path(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return "/"
    if text.startswith("/"):
        return text
    compact = "".join(text.split())
    if compact and all(c.isalnum() or c in "+/=" for c in compact) and len(compact) % 4 == 0:
        try:
            decoded = base64.b64decode(compact, validate=True).decode("utf-8")
            if decoded.startswith("/") and "\x00" not in decoded:
                return decoded
        except (binascii.Error, UnicodeDecodeError, ValueError):
            pass
    return text if text.startswith("/") else "/" + text


def parse_nmap_xml(content: bytes | str) -> ParseResult:
    root = _xml_root(content)
    result = ParseResult()
    for h_idx, host in enumerate(root.findall(".//host")):
        addresses = []
        hostnames = []
        for addr in host.findall("address"):
            atype = (addr.get("addrtype") or "").lower()
            val = (addr.get("addr") or "").strip()
            if atype in ("ipv4", "ipv6") and val:
                addresses.append(val)
                result.records.append(_rec("ip", val, metadata={"source": "nmap_xml"}))
        for hn in host.findall("hostname"):
            name = (hn.get("name") or "").strip()
            if name:
                hostnames.append(name)
                ntype = "domain" if "." in name and ":" not in name else "host"
                result.records.append(_rec(ntype, name, metadata={"source": "nmap_xml"}))
        primary_host = hostnames[0] if hostnames else (addresses[0] if addresses else "")
        for name in hostnames:
            name_key = _key("domain", name) if ("." in name and ":" not in name) else _key("host", name)
            for ip in addresses:
                result.links.append((name_key, _key("ip", ip), "resolves_to"))
        for port_el in host.findall(".//ports/port"):
            state_el = port_el.find("state")
            state = state_el.get("state") if state_el is not None else None
            if state != "open":
                continue
            portid = (port_el.get("portid") or "").strip()
            proto = (port_el.get("protocol") or "tcp").strip().lower()
            if not portid.isdigit():
                result.warnings.append(f"nmap host {h_idx}: non-numeric portid skipped")
                continue
            svc_el = port_el.find("service")
            svc_name = (svc_el.get("name") or "").strip() if svc_el is not None else ""
            port_val = f"{primary_host}:{portid}" if primary_host else portid
            meta = {"protocol": proto, "port": int(portid), "state": state, "source": "nmap_xml"}
            if primary_host:
                meta["parent_host"] = primary_host
            port_rec = _rec("port", port_val, metadata=meta)
            result.records.append(port_rec)
            svc_val = svc_name or f"{proto}/{portid}"
            svc_rec = _rec("service", svc_val, metadata={"port": int(portid), "protocol": proto, "source": "nmap_xml"})
            result.records.append(svc_rec)
            for a_val in addresses:
                result.links.append((_key("ip", a_val), port_rec["key"], "has_port"))
            if not addresses and primary_host:
                host_key = _key("domain", primary_host) if ("." in primary_host and ":" not in primary_host) else _key("host", primary_host)
                result.links.append((host_key, port_rec["key"], "has_port"))
            result.links.append((port_rec["key"], svc_rec["key"], "runs_service"))
    return result


def parse_burp_xml(content: bytes | str) -> ParseResult:
    root = _xml_root(content)
    result = ParseResult()
    items = root.findall(".//item") if root.tag != "item" else [root]
    for idx, item in enumerate(items):
        host_el = item.find("host")
        host_text = (host_el.text or "").strip() if host_el is not None else ""
        host_ip = (host_el.get("ip") or "").strip() if host_el is not None else ""
        proto_el = item.find("protocol")
        scheme = ((proto_el.text or "http").strip().lower() if proto_el is not None else "http")
        if scheme not in ("http", "https"):
            scheme = "https" if scheme == "https" else "http"
        port_el = item.find("port")
        try:
            port = int((port_el.text or "").strip()) if port_el is not None else (443 if scheme == "https" else 80)
        except ValueError:
            result.warnings.append(f"burp item {idx}: invalid port skipped")
            continue
        if not (1 <= port <= 65535):
            result.warnings.append(f"burp item {idx}: port out of range skipped")
            continue
        path = _decode_burp_path((item.find("path").text or "") if item.find("path") is not None else "/")
        host_name = host_text or host_ip
        if not host_name:
            result.warnings.append(f"burp item {idx}: missing host skipped")
            continue
        try:
            ipaddress_test = host_name
            import ipaddress

            ipaddress.ip_address(ipaddress_test)
            host_ntype = "ip"
        except ValueError:
            host_ntype = "domain"
        netloc = host_name if port == (443 if scheme == "https" else 80) else f"{host_name}:{port}"
        url_val = f"{scheme}://{netloc}{path}"
        host_rec = _rec(host_ntype, host_name, metadata={"source": "burp_xml", "ip": host_ip})
        url_rec = _rec("url", url_val, metadata={"source": "burp_xml", "status": (item.findtext("status") or None)})
        result.records.append(host_rec)
        result.records.append(url_rec)
        result.links.append((host_rec["key"], url_rec["key"], "serves"))
        if host_ip and host_ntype != "ip":
            ip_rec = _rec("ip", host_ip, metadata={"source": "burp_xml"})
            result.records.append(ip_rec)
            result.links.append((host_rec["key"], ip_rec["key"], "resolves_to"))
    return result


def _record_from_mapping(obj: dict, *, company: str = "", source: str = "") -> list[tuple[dict, str | None]]:
    out: list[tuple[dict, str | None]] = []
    node_type = obj.get("node_type") or obj.get("type") or obj.get("asset_type")
    value = obj.get("value")
    meta = dict(obj.get("metadata") or {})
    for k, v in obj.items():
        if k not in ("node_type", "type", "asset_type", "value", "metadata", "links", "company") and isinstance(v, (str, int, float, bool)):
            meta.setdefault(k, v)
    comp = company or str(obj.get("company") or "")
    if node_type and value is not None and str(value).strip():
        out.append((_rec(str(node_type), value, metadata=meta, company=comp), None))
        return out

    matched = obj.get("matched-at") or obj.get("matched_at")
    host = obj.get("host") or obj.get("domain")
    url_val = obj.get("url") or (matched if isinstance(matched, str) and "://" in matched else None)
    ip_val = obj.get("ip")
    if isinstance(host, str) and "://" in host and not url_val:
        url_val = host
    parent_key = None
    if url_val and str(url_val).strip():
        rec = _rec("url", url_val, metadata={**meta, "source": source} if source else meta, company=comp)
        out.append((rec, None))
        parent_key = rec["key"]
    if host and str(host).strip():
        htext = str(host).strip()
        if "://" in htext:
            try:
                htext = urlsplit(htext).hostname or htext
            except ValueError:
                pass
        ntype = "domain" if any(ch.isalpha() for ch in htext) else "ip"
        rec = _rec(ntype, htext, metadata=meta, company=comp)
        out.append((rec, None))
        if parent_key:
            out.append((rec, "link_to_first"))
        else:
            parent_key = rec["key"]
    if ip_val and str(ip_val).strip() and str(ip_val).strip() != str(host or "").strip():
        rec = _rec("ip", ip_val, metadata=meta, company=comp)
        out.append((rec, None))
    elif obj.get("port") and not url_val:
        rec = _rec("port", obj.get("port"), metadata=meta, company=comp)
        out.append((rec, None))
    return out


def parse_nuclei_jsonl(content: bytes | str) -> ParseResult:
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
    result = ParseResult()
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            result.warnings.append(f"line {lineno}: invalid JSON ({exc.msg})")
            continue
        if not isinstance(obj, dict):
            result.warnings.append(f"line {lineno}: expected JSON object")
            continue
        pairs = _record_from_mapping(obj, source="nuclei_jsonl")
        if not pairs:
            result.warnings.append(f"line {lineno}: no asset host/ip/url fields")
            continue
        first_key = None
        for rec, link_flag in pairs:
            result.records.append(rec)
            if link_flag is None and first_key is None:
                first_key = rec["key"]
            elif link_flag == "link_to_first" and first_key:
                result.links.append((first_key, rec["key"], "serves"))
        info = obj.get("info") if isinstance(obj.get("info"), dict) else {}
        severity = info.get("severity")
        if severity and result.records:
            for rec in pairs:
                rec[0]["metadata"]["severity"] = severity
    return result


def parse_csv(content: bytes | str) -> ParseResult:
    text = content.decode("utf-8-sig", errors="replace") if isinstance(content, bytes) else str(content)
    result = ParseResult()
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    for idx, row in enumerate(reader, start=1):
        if not row or not any((v or "").strip() for v in row.values() if isinstance(v, str)):
            continue
        clean_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
        pairs = _record_from_mapping(clean_row)
        if clean_row.get("port") and clean_row.get("host") and not clean_row.get("url"):
            port_rec = _rec("port", f"{clean_row['host']}:{clean_row['port']}", metadata=clean_row)
            pairs.append((port_rec, None))
        if not pairs:
            result.warnings.append(f"csv row {idx}: no recognized asset columns")
            continue
        keys = []
        for rec, _flag in pairs:
            result.records.append(rec)
            if rec["key"] not in keys:
                keys.append(rec["key"])
        for other in keys[1:]:
            result.links.append((keys[0], other, "related_to"))
    return result


def parse_json(content: bytes | str | list | dict) -> ParseResult:
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    try:
        data = json.loads(content) if isinstance(content, str) else content
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc.msg}") from exc
    if isinstance(data, dict):
        for key in ("assets", "results", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    if not isinstance(data, list):
        raise ValueError("JSON asset import expects a list or an object containing assets/results/items")
    result = ParseResult()
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            result.warnings.append(f"json item {idx}: expected object")
            continue
        pairs = _record_from_mapping(item)
        if not pairs:
            result.warnings.append(f"json item {idx}: no asset value")
            continue
        keys = []
        for rec, link_flag in pairs:
            result.records.append(rec)
            if link_flag == "link_to_first" and keys:
                result.links.append((keys[0], rec["key"], "related_to"))
            keys.append(rec["key"])
        explicit_links = item.get("links")
        if isinstance(explicit_links, list):
            for link in explicit_links:
                if isinstance(link, (list, tuple)) and len(link) == 3:
                    result.links.append((str(link[0]), str(link[1]), str(link[2])))
    return result


def sniff_format(content: bytes | str, filename: str = "") -> str | None:
    head = content[:2048].decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)[:2048]
    stripped = head.lstrip()
    fname = filename.lower()
    if "<nmaprun" in stripped[:500]:
        return "nmap_xml"
    if stripped.startswith("<") and ("<items" in stripped or "<item>" in stripped):
        return "burp_xml"
    if fname.endswith((".jsonl", ".ndjson")):
        return "nuclei_jsonl"
    if fname.endswith(".csv"):
        return "csv"
    if fname.endswith(".xml"):
        return "nmap_xml"
    if fname.endswith(".json"):
        return "json"
    if stripped.startswith("{") and "\n{" in stripped:
        return "nuclei_jsonl"
    if stripped.startswith(("[", "{")):
        return "json"
    if "," in head.splitlines()[0] if head.splitlines() else False:
        return "csv"
    return None


def parse_content(fmt: str, content: bytes | str) -> ParseResult:
    fmt = (fmt or "").strip().lower()
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"unsupported import format: {fmt!r}")
    if fmt == "nmap_xml":
        return parse_nmap_xml(content)
    if fmt == "burp_xml":
        return parse_burp_xml(content)
    if fmt == "nuclei_jsonl":
        return parse_nuclei_jsonl(content)
    if fmt == "csv":
        return parse_csv(content)
    return parse_json(content)

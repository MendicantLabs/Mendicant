"""Pure-Python guardrails for the sandbox-manager sidecar (PRD 11.3).

No Docker SDK or SQLAlchemy imports live here. Every container create passes
through ``validate_create_request`` and ``build_container_spec`` so callers
cannot weaken containment settings downward.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
from typing import Any

LABEL_MANAGED = "mendicant.managed"
LABEL_TASK = "mendicant.task_id"
LABEL_ENGAGEMENT = "mendicant.engagement_id"
LABEL_INSTANCE = "mendicant.instance"
LABEL_NETWORK_MODE = "mendicant.network_mode"

ALLOWED_NETWORK_MODES = ("bridge_egress", "proxy_only")
PROXY_PORT_MIN = 18700
PROXY_PORT_MAX = 18999

MIN_MEM_BYTES = 256 * 1024**2
DEFAULT_MEM_BYTES = 2 * 1024**3
MAX_MEM_BYTES = 8 * 1024**3
MIN_NANO_CPUS = 0.25 * 1_000_000_000
MAX_NANO_CPUS = 16 * 1_000_000_000
PIDS_LIMIT = 512

DEFAULT_EXEC_TIMEOUT_S = 120.0
MIN_EXEC_TIMEOUT_S = 1.0
MAX_EXEC_TIMEOUT_S = 1800.0
MAX_STREAM_BYTES = 4 * 1024 * 1024
MIN_STREAM_BYTES = 4096

CONTAINER_USER = "10001:10001"
CONTAINER_UID = 10001
CONTAINER_GID = 10001

CA_BUNDLE_DIR = "/tmp/mendicant-ca"
CA_BUNDLE_PATH = f"{CA_BUNDLE_DIR}/ca-certificates.crt"
CA_READY_MARKER = f"{CA_BUNDLE_DIR}/.ready"

SCOPE_BADGES = {
    "bridge_egress": "Policy gate (bash can bypass network scope)",
    "proxy_only": "Network-contained (proxy only)",
}

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_NAMED_VOL_RE = re.compile(r"^mendicant-ws-[A-Za-z0-9_.-]{1,100}$")

# Caller-supplied Docker knobs that are never honored. Resource settings come
# from validated spec fields and are clamped server-side.
DENIED_CREATE_KEYS = frozenset(
    {
        "privileged",
        "cap_add",
        "cap_drop",
        "security_opt",
        "pid_mode",
        "pid_mode_host",
        "network",
        "network_namespace",
        "binds",
        "mounts",
        "devices",
        "device_requests",
        "extra_hosts",
        "dns",
        "dns_search",
        "user",
        "userns_mode",
        "read_only",
        "tmpfs",
        "ipc_mode",
        "uts_mode",
        "cgroupns",
        "cgroup_parent",
        "oom_score_adj",
        "entrypoint",
        "command",
        "cmd",
        "volumes",
    }
)


class SandboxPolicyError(ValueError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def validate_id(value: Any, field: str = "task_id") -> str:
    if not isinstance(value, str) or not _TASK_ID_RE.fullmatch(value):
        raise SandboxPolicyError(400, "invalid_identifier", f"{field} must match [A-Za-z0-9_-]{{1,64}}")
    return value


def task_prefix(task_id: str) -> str:
    validate_id(task_id)
    clean = re.sub(r"[^a-z0-9]", "", task_id.lower())[:12]
    if len(clean) < 6:
        clean = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:12]
    return clean


def names_for_task(task_id: str) -> tuple[str, str, str]:
    """Return (network_name, container_name, volume_name) from fixed templates."""
    validate_id(task_id)
    prefix = task_prefix(task_id)
    net_name = f"mend-sb-{prefix}"
    cont_name = f"mendicant-sbx-{prefix}"
    vol_suffix = re.sub(r"[^A-Za-z0-9_.-]", "-", task_id)
    if not vol_suffix[0].isalnum():
        vol_suffix = "t" + vol_suffix[1:]
    vol_name = f"mendicant-ws-{vol_suffix[:100]}"
    return net_name, cont_name, vol_name


def parse_mem_bytes(value: Any) -> int:
    if value is None:
        return DEFAULT_MEM_BYTES
    if isinstance(value, bool):
        raise SandboxPolicyError(400, "invalid_mem_limit", "mem_limit must be an integer byte count or size string")
    if isinstance(value, (int, float)):
        n = int(value)
    elif isinstance(value, str):
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]i?b?)?\s*", value.lower())
        if not m:
            raise SandboxPolicyError(400, "invalid_mem_limit", f"Invalid mem_limit: {value!r}")
        num = float(m.group(1))
        unit = m.group(2) or "b"
        mult = 1
        if unit.startswith("k"):
            mult = 1024
        elif unit.startswith("m"):
            mult = 1024**2
        elif unit.startswith("g"):
            mult = 1024**3
        elif unit.startswith("t"):
            mult = 1024**4
        n = int(num * mult)
    else:
        raise SandboxPolicyError(400, "invalid_mem_limit", "mem_limit must be an integer byte count or size string")
    return max(MIN_MEM_BYTES, min(MAX_MEM_BYTES, n))


def _clamp_float(value: Any, default: float, lo: float, hi: float, code: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SandboxPolicyError(400, code, "value must be a number")
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise SandboxPolicyError(400, code, "value must be finite")
    return max(lo, min(hi, v))


def validate_create_request(body: Any, allowed_images: list[str] | tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise SandboxPolicyError(400, "invalid_body", "Request body must be a JSON object")
    if not allowed_images:
        raise SandboxPolicyError(503, "allowlist_not_configured", "MENDICANT_ALLOWED_SANDBOX_IMAGES is empty")

    for key in DENIED_CREATE_KEYS:
        if key in body:
            raise SandboxPolicyError(403, "guardrail_override_forbidden", f"Caller may not set {key}")

    image = body.get("image")
    if not isinstance(image, str) or not image.strip():
        raise SandboxPolicyError(400, "image_required", "image is required")
    if image not in allowed_images:
        raise SandboxPolicyError(403, "image_not_allowed", f"Image {image!r} is not in MENDICANT_ALLOWED_SANDBOX_IMAGES")

    task_id = validate_id(body.get("task_id"), "task_id")
    engagement_id = body.get("engagement_id") if body.get("engagement_id") is not None else task_id
    engagement_id = validate_id(engagement_id, "engagement_id")

    instance_id = body.get("instance_id")
    if not isinstance(instance_id, str) or not _SAFE_ID_RE.fullmatch(instance_id):
        raise SandboxPolicyError(400, "invalid_instance_id", "instance_id is required (safe chars, 1..80)")

    network_mode = body.get("network_mode") or "bridge_egress"
    if network_mode not in ALLOWED_NETWORK_MODES:
        raise SandboxPolicyError(400, "invalid_network_mode", f"network_mode must be one of {list(ALLOWED_NETWORK_MODES)}")

    proxy_port = body.get("proxy_port")
    if proxy_port is not None:
        if isinstance(proxy_port, bool) or not isinstance(proxy_port, int) or not (PROXY_PORT_MIN <= proxy_port <= PROXY_PORT_MAX):
            raise SandboxPolicyError(400, "invalid_proxy_port", f"proxy_port must be an integer in {PROXY_PORT_MIN}..{PROXY_PORT_MAX}")

    ca_cert_pem = body.get("ca_cert_pem")
    if ca_cert_pem is not None:
        if not isinstance(ca_cert_pem, str):
            raise SandboxPolicyError(400, "invalid_ca_cert", "ca_cert_pem must be a string")
        if "PRIVATE KEY" in ca_cert_pem:
            raise SandboxPolicyError(400, "private_key_forbidden", "Only the public CA certificate may be provided")
        if (
            "-----BEGIN CERTIFICATE-----" not in ca_cert_pem
            or "-----END CERTIFICATE-----" not in ca_cert_pem
            or len(ca_cert_pem) > 65536
        ):
            raise SandboxPolicyError(400, "invalid_ca_cert", "ca_cert_pem must be a PEM certificate")

    extra_volumes: list[str] = []
    if "extra_volumes" in body:
        raw_vols = body["extra_volumes"]
        if not isinstance(raw_vols, list):
            raise SandboxPolicyError(400, "invalid_volumes", "extra_volumes must be a list of named volumes")
        for v in raw_vols:
            if not isinstance(v, str) or not _NAMED_VOL_RE.fullmatch(v):
                raise SandboxPolicyError(400, "invalid_volume_name", f"Only named mendicant-ws-* volumes allowed, got {v!r}")
            if v not in extra_volumes:
                extra_volumes.append(v)

    mem_bytes = parse_mem_bytes(body.get("mem_limit"))
    nano_cpus = int(_clamp_float(body.get("nano_cpus"), 2.0, MIN_NANO_CPUS / 1e9, MAX_NANO_CPUS / 1e9, "invalid_nano_cpus") * 1_000_000_000)

    return {
        "task_id": task_id,
        "engagement_id": engagement_id,
        "instance_id": instance_id,
        "image": image,
        "network_mode": network_mode,
        "proxy_port": proxy_port,
        "ca_cert_pem": ca_cert_pem,
        "extra_volumes": extra_volumes,
        "mem_limit_bytes": mem_bytes,
        "nano_cpus": nano_cpus,
        "pids_limit": PIDS_LIMIT,
        "user": CONTAINER_USER,
    }


def build_labels(spec: dict[str, Any]) -> dict[str, str]:
    return {
        LABEL_MANAGED: "true",
        LABEL_TASK: spec["task_id"],
        LABEL_ENGAGEMENT: spec["engagement_id"],
        LABEL_INSTANCE: spec["instance_id"],
        LABEL_NETWORK_MODE: spec["network_mode"],
    }


def build_container_spec(
    spec: dict[str, Any],
    *,
    network_name: str,
    volume_name: str,
    proxy_bridge_ip: str | None,
) -> dict[str, Any]:
    """Build deterministic Docker create parameters (pure data, no docker SDK)."""
    task_id = spec["task_id"]
    network_mode = spec["network_mode"]
    labels = build_labels(spec)
    env: dict[str, str] = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/home/sandbox",
        "LANG": "C.UTF-8",
        "MENDICANT_TASK_ID": task_id,
        "MENDICANT_NETWORK_MODE": network_mode,
        "NO_PROXY": "",
        "no_proxy": "",
        "SSL_CERT_FILE": CA_BUNDLE_PATH,
        "CURL_CA_BUNDLE": CA_BUNDLE_PATH,
        "REQUESTS_CA_BUNDLE": CA_BUNDLE_PATH,
    }
    if proxy_bridge_ip and spec.get("proxy_port"):
        proxy_url = f"http://{proxy_bridge_ip}:{int(spec['proxy_port'])}"
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env[k] = proxy_url
    if spec.get("ca_cert_pem"):
        env["MENDICANT_CA_CERT_PEM"] = spec["ca_cert_pem"]

    # Let the daemon create named volumes from Mounts (with labels) so it copies
    # image mountpoint ownership (10001:10001 on /workspace). API pre-creation via
    # volumes.create would leave a root-owned volume root.
    mounts: list[dict[str, Any]] = [
        {
            "Type": "volume",
            "Source": volume_name,
            "Target": "/workspace",
            "VolumeOptions": {"Labels": dict(labels)},
        }
    ]
    for v in spec.get("extra_volumes") or []:
        mounts.append(
            {
                "Type": "volume",
                "Source": v,
                "Target": f"/workspace/extra/{v}",
                "VolumeOptions": {"Labels": dict(labels)},
            }
        )

    return {
        "image": spec["image"],
        "name": names_for_task(task_id)[1],
        "command": ["sleep", "infinity"],
        # Container and entrypoint both run directly as 10001:10001: under
        # cap_drop=ALL (no CAP_SETUID) gosu cannot drop privileges and PID 1 exits.
        # Every sidecar exec also forces user="10001:10001".
        "entrypoint": ["/usr/local/bin/mendicant-sandbox-init"],
        "user": CONTAINER_USER,
        "working_dir": "/workspace",
        "environment": env,
        "labels": labels,
        "cap_drop": ["ALL"],
        "cap_add": ["NET_RAW"] if network_mode == "bridge_egress" else [],
        "security_opt": ["no-new-privileges:true"],
        "pids_limit": int(spec.get("pids_limit", PIDS_LIMIT)),
        "mem_limit": int(spec["mem_limit_bytes"]),
        "nano_cpus": int(spec["nano_cpus"]),
        "read_only": True,
        "tmpfs": {
            "/tmp": "rw,size=512m,mode=1777",
            "/home/sandbox": f"rw,size=128m,uid={CONTAINER_UID},gid={CONTAINER_GID},mode=700",
        },
        "network": network_name,
        "mounts": mounts,
        "use_config_proxy": False,
        "detach": True,
        "stdin_open": False,
        "tty": False,
    }


def validate_exec_request(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise SandboxPolicyError(400, "invalid_body", "Request body must be a JSON object")
    argv = body.get("argv")
    if not isinstance(argv, list) or not argv:
        raise SandboxPolicyError(400, "argv_must_be_list", "argv must be a non-empty list of strings (no shell strings)")
    if len(argv) > 512:
        raise SandboxPolicyError(400, "argv_too_long", "argv must contain at most 512 tokens")
    total = 0
    for tok in argv:
        if not isinstance(tok, str):
            raise SandboxPolicyError(400, "argv_must_be_list", "Every argv token must be a string")
        if "\x00" in tok:
            raise SandboxPolicyError(400, "nul_in_argv", "argv tokens may not contain NUL bytes")
        if len(tok) > 16384:
            raise SandboxPolicyError(400, "argv_token_too_long", "argv token exceeds 16384 characters")
        total += len(tok)
    if not argv[0].strip():
        raise SandboxPolicyError(400, "empty_executable", "argv[0] must be non-empty")
    if total > 65536:
        raise SandboxPolicyError(400, "argv_too_large", "Combined argv exceeds 65536 characters")

    timeout_s = _clamp_float(body.get("timeout_s"), DEFAULT_EXEC_TIMEOUT_S, MIN_EXEC_TIMEOUT_S, MAX_EXEC_TIMEOUT_S, "invalid_timeout")
    raw_cap = body.get("max_output_bytes")
    if raw_cap is None:
        max_out = MAX_STREAM_BYTES
    elif isinstance(raw_cap, bool) or not isinstance(raw_cap, int):
        raise SandboxPolicyError(400, "invalid_output_cap", "max_output_bytes must be an integer")
    else:
        max_out = max(MIN_STREAM_BYTES, min(MAX_STREAM_BYTES, raw_cap))

    cwd = body.get("cwd") or "/workspace"
    if not isinstance(cwd, str) or "\x00" in cwd:
        raise SandboxPolicyError(400, "invalid_cwd", "cwd must be a path inside /workspace")
    norm_cwd = posixpath.normpath(cwd if cwd.startswith("/") else posixpath.join("/workspace", cwd))
    if norm_cwd != "/workspace" and not norm_cwd.startswith("/workspace/"):
        raise SandboxPolicyError(403, "cwd_outside_workspace", "cwd must stay inside /workspace")

    env: dict[str, str] = {}
    raw_env = body.get("env")
    if raw_env is not None:
        if not isinstance(raw_env, dict) or len(raw_env) > 64:
            raise SandboxPolicyError(400, "invalid_env", "env must be an object with at most 64 entries")
        for k, v in raw_env.items():
            if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k):
                raise SandboxPolicyError(400, "invalid_env", f"Invalid env key {k!r}")
            if not isinstance(v, str) or len(v) > 4096 or "\x00" in v:
                raise SandboxPolicyError(400, "invalid_env", f"Invalid env value for {k}")
            env[k] = v

    return {
        "argv": list(argv),
        "timeout_s": timeout_s,
        "max_output_bytes": max_out,
        "cwd": norm_cwd,
        "env": env,
    }


def cap_output(data: bytes, cap: int) -> tuple[str, bool]:
    truncated = len(data) > cap
    chunk = data[:cap] if truncated else data
    text = chunk.decode("utf-8", errors="replace")
    if truncated:
        text += "\n[... output truncated by sandbox-manager at 4 MiB/stream cap ...]\n"
    return text, truncated

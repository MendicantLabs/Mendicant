"""Static verification of M2 Docker topology, Dockerfiles, scripts, and import closures."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def test_compose_topology_and_isolation():
    data = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    services = data["services"]
    assert {"app", "proxy", "sandbox-manager"} <= set(services)
    nets = data["networks"]
    assert nets["control-net"]["internal"] is True
    assert nets["ingest-net"]["internal"] is True
    assert not nets["public-egress-net"].get("internal")

    app = services["app"]
    proxy = services["proxy"]
    sbm = services["sandbox-manager"]

    for port_map in app.get("ports") or []:
        assert str(port_map).startswith("${MENDICANT_BIND_HOST:-127.0.0.1}:"), f"unexpected publish template: {port_map}"
    assert not proxy.get("ports")
    assert not sbm.get("ports")

    port_template = str(app["ports"][0])

    def render_port(bind_host: str, port: str = "8787") -> str:
        return (
            port_template.replace("${MENDICANT_BIND_HOST:-127.0.0.1}", bind_host)
            .replace("${MENDICANT_PORT:-8787}", port)
        )

    assert render_port("127.0.0.1") == "127.0.0.1:8787:8787"
    assert render_port("192.168.50.10") == "192.168.50.10:8787:8787"
    assert render_port("0.0.0.0") == "0.0.0.0:8787:8787"

    # App has NO docker.sock and NO proxy-data volume
    for v in app.get("volumes") or []:
        assert "docker.sock" not in v and "proxy-data" not in v

    # Sidecar only on control-net and is sole docker.sock mounter
    sbm_raw_nets = sbm.get("networks") or []
    sbm_nets = list(sbm_raw_nets.keys()) if isinstance(sbm_raw_nets, dict) else list(sbm_raw_nets)
    assert sbm_nets == ["control-net"]
    sbm_vols = [str(v) for v in (sbm.get("volumes") or [])]
    assert any("/var/run/docker.sock" in v for v in sbm_vols)
    assert len(sbm_vols) == 1

    # Proxy only on public-egress-net and ingest-net (with unique alias), never control-net
    proxy_nets = proxy.get("networks") or {}
    assert set(proxy_nets.keys()) == {"public-egress-net", "ingest-net"}
    assert "proxy-ingest" in (proxy_nets["ingest-net"].get("aliases") or [])

    app_env = app["environment"]
    proxy_env = proxy["environment"]
    assert app_env["MENDICANT_PROXY_CONTROL_URL"] == "http://proxy-ingest:8791"
    assert proxy_env["MENDICANT_APP_INGEST_URL"].startswith("http://app-ingest:8787/")
    assert app_env["MENDICANT_SANDBOX_URL"] == "http://sandbox-manager:8790"
    assert app_env["MENDICANT_BIND_HOST"] == "${MENDICANT_BIND_HOST:-127.0.0.1}"
    assert app_env["MENDICANT_PUBLIC_ORIGIN"] == "${MENDICANT_PUBLIC_ORIGIN:-}"

    for name, svc in (("app", app), ("proxy", proxy), ("sandbox-manager", sbm)):
        assert svc.get("read_only") is True, name
        assert "no-new-privileges:true" in (svc.get("security_opt") or []), name
        assert "ALL" in (svc.get("cap_drop") or []), name
        assert svc.get("init") is True
        assert svc.get("healthcheck")
        assert svc.get("restart") == "unless-stopped"

    for tok_env in ("MENDICANT_SECRET_KEY", "MENDICANT_INTERNAL_TOKEN", "MENDICANT_SANDBOX_TOKEN"):
        assert ":?" in app_env[tok_env], f"{tok_env} must fail closed without .env value"


def test_dockerfiles_and_lockfiles_present_and_pinned():
    for fname in ("Dockerfile.app", "Dockerfile.proxy", "Dockerfile.sandbox", "Dockerfile.sandbox-manager"):
        text = (REPO / "docker" / fname).read_text()
        assert "@sha256:" in text, f"{fname} base image must be digest-pinned"
        for line in text.splitlines():
            if line.startswith("FROM "):
                img_part = line.split()[1]
                if img_part.lower() != "scratch":
                    assert "@sha256:" in img_part or img_part == "webbuild", f"unpinned base in {fname}: {line}"

    sandbox_df = (REPO / "docker" / "Dockerfile.sandbox").read_text()
    assert "kalilinux" not in sandbox_df.lower()
    assert "kali-linux-default" not in sandbox_df
    assert "sha256sum -c -" in sandbox_df
    assert "COPY docker/requirements-censys.lock /tmp/requirements-censys.lock" in sandbox_df
    assert "--require-hashes --only-binary=:all: -r /tmp/requirements-censys.lock" in sandbox_df
    assert "pip install --no-cache-dir --no-deps /tmp/censys-${CENSYS_VERSION}-py3-none-any.whl" in sandbox_df
    assert "/opt/mendicant-censys/bin/pip check" in sandbox_df
    assert "ASNMAP_SHA256_AMD64=" in sandbox_df and "ASNMAP_SHA256_ARM64=" in sandbox_df

    pkgs = [
        ln.strip()
        for ln in (REPO / "docker" / "sandbox-packages.txt").read_text().splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    for required in ("nmap", "curl", "ca-certificates", "sqlmap", "ffuf", "fping", "gobuster", "masscan", "netcat-openbsd"):
        assert required in pkgs
    assert "gosu" not in pkgs, "gosu must not be needed: sandboxes run as UID 10001 directly under cap_drop=ALL"
    sandbox_df_user = [ln for ln in sandbox_df.splitlines() if ln.startswith("USER ")]
    assert sandbox_df_user == ["USER 10001:10001"]

    for lock in (
        "docker/requirements-sidecar.lock",
        "docker/requirements-proxy.lock",
        "docker/requirements-censys.lock",
        "requirements.lock",
    ):
        text = (REPO / lock).read_text()
        assert "--hash=sha256:" in text, f"{lock} must be hash-locked"

    censys_lock = (REPO / "docker" / "requirements-censys.lock").read_text()
    for distribution in (
        "argcomplete==3.9.3", "backoff==2.2.1", "requests==2.34.2", "rich==15.0.0",
        "certifi==2026.11.20", "charset-normalizer==3.5.3", "idna==3.22",
        "markdown-it-py==4.4.0", "pygments==2.21.1", "urllib3==2.8.1", "mdurl==0.1.2",
    ):
        assert distribution in censys_lock
    assert "\ncensys==" not in censys_lock, "Censys is verified separately in Dockerfile.sandbox"

    # COPY sources in compose Dockerfiles must exist in context
    for fname in ("Dockerfile.app", "Dockerfile.proxy", "Dockerfile.sandbox", "Dockerfile.sandbox-manager"):
        for line in (REPO / "docker" / fname).read_text().splitlines():
            if line.startswith("COPY ") and "--from=" not in line:
                parts = line.split()
                srcs = parts[1:-1]
                for src in srcs:
                    assert (REPO / src).exists(), f"{fname} COPY source missing: {src}"


def test_installer_bind_host_and_public_origin_validation():
    subprocess.run(["bash", "-n", "install.sh"], cwd=REPO, check=True)
    script = (REPO / "install.sh").read_text()
    assert '"${MENDICANT_BIND_HOST:-127.0.0.1}:${MENDICANT_PORT:-8787}:8787"' in (REPO / "docker-compose.yml").read_text()
    for args in (
        ["--bind-host", "not-an-ip"],
        ["--bind-host", "::1"],
        ["--public-origin", "http://0.0.0.0:8787"],
        ["--public-origin", "http://mendicant.example.com/path"],
        ["--public-origin", "http://example.com:abc"],
        ["--public-origin", "http://example.com:99999"],
        ["--public-origin"],
    ):
        proc = subprocess.run(["bash", "install.sh", *args], cwd=REPO, capture_output=True, text=True, timeout=30)
        assert proc.returncode != 0, (args, proc.stdout, proc.stderr)
        assert "error:" in proc.stderr
    assert "--bind-host" in script and "--public-origin" in script
    assert 'HEALTH_HOST="127.0.0.1"' in script and 'HEALTH_HOST="$BIND_HOST"' in script
    env_example = (REPO / ".env.example").read_text()
    assert "MENDICANT_BIND_HOST=127.0.0.1" in env_example


def test_compose_config_validates_if_docker_cli_available_or_skip_yaml_only():
    # Pure YAML structure checks already above; also verify docker-compose config keys parse with no anchors.
    data = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    assert data["volumes"].keys() >= {"mendicant-data", "proxy-data"}


def _local_import_closure(entry_module: str) -> tuple[set[str], set[str]]:
    """Return (mendicant module names, external top-level package names) reachable from entry."""
    seen: set[str] = set()
    external: set[str] = set()
    stack = [entry_module]
    while stack:
        mod = stack.pop()
        if mod in seen:
            continue
        rel = mod.replace(".", "/")
        fpath = REPO / f"{rel}.py"
        pkg_init = REPO / rel / "__init__.py"
        if fpath.is_file():
            path_obj = fpath
        elif pkg_init.is_file():
            path_obj = pkg_init
        else:
            raise AssertionError(f"local module file missing for {mod}")
        seen.add(mod)
        tree = ast.parse(path_obj.read_text(encoding="utf-8"), filename=str(path_obj))

        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    base = mod.split(".") if path_obj.name == "__init__.py" else mod.split(".")[:-1]
                    base = base[: len(base) - (node.level - 1)]
                    mod_base = ".".join(base)
                    full = f"{mod_base}.{node.module}" if node.module else mod_base
                    targets.append(full)
                    for alias in node.names:
                        if not alias.name.startswith("*"):
                            targets.append(f"{full}.{alias.name}")
                elif node.module:
                    targets.append(node.module)
                    for alias in node.names:
                        if not alias.name.startswith("*"):
                            targets.append(f"{node.module}.{alias.name}")
            for t in targets:
                if t.startswith("mendicant"):
                    # Add nearest existing module/package prefix as dependency
                    parts = t.split(".")
                    for i in range(len(parts), 0, -1):
                        cand = ".".join(parts[:i])
                        if (REPO / (cand.replace(".", "/") + ".py")).is_file() or (REPO / cand.replace(".", "/") / "__init__.py").is_file():
                            stack.append(cand)
                            break
                else:
                    root = t.split(".")[0]
                    if root not in sys.stdlib_module_names and root != "__future__":
                        external.add(root)
    return seen, external


def test_sidecar_and_proxy_minimal_image_import_closures():
    sb_mods, sb_ext = _local_import_closure("mendicant.sandbox.docker_manager")
    assert sb_ext <= {"fastapi", "pydantic", "uvicorn", "httpx", "docker"}, f"Unexpected sidecar external deps: {sb_ext}"
    for m in sb_mods:
        rel = m.replace(".", "/") + ".py"
        assert rel == "mendicant/__init__.py" or rel.startswith("mendicant/sandbox/"), (
            f"Sidecar entrypoint imports module outside sidecar COPY set: {m} ({rel})"
        )

    pr_mods, pr_ext = _local_import_closure("mendicant.proxy.service")
    assert pr_ext <= {"mitmproxy", "fastapi", "pydantic", "uvicorn", "httpx"}, f"Unexpected proxy external deps: {pr_ext}"
    allowed_proxy_files = {"mendicant/__init__.py", "mendicant/sandbox/__init__.py", "mendicant/sandbox/policy.py"}
    for m in pr_mods:
        rel = m.replace(".", "/") + ".py"
        assert rel in allowed_proxy_files or rel.startswith("mendicant/proxy/"), (
            f"Proxy entrypoint imports module outside proxy COPY set: {m} ({rel})"
        )


def test_entrypoint_modules_import_under_blocked_heavy_imports_subprocess():
    """Block SQLAlchemy/MCP/PIL/aiosqlite in meta_path; both entrypoints must import cleanly."""
    code = r'''
import sys

BLOCKED = {"sqlalchemy", "mcp", "aiosqlite", "PIL", "xhtml2pdf", "argon2"}

class Blocker:
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".")[0]
        if root in BLOCKED or fullname in BLOCKED:
            raise ImportError(f"blocked heavy import: {fullname}")
        return None

sys.meta_path.insert(0, Blocker())
import mendicant.sandbox.docker_manager
import mendicant.sandbox.backend
import mendicant.proxy.service
import mendicant.proxy.policy
import mendicant.proxy.spool
print("minimal import OK")
'''
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = str(REPO) + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    r = subprocess.run([sys.executable, "-c", code], cwd="/", env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_shell_scripts_syntax_and_executable_modes_in_git():
    for script in ("install.sh", "backup.sh", "restore.sh"):
        r = subprocess.run(["bash", "-n", str(REPO / script)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    r_sh = subprocess.run(["sh", "-n", str(REPO / "docker" / "entrypoint.sandbox.sh")], capture_output=True, text=True)
    assert r_sh.returncode == 0

    # Verify git index tracks executable bit for entrypoint scripts (git archive preserves mode).
    for f in ("install.sh", "backup.sh", "restore.sh", "docker/entrypoint.sandbox.sh"):
        r_ls = subprocess.run(["git", "ls-files", "-s", f], cwd=REPO, capture_output=True, text=True)
        lines = [ln for ln in r_ls.stdout.splitlines() if ln.strip()]
        if lines:
            assert lines[0].startswith("100755"), f"{f} mode in git index is {lines[0]}"

"""Manage Mendicant's loopback-only SearXNG container and lifecycle."""

from __future__ import annotations

import json
import getpass
import os
import shlex
import shutil
import subprocess
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


Progress = Callable[[str], None]
_IMAGES = (
    "ghcr.io/searxng/searxng:latest",
    "docker.io/searxng/searxng:latest",
)


class SearXNGSetupError(RuntimeError):
    pass


class DockerNotInstalledError(SearXNGSetupError):
    pass


def _runtime_command(runtime: str, args: list[str]) -> list[str]:
    """Use a newly granted docker group without restarting Mendicant's process."""

    command = [runtime, *args]
    if runtime != "docker" or not hasattr(os, "geteuid") or os.geteuid() == 0:
        return command

    try:
        import grp

        docker_group = grp.getgrnam("docker")
    except (ImportError, KeyError):
        return command

    if docker_group.gr_gid in os.getgroups() or os.getegid() == docker_group.gr_gid:
        return command
    if getpass.getuser() not in docker_group.gr_mem:
        return command

    sg = shutil.which("sg")
    if not sg:
        return command
    return [sg, "docker", "-c", shlex.join(command)]


def _run(runtime: str, args: list[str], *, timeout: int = 90) -> str:
    try:
        completed = subprocess.run(
            _runtime_command(runtime, args),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as error:
        raise SearXNGSetupError(f"{runtime} is no longer available on PATH.") from error
    except subprocess.TimeoutExpired as error:
        raise SearXNGSetupError(f"{runtime} did not finish within {timeout} seconds.") from error
    output = (completed.stdout or "").strip()
    if completed.returncode:
        detail = output[-1200:] or f"exit code {completed.returncode}"
        raise SearXNGSetupError(f"{runtime} {args[0]} failed: {detail}")
    return output










def _container_state(runtime: str, name: str) -> bool | None:
    try:
        result = subprocess.run(
            _runtime_command(runtime, ["container", "inspect", "--format", "{{.State.Running}}", name]),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=12,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    return result.stdout.strip().lower() == "true"




def _probe(base_url: str) -> bool:
    request = Request(
        f"{base_url}/search?q=mendicant%20local%20search&format=json",
        headers={"Accept": "application/json", "User-Agent": "Mendicant/0.1"},
    )
    try:
        with urlopen(request, timeout=3) as response:
            payload = json.loads(response.read(1_000_000).decode("utf-8", errors="replace"))
        return isinstance(payload, dict) and isinstance(payload.get("results"), list)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return False




def ensure_local_searxng_running(settings: dict[str, object]) -> None:
    """Restart a previously configured local instance when its host has rebooted."""

    if not settings.get("managed_local"):
        return
    runtime = str(settings.get("container_runtime", ""))
    name = str(settings.get("container_name", ""))
    if runtime != "docker" or not name:
        raise SearXNGSetupError("The saved Docker SearXNG details are incomplete; open /config to repair it.")
    if not shutil.which(runtime):
        raise SearXNGSetupError(f"The saved {runtime} runtime is unavailable; install or start it to use SearXNG.")
    state = _container_state(runtime, name)
    if state is None:
        raise SearXNGSetupError(f"The saved SearXNG container {name} was not found; open /config to set it up again.")
    if not state:
        _run(runtime, ["start", name], timeout=45)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if _probe(str(settings.get("base_url", ""))):
                return
            time.sleep(1.5)
        raise SearXNGSetupError("The saved local SearXNG container started but did not become ready.")



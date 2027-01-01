"""Real MCP 2.x fixture server for stdio and Streamable HTTP subprocess tests.

Stdio: `python tests/support/mcp_fixture_server.py`
HTTP:  `python tests/support/mcp_fixture_server.py --http --port 8123` (serves `/mcp`).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Allow direct execution by absolute script path without installing test packages.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp.server import MCPServer  # noqa: E402


def build_server() -> MCPServer:
    server = MCPServer("mendicant-test-fixture")

    @server.tool()
    def echo(text: str) -> str:
        """Echo the supplied text back unchanged."""
        return f"echo:{text}"

    @server.tool()
    def read_env_var(key: str) -> str:
        """Return one environment variable value from the server process."""
        return os.environ.get(key, "<unset>")

    return server


def make_http_app():
    """Starlette app exposing Streamable HTTP at `/mcp` with standard lifespan."""
    return build_server().streamable_http_app(streamable_http_path="/mcp")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--host", default="127.0.0.1")
    opts = parser.parse_args()
    if opts.http:
        import uvicorn

        uvicorn.run(make_http_app(), host=opts.host, port=opts.port, log_level="warning")
    else:
        build_server().run(transport="stdio")


if __name__ == "__main__":
    main()

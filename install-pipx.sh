#!/usr/bin/env bash
# One-command pipx installer for Mendicant.
#
# Usage:
#   ./install-pipx.sh                # installs the directory containing this script
#   ./install-pipx.sh /path/to.whl   # installs a specific wheel or source directory
#
# Works on Kali's default Python 3.13 with zero external database server.
# Persistence uses SQLite via SQLAlchemy (WAL mode) inside the install data dir.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="${1:-$HERE}"

if command -v pipx >/dev/null 2>&1; then
    PIPX=(pipx)
elif python3 -m pipx --version >/dev/null 2>&1; then
    PIPX=(python3 -m pipx)
else
    echo "pipx is not installed. Install it with one of:" >&2
    echo "  sudo apt install pipx" >&2
    echo "  python3 -m pip install --user --break-system-packages pipx" >&2
    exit 1
fi

echo "Installing Mendicant via pipx from: $TARGET"
"${PIPX[@]}" install --force "$TARGET"
"${PIPX[@]}" ensurepath || true

cat <<'EOF'

Mendicant installed.
  If `mendicant` is not found yet, run `pipx ensurepath` (or export ~/.local/bin into PATH) and open a new shell.

Verify and run:
  mendicant --version
  mendicant serve --help
  mendicant admin setup-fixture --json            # optional: initializes fixture SQLite + migrations
  mendicant serve --fixture                      # start API server against fixture DB on 127.0.0.1:8787
  mendicant serve                               # plain `mendicant` also defaults to serve on 127.0.0.1:8787
EOF

#!/usr/bin/env bash
# RCM98 full-control MCP stdio server launcher.
# Symlink-safe; produces no stdout output before exec so MCP JSON-RPC stays clean.

set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
PYTHON="$SCRIPT_DIR/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Error: virtualenv python not found at $PYTHON" >&2
  exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/scripts/rcm98_mcp.py" "$@"

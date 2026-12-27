#!/usr/bin/env bash
# RCM98-style TUI MIDI sequencer launcher.
# Symlink-safe: can be linked into ~/.local/bin/rcm98 and run from anywhere.

set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
PYTHON="$SCRIPT_DIR/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "Error: virtualenv python not found at $PYTHON" >&2
  exit 1
fi

usage() {
  cat <<'EOF'
Usage: rcm98.sh [options] [file.rcp|file.r36|file.g36|file.mid]

Options:
  --new, -n            Start with a new blank song (default when no file given)
  --ipc [socket]       Enable MCP live IPC server (alias for --mcp-ipc; default /tmp/rcm98.sock)
  --mcp-ipc [socket]   Enable MCP live IPC server
  --no-ai              Disable automatic Antigravity CLI (agy) AI backend setup
  -h, --help           Show this help

Environment:
  RCM98_AI_CMD         Custom AI command (overrides auto agy wiring)
  GEMINI_API_KEY       Gemini API key (used if RCM98_AI_CMD is unset)
  RCM98_AGY_EFFORT     agy --effort level (default: low)
  RCM98_AGY_MODEL      Optional agy --model override
  RCM98_AGY_TIMEOUT    Optional agy --print-timeout (e.g. 120s)
EOF
}

NO_AI=0
ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --no-ai)
      NO_AI=1
      shift
      ;;
    --ipc)
      if [[ $# -ge 2 && "${2}" != -* ]]; then
        ARGS+=("--mcp-ipc" "$2")
        shift 2
      else
        ARGS+=("--mcp-ipc")
        shift
      fi
      ;;
    --ipc=*)
      ARGS+=("--mcp-ipc=${1#--ipc=}")
      shift
      ;;
    *)
      ARGS+=("$1")
      shift
      ;;
  esac
done

# Auto-enable Antigravity CLI (agy) backend when no explicit AI backend is configured.
if [[ "$NO_AI" -eq 0 && -z "${RCM98_AI_CMD:-}" && -z "${GEMINI_API_KEY:-}" && -z "${GOOGLE_API_KEY:-}" ]]; then
  if command -v agy >/dev/null 2>&1 && [[ -f "$SCRIPT_DIR/scripts/ai_agy.py" ]]; then
    export RCM98_AI_CMD="$PYTHON $SCRIPT_DIR/scripts/ai_agy.py"
  fi
fi

exec "$PYTHON" "$SCRIPT_DIR/main.py" "${ARGS[@]}"

#!/usr/bin/env python3
"""Launch the RCM98 full-control MCP server (stdio).

Examples:
  # Mode A: headless standalone (lazy audio)
  .venv/bin/python scripts/rcm98_mcp.py

  # Mode A: preload a song file
  .venv/bin/python scripts/rcm98_mcp.py --file path/to/song.rcp

  # Mode B: attach live to a running TUI started with `main.py --mcp-ipc`
  .venv/bin/python scripts/rcm98_mcp.py --ipc /tmp/rcm98.sock
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from rcm98.mcp_server import run_stdio_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="RCM98 full-control MCP stdio server")
    parser.add_argument("--file", default=None, help="Initial .rcp/.r36/.g36/.mid file (Mode A)")
    parser.add_argument(
        "--ipc",
        default=os.environ.get("RCM98_IPC_SOCKET") or None,
        help="Unix socket path of running `main.py --mcp-ipc` TUI (Mode B)",
    )
    parser.add_argument(
        "--audio",
        choices=("auto", "fluidsynth", "midi", "null"),
        default=os.environ.get("RCM98_MCP_AUDIO", "auto"),
        help="Audio backend mode for Mode A (default: auto)",
    )
    args = parser.parse_args()
    run_stdio_server(
        initial_file=args.file,
        ipc_socket=args.ipc,
        audio_mode=args.audio,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

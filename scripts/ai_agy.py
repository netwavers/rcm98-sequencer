#!/usr/bin/env python3
"""Adapter for running Antigravity CLI (agy) as RCM98_AI_CMD.

Usage:
  RCM98_AI_CMD=".venv/bin/python scripts/ai_agy.py" .venv/bin/python main.py <file>

Optional env vars:
  RCM98_AGY_EFFORT  -- none|low|medium|high|xhigh|max (default: low)
  RCM98_AGY_MODEL   -- optional agy --model override
  RCM98_AGY_TIMEOUT -- optional agy --print-timeout (e.g. 120s)
"""

import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from rcm98.ai_assist import REVISION_SCHEMA  # noqa: E402


def main():
    agy = shutil.which("agy")
    if not agy:
        sys.stderr.write("agy CLI not found in PATH\n")
        return 127
    prompt = sys.stdin.read().strip()
    if not prompt:
        sys.stderr.write("empty prompt on stdin\n")
        return 2
    cmd = [
        agy,
        "-p", prompt,
        "--disable-slash-commands",
        "--effort", os.environ.get("RCM98_AGY_EFFORT", "low"),
        "--output-format", "json",
        "--json-schema", json.dumps(REVISION_SCHEMA),
    ]
    model = os.environ.get("RCM98_AGY_MODEL", "").strip()
    if model:
        cmd.extend(["--model", model])
    timeout = os.environ.get("RCM98_AGY_TIMEOUT", "").strip()
    if timeout:
        cmd.extend(["--print-timeout", timeout])
    proc = subprocess.run(cmd)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())

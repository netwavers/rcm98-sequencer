#!/usr/bin/env python3
"""E2E test for Mode B: live curses TUI + Unix-domain IPC + MCP stdio bridge."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import pty
import select
import signal
import struct
import sys
import tempfile
import termios
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98.ipc import IpcClient  # noqa: E402


def _set_winsize(fd: int, rows: int, cols: int):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _drain(fd: int, duration: float = 0.25) -> bytes:
    out = []
    end = time.monotonic() + duration
    while time.monotonic() < end:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                out.append(chunk)
            except OSError:
                break
    return b"".join(out)


async def _drive_via_mcp_stdio(sock_path: str):
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(
        command=os.path.join(ROOT, ".venv", "bin", "python"),
        args=[os.path.join(ROOT, "scripts", "rcm98_mcp.py"), "--ipc", sock_path],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            def _parse(res):
                assert not res.is_error, f"MCP tool error: {res}"
                return json.loads(res.content[0].text)

            r_cfg = _parse(await session.call_tool("song_config", {"title": "LIVE_MCP_TEST", "tempo": 135}))
            assert r_cfg["ok"] is True and r_cfg["title"] == "LIVE_MCP_TEST" and r_cfg["tempo"] == 135

            r_wr = _parse(await session.call_tool("measure_write_notes", {
                "track": 1,
                "measures": [{
                    "index": 1,
                    "notes": [
                        {"pitch": 60, "startBeat": 0, "durationBeats": 1, "velocity": 100},
                        {"pitch": 64, "startBeat": 1, "durationBeats": 1, "velocity": 95},
                        {"pitch": 67, "startBeat": 2, "durationBeats": 2, "velocity": 92},
                    ],
                }],
            }))
            assert r_wr["ok"] is True and r_wr["notes_written"] == 3

            r_trk = _parse(await session.call_tool("track_config", {"track": 1, "muted": True, "memo": "AgentPiano"}))
            assert r_trk["ok"] is True and r_trk["muted"] is True

            r_info = _parse(await session.call_tool("song_info", {}))
            assert r_info["title"] == "LIVE_MCP_TEST"
            assert r_info["tempo"] == 135
            assert r_info["dirty"] is True
            assert r_info["tracks"][0]["muted"] is True

            r_undo = _parse(await session.call_tool("song_history", {"op": "undo"}))
            assert r_undo["ok"] is True

            r_info2 = _parse(await session.call_tool("song_info", {}))
            assert r_info2["tracks"][0]["muted"] is False, "undo should revert mute"

            rr = await session.read_resource("rcm98://track/1/compact/1-1")
            cmp_data = json.loads(rr.contents[0].text)
            assert cmp_data["ok"] is True and "C4" in cmp_data["measures"][0]["compact"]


def main():
    with tempfile.TemporaryDirectory() as tmp:
        sock_path = os.path.join(tmp, "rcm98.sock")
        master_fd, slave_fd = pty.openpty()
        _set_winsize(slave_fd, 25, 80)

        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        pid = os.fork()
        if pid == 0:
            os.setsid()
            os.dup2(slave_fd, 0)
            os.dup2(slave_fd, 1)
            os.dup2(slave_fd, 2)
            os.close(master_fd)
            os.close(slave_fd)
            os.execve(
                os.path.join(ROOT, ".venv", "bin", "python"),
                [
                    os.path.join(ROOT, ".venv", "bin", "python"),
                    os.path.join(ROOT, "main.py"),
                    "--new",
                    "--mcp-ipc",
                    sock_path,
                ],
                env,
            )

        os.close(slave_fd)
        raw_screen = b""
        try:
            # Wait for socket to be created by the TUI main loop
            deadline = time.monotonic() + 8.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                raw_screen += _drain(master_fd, 0.1)
            assert os.path.exists(sock_path), f"IPC socket did not appear at {sock_path}"

            # 1. Quick direct IPC check
            client = IpcClient(sock_path)
            info = client.call("song_info")
            assert info.get("ok") is True, f"direct IPC song_info failed: {info}"

            # 2. Full MCP stdio -> IPC bridge check
            asyncio.run(_drive_via_mcp_stdio(sock_path))

            # Drain rendered output to confirm live screen update
            raw_screen += _drain(master_fd, 0.4)
            assert b"LIVE_MCP_TEST" in raw_screen, "expected updated title on live TUI screen"
            assert b"MCP" in raw_screen, "expected [MCP] status indicator on live TUI screen"

            # 3. Clean quit (dirty song -> q then y)
            os.write(master_fd, b"q")
            _drain(master_fd, 0.25)
            os.write(master_fd, b"y")
            _drain(master_fd, 0.25)

            exit_deadline = time.monotonic() + 3.0
            exited = False
            while time.monotonic() < exit_deadline:
                wpid, status = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    exited = True
                    assert os.WEXITSTATUS(status) == 0, f"TUI exited with {status}"
                    break
                _drain(master_fd, 0.05)
            assert exited, "TUI did not exit cleanly after q+y"
            assert not os.path.exists(sock_path), "IPC socket should be removed on exit"
            print("[PASS] Mode B live TUI + IPC + MCP stdio E2E")
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass


if __name__ == "__main__":
    main()

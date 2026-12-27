"""Unix-domain-socket JSON-RPC IPC bridge for Mode B (live TUI + MCP).

The IPC server runs a lightweight daemon thread that enqueues incoming requests
onto a thread-safe Queue; the curses main loop drains the queue via
`poll(handler)` on every 50 ms tick so all song mutations and screen redraws
happen strictly on the main thread.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import threading
from typing import Any, Callable

DEFAULT_IPC_SOCKET = "/tmp/rcm98.sock"


def _recv_line(conn: socket.socket) -> bytes:
    chunks = []
    while True:
        data = conn.recv(65536)
        if not data:
            break
        nl = data.find(b"\n")
        if nl >= 0:
            chunks.append(data[:nl])
            break
        chunks.append(data)
    return b"".join(chunks)


class IpcServer:
    """Thread-safe newline-delimited JSON server over AF_UNIX."""

    def __init__(self, socket_path: str = DEFAULT_IPC_SOCKET):
        self.socket_path = os.path.abspath(os.path.expanduser(socket_path))
        self.queue: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        if os.path.exists(self.socket_path):
            # Remove stale socket if nobody is listening.
            try:
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.settimeout(0.2)
                probe.connect(self.socket_path)
                probe.close()
                raise RuntimeError(f"IPC socket already in use: {self.socket_path}")
            except OSError:
                try:
                    os.unlink(self.socket_path)
                except OSError:
                    pass
        parent = os.path.dirname(self.socket_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            t.start()

    def _handle_conn(self, conn: socket.socket):
        try:
            conn.settimeout(15.0)
            raw = _recv_line(conn)
            if not raw:
                return
            try:
                req = json.loads(raw.decode("utf-8"))
                method = str(req.get("method", ""))
                params = req.get("params") or {}
            except (ValueError, UnicodeDecodeError, AttributeError) as exc:
                conn.sendall((json.dumps({"ok": False, "error": f"bad request: {exc}"}) + "\n").encode("utf-8"))
                return
            done = threading.Event()
            box: dict[str, Any] = {}
            self.queue.put((method, params, box, done))
            if not done.wait(timeout=15.0):
                resp = {"ok": False, "error": "TUI main loop timed out handling IPC request"}
            else:
                resp = box.get("response", {"ok": False, "error": "empty IPC response"})
            conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def poll(self, handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> int:
        """Drain all queued requests on the caller (main) thread."""
        handled = 0
        while True:
            try:
                method, params, box, done = self.queue.get_nowait()
            except queue.Empty:
                break
            try:
                box["response"] = handler(method, params)
            except Exception as exc:
                box["response"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                done.set()
            handled += 1
        return handled

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        # Unblock any pending IPC callers so they do not hang.
        while True:
            try:
                _m, _p, box, done = self.queue.get_nowait()
                box["response"] = {"ok": False, "error": "TUI shutting down"}
                done.set()
            except queue.Empty:
                break
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
        except OSError:
            pass


class IpcClient:
    """Synchronous client sending single requests to a running TUI IpcServer."""

    def __init__(self, socket_path: str = DEFAULT_IPC_SOCKET, timeout: float = 15.0):
        self.socket_path = os.path.abspath(os.path.expanduser(socket_path))
        self.timeout = timeout

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps({"method": method, "params": params or {}}, ensure_ascii=False) + "\n"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
            sock.sendall(payload.encode("utf-8"))
            raw = _recv_line(sock)
            if not raw:
                return {"ok": False, "error": "empty response from TUI IPC"}
            return json.loads(raw.decode("utf-8"))
        except OSError as exc:
            return {"ok": False, "error": f"TUI IPC not reachable ({self.socket_path}): {exc}"}
        except (ValueError, UnicodeDecodeError) as exc:
            return {"ok": False, "error": f"invalid JSON from TUI IPC: {exc}"}
        finally:
            try:
                sock.close()
            except OSError:
                pass

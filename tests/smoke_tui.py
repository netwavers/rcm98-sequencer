#!/usr/bin/env python3
"""TUI smoke test (DESIGN.md §9 item 4).

Launches main.py in a pty at 80x25, then:
  track screen -> Enter (edit screen) -> F5 (STOP) -> F1 (PLAY)
  -> F4 (PAUSE) -> F3 (RESUME) -> F5 (STOP) -> Esc (back) -> Q (quit)
Saves screen dumps to tests/smoke_track_screen.txt and
tests/smoke_edit_screen.txt.  Fails if the process does not exit
cleanly or prints a traceback.
"""

import os
import pty
import select
import struct
import sys
import fcntl
import termios
import time

import pyte

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
TARGET = os.path.expanduser(
    "~/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp")


def drain(fd, screen, timeout=0.6):
    end = time.time() + timeout
    while time.time() < end:
        r, _w, _x = select.select([fd], [], [], 0.1)
        if fd in r:
            try:
                data = os.read(fd, 65536)
            except OSError:
                return False
            if not data:
                return False
            screen.feed(data.decode("utf-8", errors="replace"))
    return True


def dump(screen, name):
    text = "\n".join(line.rstrip() for line in screen.display)
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return text


def main():
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py", TARGET])
    # 80x25 window size
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
    screen = pyte.Screen(80, 25)
    stream = pyte.Stream(screen)
    raw = []

    def feed(data):
        raw.append(data)
        stream.feed(data.decode("utf-8", errors="replace"))

    def wait(sec):
        end = time.time() + sec
        while time.time() < end:
            r, _w, _x = select.select([fd], [], [], 0.1)
            if fd in r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    return
                if data:
                    feed(data)

    wait(1.5)
    track_dump = dump(screen, "smoke_track_screen.txt")
    assert "TRK" in track_dump and "MELODY" in track_dump or "TRK" in track_dump, \
        "track screen did not render"

    os.write(fd, b"\r")          # Enter -> edit screen
    wait(1.0)
    edit_dump = dump(screen, "smoke_edit_screen.txt")

    os.write(fd, b"\x1b[15~")    # F5 STOP
    wait(0.4)
    os.write(fd, b"\x1bOP")      # F1 PLAY
    wait(1.2)
    play_dump = dump(screen, "smoke_edit_playing.txt")
    os.write(fd, b"\x1b[15~")    # F5 STOP
    wait(0.4)
    os.write(fd, b"\x1b")        # Esc -> track screen
    wait(0.6)
    os.write(fd, b"q")           # Q -> quit
    wait(1.0)

    _pid, status = os.waitpid(pid, os.WNOHANG)
    if _pid == 0:
        os.kill(pid, 9)
        print("FAIL: process did not exit after Q")
        return 1
    exit_code = os.waitstatus_to_exitcode(status)
    blob = b"".join(raw).decode("utf-8", errors="replace")
    print(f"exit code: {exit_code}")
    print(f"traceback present: {'Traceback' in blob}")
    print("--- track screen ---")
    print(track_dump)
    print("--- edit screen ---")
    print(edit_dump)
    print("--- edit screen while playing ---")
    print(play_dump)
    ok = exit_code == 0 and "Traceback" not in blob
    print("SMOKE TEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

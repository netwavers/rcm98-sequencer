#!/usr/bin/env python3
"""Checks for rcm98.theory (ported from GemJam symbolic-midi-and-theory skill):
  1. Boundary enharmonic spelling (B#3, Cb4, F##4, Bb4) & round-trip parsing
  2. Krumhansl-Schmuckler key detection on synthetic & real RCP data
  3. Compact symbolic measure serialization
  4. 80x25 TUI E2E: H -> 7 (AUTO-KEY) and key-aware flat spelling display

Run: .venv/bin/python tests/check_theory.py
"""

import fcntl
import os
import pty
import select
import struct
import sys
import termios
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pyte  # noqa: E402

from rcm98 import format_rcp, model, theory  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
GRAD94 = os.path.join(HERE, "refs_corpus2", "GRAD94.RCP")


def check_spelling():
    assert theory.pitch_label(60, "C#") == "B#3"
    assert theory.pitch_label(59, "Cb") == "Cb4"
    assert theory.pitch_label(67, "G#m") == "F##4"
    assert theory.pitch_label(70, "C") == "Bb4"
    assert theory.pitch_label(63, "Cm") == "Eb4"
    assert theory.pitch_label(63, "F") == "Eb4"
    assert theory.pitch_label(63, "A") == "D#4"

    assert theory.note_name_to_midi("B#3") == 60
    assert theory.note_name_to_midi("C4") == 60
    assert theory.note_name_to_midi("Cb4") == 59
    assert theory.note_name_to_midi("F##4") == 67
    assert theory.note_name_to_midi("Ebb4") == 62
    print("1) enharmonic spelling & parsing: PASS")


def check_key_detection():
    # C major scale / triad
    c_maj = [(60, 2.0), (64, 1.0), (67, 1.5), (72, 2.0), (65, 1.0), (69, 1.0), (71, 0.5)]
    assert theory.detect_key(c_maj) == "C"
    # Eb major triad
    eb_maj = [(63, 2.0), (67, 1.0), (70, 1.5), (75, 2.0)]
    assert theory.detect_key(eb_maj) == "Eb"
    # A minor triad
    a_min = [(57, 2.0), (60, 1.0), (64, 1.5), (69, 2.0), (59, 0.5), (62, 0.5)]
    assert theory.detect_key(a_min) == "Am"
    # Too few notes -> None
    assert theory.detect_key([(60, 1.0), (64, 1.0)]) is None

    # Real RCP song (GRAD94 is in F major) or synthetic F-major fallback
    import tempfile
    import _fixtures  # noqa: E402

    with tempfile.TemporaryDirectory() as td:
        src = GRAD94 if os.path.isfile(GRAD94) else _fixtures.make_synthetic_gs_song(td)[0]
        song = format_rcp.load_file(os.fsencode(src))
    res = theory.detect_song_key(song)
    assert res is not None
    detected, score = res
    assert detected in ("F", "Dm") and score > 0.5, res
    tag = "GRAD94" if os.path.isfile(GRAD94) else "SYNTH_GS"
    print(f"2) Krumhansl-Schmuckler key detection: PASS ({tag} -> {detected}, r={score:.2f})")


def check_compact():
    song = model.new_song(time_base=48, key=model.parse_key_name("F"))
    tr = song.tracks[0]
    tr.measures[0] = [
        (60, 48, 48, 100),   # C4@0:1 v100
        (70, 24, 24, 90),    # Bb4@1:0.5 v90
    ]
    out = theory.format_measure_compact(song, tr, 0)
    assert out == "C4@0:1 v100, Bb4@1:0.5 v90", out
    print(f"3) compact symbolic serializer: PASS ({out})")


def check_tui():
    import tempfile
    import _fixtures  # noqa: E402

    tmp_ctx = None
    is_real = os.path.isfile(GRAD94)
    if is_real:
        song_path = GRAD94
    else:
        tmp_ctx = tempfile.TemporaryDirectory()
        song_path, _ = _fixtures.make_synthetic_gs_song(tmp_ctx.name, stem="SYN_TH")
    try:
        _check_tui_impl(song_path, jump_meas=(b"5\r" if is_real else b"2\r"))
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _check_tui_impl(song_path, jump_meas=b"5\r"):
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py", song_path])

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
    screen = pyte.Screen(80, 25)
    stream = pyte.Stream(screen)

    def wait(sec):
        end = time.time() + sec
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if fd in r:
                try:
                    d = os.read(fd, 65536)
                except OSError:
                    return
                if d:
                    stream.feed(d.decode("utf-8", errors="replace"))

    def send(b, p=0.2):
        os.write(fd, b)
        wait(p)

    wait(1.0)
    # Run H -> 7 (AUTO-KEY)
    send(b"h", 0.2)
    send(b"7", 0.3)
    d = "\n".join(screen.display)
    assert "AUTO-KEY ->" in d, d

    # Set key explicitly to F, jump to bass track (TRK 2) meas 2 to verify Bb spelling
    send(b"h", 0.2)
    send(b"4", 0.2)
    send(b"\x7f" * 8 + b"F\r", 0.2)
    send(b"\x1b[B", 0.2)   # Down -> TRK 2 (Fretless Bass)
    send(b"\r", 0.2)       # Enter edit screen
    send(b"j", 0.2)
    send(jump_meas, 0.3)
    # Scan a few measures for Bb (or Eb)
    found_flat = False
    for _ in range(10):
        disp = "\n".join(screen.display)
        if "Bb" in disp or "Eb" in disp:
            found_flat = True
            break
        send(b"\x1b[6~", 0.15)  # PgDn
    assert found_flat, f"flat spelling (Bb/Eb) not shown in key F:\n{disp}"

    # Esc back, Quit (confirm y because dirty)
    send(b"\x1b", 0.2)
    send(b"q", 0.2)
    send(b"y", 0.3)
    deadline = time.time() + 2.5
    while time.time() < deadline:
        p, st = os.waitpid(pid, os.WNOHANG)
        if p != 0:
            break
        wait(0.1)
    assert p != 0 and os.waitstatus_to_exitcode(st) == 0
    print("4) TUI E2E (AUTO-KEY + key-aware Bb/Eb spelling): PASS")


def main():
    check_spelling()
    check_key_detection()
    check_compact()
    check_tui()
    print("THEORY CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Phase 6 acceptance checks:
  6a) note-length presets, inherited/chord step entry, rest insertion
  6b) batch transforms (transpose, vel offset, vel ramp, gate %, quantize)
  6c) track management (SOLO, copy/paste, clear, swap, merge)
  6d) 80x25 TUI end-to-end test (step preset -> chord -> octave > ->
      rest -> transform -> SOLO -> track copy/paste -> Save As -> reload)

Self-contained. Run: .venv/bin/python tests/check_phase6.py
"""

import fcntl
import os
import pty
import select
import struct
import sys
import tempfile
import termios
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pyte  # noqa: E402

from rcm98 import format_smf, model  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)


def check_6a():
    presets = dict((k, (lbl, st, gt)) for k, lbl, st, gt in model.note_step_presets(48))
    assert presets["4"][1] == 48 and presets["8"][1] == 24 and presets["6"][1] == 12
    assert presets["d"][1] == 72 and presets["t"][1] == 16

    song = model.new_song()
    tr = song.tracks[0]
    i0 = model.insert_step_note(song, tr, 0, -1, st=24, gt=22, vel=95)
    assert i0 == 0 and tr.measures[0][0] == (60, 24, 22, 95)

    # Inherit from previous note
    i1 = model.insert_step_note(song, tr, 0, i0)
    assert i1 == 1 and tr.measures[0][1] == (60, 24, 22, 95)

    # Chord note (ST=0, inherits GT/VEL)
    i2 = model.insert_step_note(song, tr, 0, i1, chord=True)
    assert i2 == 2 and tr.measures[0][2] == (60, 0, 22, 95)

    # Rest extends previous event's ST
    r = model.insert_rest(song, tr, 0, i2, 24)
    assert r == 2 and tr.measures[0][2][1] == 24
    # Rest on empty measure inserts VEL=0 dummy
    tr2 = song.tracks[1]
    r2 = model.insert_rest(song, tr2, 0, -1, 48)
    assert r2 == 0 and tr2.measures[0][0] == (60, 48, 0, 0)
    print("6a PASS (presets, inherited/chord insert, rest insert)")


def check_6b():
    song = model.new_song()
    tr = song.tracks[0]
    tr.measures[0] = [
        (60, 48, 44, 80),
        (64, 48, 44, 80),
        (67, 48, 44, 80),
        (72, 48, 44, 80),
        (60, 0, 44, 0),   # silent dummy must not get velocity offset/ramp
    ]
    assert model.transform_transpose(tr, 0, 0, 3, 2) == 4
    assert [tr.measures[0][i][0] for i in range(4)] == [62, 66, 69, 74]

    assert model.transform_velocity_offset(tr, 0, 0, 4, 15) == 4
    assert [tr.measures[0][i][3] for i in range(4)] == [95, 95, 95, 95]
    assert tr.measures[0][4][3] == 0

    assert model.transform_velocity_ramp(tr, 0, 0, 4, 40, 100) == 4
    assert [tr.measures[0][i][3] for i in range(4)] == [40, 60, 80, 100]

    assert model.transform_gate_ratio(song, tr, 0, 0, 3, 50) == 4
    assert [tr.measures[0][i][2] for i in range(4)] == [24, 24, 24, 24]

    # Quantize: off-grid positions snap to 12-tick (16th) grid, total ST preserved
    tr.measures[0] = [
        (60, 14, 10, 100),  # pos 0 -> 0
        (62, 10, 10, 100),  # pos 14 -> 12
        (64, 24, 10, 100),  # pos 24 -> 24
    ]
    total_before = model.measure_ticks(tr.measures[0])
    moved = model.transform_quantize(song, tr, 0, 0, 2, 12)
    assert moved == 1
    assert model.measure_ticks(tr.measures[0]) == total_before
    assert [e[1] for e in tr.measures[0]] == [12, 12, 24]
    print("6b PASS (transpose, vel offset, vel ramp, gate %, quantize)")


def check_6c():
    song = model.new_song()
    tr0, tr1 = song.tracks[0], song.tracks[1]
    tr0.measures[0] = [(60, 48, 44, 100), (64, 48, 44, 100)]
    tr1.measures[0] = [(48, 96, 90, 90)]
    model.rebuild_extracted(tr0)
    model.rebuild_extracted(tr1)

    assert model.expand_song(song).note_on_count == 3
    tr0.solo = True
    assert model.expand_song(song).note_on_count == 2
    assert model.expand_song(song, include_muted=True).note_on_count == 3
    tr0.solo = False

    # Copy / paste / clear / swap
    snap = model.copy_track_data(tr0)
    model.paste_track_data(song.tracks[2], snap)
    assert song.tracks[2].measures[0] == tr0.measures[0]
    model.clear_track(song.tracks[2])
    assert song.tracks[2].measures == [[]]

    model.swap_tracks(song, 0, 1)
    assert song.tracks[0].measures[0] == [(48, 96, 90, 90)]
    assert song.tracks[0].track_no == 0 and song.tracks[1].track_no == 1

    # Merge tr1 into tr0: 1 + 2 = 3 notes, total ticks preserved (96)
    model.merge_tracks(song, song.tracks[0], song.tracks[1].measures)
    assert model.measure_ticks(song.tracks[0].measures[0]) == 96
    assert len(song.tracks[0].measures[0]) == 3
    print("6c PASS (SOLO, copy/paste/clear/swap/merge tracks)")


def check_tui_e2e(tmp):
    out_mid = os.path.join(tmp, "phase6.mid")
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py"])

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
    screen = pyte.Screen(80, 25)
    stream = pyte.Stream(screen)
    raw = []

    def wait(sec):
        end = time.time() + sec
        while time.time() < end:
            r, _w, _x = select.select([fd], [], [], 0.05)
            if fd in r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    return
                if data:
                    raw.append(data)
                    stream.feed(data.decode("utf-8", errors="replace"))

    def send(data, pause=0.2):
        os.write(fd, data)
        wait(pause)

    wait(1.0)
    # Enter edit screen on TRK 1
    send(b"\r", 0.3)
    # Set step preset to 1/8 (/ -> 8)
    send(b"/")
    send(b"8")
    disp = "\n".join(screen.display)
    assert "STEP:1/8" in disp, f"STEP:1/8 not shown:\n{disp}"

    # Insert note (C4, ST=24), raise octave (>), stack chord (Space -> C5), set E5 (e), add rest (.)
    send(b"\r")
    send(b">")
    send(b" ")
    send(b"e")
    send(b".")

    # Transform: transpose -12 (t -> t -> -12 -> Enter)
    send(b"t")
    send(b"t")
    send(b"-12\r")
    # Transform: vel ramp 50-100 (t -> r -> backspaces -> 50-100 -> Enter)
    send(b"t")
    send(b"r")
    send(b"\x7f" * 10 + b"50-100\r")

    # Back to track screen
    send(b"\x1b", 0.3)
    # Toggle SOLO with Space
    send(b" ")
    disp = "\n".join(screen.display)
    assert "SOLO" in disp, f"SOLO not shown:\n{disp}"
    # Copy TRK1 (d -> y), move down, paste into TRK2 (d -> p)
    send(b"d")
    send(b"y")
    send(b"\x1b[B")  # Down -> TRK2
    send(b"d")
    send(b"p")

    # Save As (F6 = \x1b[17~) -> out_mid, then Quit (Q)
    send(b"\x1b[17~", 0.2)
    send(b"\x7f" * 120 + out_mid.encode("utf-8") + b"\r", 0.4)
    send(b"q", 0.3)

    deadline = time.time() + 2.5
    _pid, status = 0, 0
    while time.time() < deadline:
        _pid, status = os.waitpid(pid, os.WNOHANG)
        if _pid != 0:
            break
        wait(0.1)
    if _pid == 0:
        os.kill(pid, 9)
        disp = "\n".join(screen.display)
        raise AssertionError(f"TUI did not exit cleanly:\n{disp}")
    exit_code = os.waitstatus_to_exitcode(status)
    blob = b"".join(raw).decode("utf-8", errors="replace")
    assert exit_code == 0, f"exit_code={exit_code}"
    assert "Traceback" not in blob, f"Traceback:\n{blob[-800:]}"
    assert os.path.exists(out_mid), "SMF not exported"

    reloaded = format_smf.load_file(out_mid)
    # 2 notes in TRK1 + 2 copied notes in TRK2 = 4 notes in SMF (include_muted=True export)
    exp = model.expand_song(reloaded)
    assert exp.note_on_count == 4, f"expected 4 notes, got {exp.note_on_count}"
    pitches = sorted(ev[2] for _t, ev in exp.events if ev[0] == "note_on")
    # C5/E5 transposed -12 -> C4(60), E4(64) x 2 tracks
    assert pitches == [60, 60, 64, 64], pitches
    vels = sorted(ev[3] for _t, ev in exp.events if ev[0] == "note_on")
    assert vels == [50, 50, 100, 100], vels
    print(f"6d TUI E2E PASS (pitches={pitches}, vels={vels})")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_6a()
        check_6b()
        check_6c()
        check_tui_e2e(tmp)
    print("PHASE6 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

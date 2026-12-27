#!/usr/bin/env python3
"""Phase 8 acceptance checks:
  8a) RCP (.rcp) and G36 (.g36) binary export + reload roundtrip
  8b) SameMeas and LoopStart/LoopEnd structure preservation, expansion,
      and RCP/G36 roundtrip
  8c) Non-destructive corpus roundtrip on bundled tests/refs_corpus2/
      (READ-ONLY on existing files; all exports go to TemporaryDirectory)
  8d) 80x25 TUI E2E: F8 tables (rhythm assign + user SysEx), SameMeas
      menu (: -> s), F6 Save As .rcp and .g36 into TemporaryDirectory

Run: .venv/bin/python tests/check_phase8.py
"""

import fcntl
import glob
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

from rcm98 import format_rcp, format_rcp_export, model  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
REF_DIR = os.path.join(HERE, "refs_corpus2")


def _build_sample_song():
    song = model.new_song(title="PHASE8 TEST", tracks=18, time_base=48,
                          tempo=128, beat_n=3, beat_d=4, key=2)
    song.play_bias = -2
    song.rhythm_assigns[0] = {"name": b"MyKick", "note_no": 36, "gate_time": 2}
    song.user_sysex[0] = (b"GMReset", bytes([0x7E, 0x7F, 0x09, 0x01, 0xF7]))
    tr = song.tracks[0]
    tr.memo = b"Lead"
    tr.measures = [
        [
            (model.PROGRAM, 0, 25, 0),
            (model.CONTROL, 0, 11, 110),
            (60, 48, 44, 100),
            (64, 48, 44, 95),
            (67, 48, 44, 90),
        ],
    ]
    model.rebuild_extracted(tr)
    return song


def check_8a(tmp):
    song = _build_sample_song()
    base_exp = model.expand_song(song)
    for ext, fn in (("rcp", format_rcp_export.export_rcp),
                    ("g36", format_rcp_export.export_g36)):
        dest = os.path.join(tmp, f"roundtrip.{ext}")
        fn(song, dest)
        reloaded = format_rcp.load_file(dest)
        assert reloaded.title_text() == "PHASE8 TEST"
        assert reloaded.tempo == 128
        assert (reloaded.beat_n, reloaded.beat_d) == (3, 4)
        assert reloaded.key == 2 and reloaded.play_bias == -2
        assert reloaded.rhythm_assigns[0]["name"].strip() == b"MyKick"
        assert reloaded.rhythm_assigns[0]["note_no"] == 36
        assert reloaded.rhythm_assigns[0]["gate_time"] == 2
        assert reloaded.user_sysex[0][0].strip() == b"GMReset"
        assert reloaded.user_sysex[0][1].startswith(bytes([0x7E, 0x7F, 0x09, 0x01]))
        re_exp = model.expand_song(reloaded)
        assert (re_exp.note_on_count, re_exp.total_ticks) == (
            base_exp.note_on_count, base_exp.total_ticks)
    print("8a PASS (RCP & G36 header/tables/events roundtrip)")


def check_8b(tmp):
    song = model.new_song(title="STRUCT TEST", time_base=48, tempo=120)
    tr = song.tracks[0]
    tr.measures = [
        [(60, 48, 44, 100), (64, 48, 44, 100)],  # meas 0: 2 notes (96 ticks)
        [],                                       # meas 1 -> SameMeas 0
        [
            (model.LOOP_START, 0, 0, 0),
            (67, 48, 44, 100),
            (model.LOOP_END, 3, 0, 0),            # 3 repeats -> 3 notes (144 ticks)
        ],
    ]
    model.set_same_measure(tr, 1, 0)
    model.rebuild_extracted(tr)
    exp = model.expand_song(song)
    assert exp.note_on_count == 7, exp.note_on_count  # 2 + 2 + 3
    assert exp.total_ticks == 96 + 96 + 144, exp.total_ticks

    for ext, fn in (("rcp", format_rcp_export.export_rcp),
                    ("g36", format_rcp_export.export_g36)):
        dest = os.path.join(tmp, f"struct.{ext}")
        fn(song, dest)
        reloaded = format_rcp.load_file(dest)
        re_exp = model.expand_song(reloaded)
        assert re_exp.note_on_count == 7, (ext, re_exp.note_on_count)
        assert re_exp.total_ticks == exp.total_ticks, (ext, re_exp.total_ticks)

    # Expand SameMeas in place
    assert model.expand_same_measure(tr, 1) is True
    assert tr.measures[1] == [(60, 48, 44, 100), (64, 48, 44, 100)]
    print("8b PASS (SameMeas & LoopStart/LoopEnd expand + RCP/G36 roundtrip)")


def check_8c(tmp):
    """Non-destructive roundtrip of all bundled corpus files into tmp."""
    files = sorted(glob.glob(os.path.join(REF_DIR, "*.RCP"))
                   + glob.glob(os.path.join(REF_DIR, "*.rcp"))
                   + glob.glob(os.path.join(REF_DIR, "*.G36")))
    assert len(files) >= 20, len(files)
    ok = 0
    for idx, src in enumerate(files):
        song = format_rcp.load_file(os.fsencode(src))
        # Compare pure music expansion (control files stay untouched in REF_DIR)
        song.ctrl_sysex.clear()
        orig_exp = model.expand_song(song)
        use_g36 = song.is_g
        if not use_g36:
            # Check if any track exceeds RCP 64KB or 8-bit ST/GT
            for t in song.tracks:
                if any(ev[0] < 0xF5 and ((len(ev) > 1 and ev[1] > 255)
                                         or (len(ev) > 2 and ev[2] > 255))
                       for m in t.measures for ev in m):
                    use_g36 = True
                    break
        ext = "g36" if use_g36 else "rcp"
        dest = os.path.join(tmp, f"c_{idx}.{ext}")
        try:
            if use_g36:
                format_rcp_export.export_g36(song, dest)
            else:
                format_rcp_export.export_rcp(song, dest)
        except model.RcmError:
            dest = os.path.join(tmp, f"c_{idx}.g36")
            format_rcp_export.export_g36(song, dest)
        reloaded = format_rcp.load_file(dest)
        reloaded.ctrl_sysex.clear()
        re_exp = model.expand_song(reloaded)
        assert (re_exp.note_on_count, re_exp.total_ticks) == (
            orig_exp.note_on_count, orig_exp.total_ticks), (
                os.path.basename(src),
                (orig_exp.note_on_count, orig_exp.total_ticks),
                (re_exp.note_on_count, re_exp.total_ticks))
        ok += 1
    print(f"8c PASS (non-destructive corpus roundtrip: {ok}/{len(files)} exact match)")


def check_tui_e2e(tmp):
    out_rcp = os.path.join(tmp, "tui_out.rcp")
    out_g36 = os.path.join(tmp, "tui_out.g36")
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
    # F8 (\x1b[19~) -> 1 (rhythm assign)
    send(b"\x1b[19~")
    send(b"1")
    send(b"1,SnareX,38,2\r")
    # F8 -> 2 (user sysex)
    send(b"\x1b[19~")
    send(b"2")
    send(b"0,GMRst|7E 7F 09 01 F7\r")

    # Edit TRK 1: insert 2 notes in meas 1, insert meas 2, set SameMeas -> 1
    send(b"\r", 0.3)
    send(b"\r")
    send(b"\r")
    send(b":")
    send(b"i")
    send(b":")
    send(b"s")
    send(b"1\r")
    disp = "\n".join(screen.display)
    assert "SameMeas" in disp and "MEAS 1" in disp, f"SameMeas not shown:\n{disp}"

    # Back to track screen -> F6 Save As .rcp -> F6 Save As .g36 -> Q
    send(b"\x1b", 0.3)
    send(b"\x1b[17~", 0.2)
    send(b"\x7f" * 120 + out_rcp.encode("utf-8") + b"\r", 0.3)
    send(b"\x1b[17~", 0.2)
    send(b"\x7f" * 120 + out_g36.encode("utf-8") + b"\r", 0.3)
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

    for p in (out_rcp, out_g36):
        assert os.path.exists(p), f"missing {p}"
        s = format_rcp.load_file(p)
        assert s.rhythm_assigns[0]["name"].strip() == b"SnareX"
        assert s.user_sysex[0][0].strip() == b"GMRst"
        exp = model.expand_song(s)
        assert exp.note_on_count == 4, (p, exp.note_on_count)  # 2 + SameMeas(2)
    print("8d TUI E2E PASS (F8 tables, SameMeas, Save As .rcp & .g36 -> 4 notes)")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_8a(tmp)
        check_8b(tmp)
        check_8c(tmp)
        check_tui_e2e(tmp)
    print("PHASE8 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

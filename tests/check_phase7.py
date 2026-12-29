#!/usr/bin/env python3
"""Phase 7 acceptance checks:
  7a) live MUTE / SOLO during playback without stopping
  7b) measure loop playback + metronome click track
  7c) MIDI output port switching + SMF SysEx preservation (GS detection)
  7d) 80x25 TUI E2E on GRAD94.RCP (GS BEND±12 header, Ctrl+L loop,
      Ctrl+K click, F7 null port, live MUTE while PLAYING, matrix 'a'
      add-drum-row)

Self-contained (uses generated songs + bundled tests/refs_corpus2/GRAD94.RCP).
Run: .venv/bin/python tests/check_phase7.py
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

import mido  # noqa: E402
import pyte  # noqa: E402

from rcm98 import format_smf, model, mt32gm  # noqa: E402
from rcm98.player import NullBackend, Player  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
GRAD94 = os.path.join(HERE, "refs_corpus2", "GRAD94.RCP")


class RecBackend:
    name = "recording"

    def __init__(self):
        self.msgs = []
        self.sysex = []

    def send(self, msg):
        self.msgs.append(msg)

    def send_sysex(self, data):
        self.sysex.append(bytes(data))

    def close(self):
        pass


def check_7a():
    song = model.new_song(tempo=240, time_base=48, beat_n=4, beat_d=4)
    # 8 consecutive 16th-note pulses (12 ticks each @ 240 BPM = 62.5 ms)
    song.tracks[0].measures[0] = [(60, 12, 6, 100)] * 16
    song.tracks[1].measures[0] = [(64, 12, 6, 100)] * 16
    model.rebuild_extracted(song.tracks[0])
    model.rebuild_extracted(song.tracks[1])

    be = RecBackend()
    pl = Player(song, be)
    pl.play(0)
    time.sleep(0.25)
    assert pl.state == "playing"
    # Mute track 0 live -- playback must stay playing
    song.tracks[0].mode ^= 1
    pl.sync_mute_solo()
    assert pl.state == "playing", "live mute stopped playback"
    mark = len(be.msgs)
    time.sleep(0.35)
    pl.stop()

    after = [m for m in be.msgs[mark:] if m.type == "note_on" and m.velocity > 0]
    ch0_after = [m for m in after if m.channel == 0]
    ch1_after = [m for m in after if m.channel == 1]
    assert len(ch1_after) >= 2, f"unmuted track stopped sounding: {after}"
    assert len(ch0_after) == 0, f"muted track kept sounding: {ch0_after}"
    print(f"7a PASS (live MUTE kept playing: ch0_after=0, ch1_after={len(ch1_after)})")


def check_7b():
    song = model.new_song(tempo=240, time_base=48, beat_n=1, beat_d=4)
    # 1 beat per measure @ 240 BPM = 0.25s per measure
    song.tracks[0].measures = [
        [(60, 48, 24, 100)],
        [(72, 48, 24, 100)],
    ]
    model.rebuild_extracted(song.tracks[0])

    be = RecBackend()
    pl = Player(song, be)
    pl.set_loop(0, 0)
    pl.metronome = True
    pl.play(0)
    time.sleep(0.75)
    pl.stop()

    notes = [(m.channel, m.note) for m in be.msgs
             if m.type == "note_on" and m.velocity > 0]
    c4_hits = [n for n in notes if n == (0, 60)]
    c5_hits = [n for n in notes if n == (0, 72)]
    clicks = [n for n in notes if n[0] == 9 and n[1] in (76, 77)]
    assert len(c4_hits) >= 2, f"loop did not repeat measure 1: {notes}"
    assert len(c5_hits) == 0, f"escaped loop into measure 2: {notes}"
    assert len(clicks) >= 2, f"metronome clicks missing: {notes}"
    print(f"7b PASS (loop repeats={len(c4_hits)}, clicks={len(clicks)})")


def check_7c(tmp):
    # Port switch to null
    song = model.new_song()
    pl = Player(song, RecBackend())
    info = pl.switch_output("null")
    assert isinstance(pl.backend, NullBackend) and "null" in info

    # SMF with GS SysEx -> song_kind == 'gs'
    gs_mid = os.path.join(tmp, "gs_test.mid")
    mid = mido.MidiFile(type=1, ticks_per_beat=48)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    # Roland GS Reset SysEx payload (without F0/F7)
    tr.append(mido.Message("sysex",
                           data=[0x41, 0x10, 0x42, 0x12, 0x40, 0x00, 0x7F, 0x00, 0x41],
                           time=0))
    tr.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=0))
    tr.append(mido.Message("note_off", channel=0, note=60, velocity=64, time=48))
    mid.save(gs_mid)
    loaded_gs = format_smf.load_file(gs_mid)
    assert mt32gm.song_kind(loaded_gs) == "gs", loaded_gs.ctrl_sysex

    # Plain SMF without GS SysEx -> song_kind == 'plain'
    pl_mid = os.path.join(tmp, "plain_test.mid")
    mid2 = mido.MidiFile(type=1, ticks_per_beat=48)
    tr2 = mido.MidiTrack()
    mid2.tracks.append(tr2)
    tr2.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=0))
    tr2.append(mido.Message("note_off", channel=0, note=60, velocity=64, time=48))
    mid2.save(pl_mid)
    loaded_pl = format_smf.load_file(pl_mid)
    assert mt32gm.song_kind(loaded_pl) == "plain"
    print("7c PASS (switch_output null; SMF GS SysEx preserved -> song_kind='gs')")


def check_tui_e2e():
    import _fixtures  # noqa: E402

    tmp_ctx = None
    if os.path.exists(GRAD94):
        song_path = GRAD94
    else:
        tmp_ctx = tempfile.TemporaryDirectory()
        song_path, _ = _fixtures.make_synthetic_gs_song(tmp_ctx.name, stem="P7_SYN_GS")
    try:
        _check_tui_e2e_impl(song_path)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _check_tui_e2e_impl(song_path):
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py", song_path])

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

    wait(1.2)
    disp = "\n".join(screen.display)
    # When FluidSynth starts (gm_translate=True), GS-MAP + BEND±12 appear;
    # if no FluidSynth, toggle G to verify header.
    if "GS-MAP" not in disp:
        send(b"g", 0.2)
        disp = "\n".join(screen.display)
    assert "GS-MAP" in disp and "BEND±12" in disp, f"GS BEND header missing:\n{disp}"

    # Switch to null port via F7 (\x1b[18~) -> 0
    send(b"\x1b[18~", 0.2)
    send(b"0", 0.2)
    disp = "\n".join(screen.display)
    assert "null" in disp, f"null port switch failed:\n{disp}"

    # Set loop 1-2 via Ctrl+L (\x0c), enable metronome via Ctrl+K (\x0b)
    send(b"\x0c", 0.2)
    send(b"1-2\r", 0.2)
    send(b"\x0b", 0.2)
    disp = "\n".join(screen.display)
    assert "LOOP:1-2" in disp and "CLICK" in disp, f"LOOP/CLICK missing:\n{disp}"

    # Start playback (F1 = \x1bOP), toggle MUTE (t) live, verify still PLAYING
    send(b"\x1bOP", 0.3)
    send(b"t", 0.3)
    disp = "\n".join(screen.display)
    assert "PLAYING" in disp, f"live MUTE stopped playback:\n{disp}"
    # Stop (F5 = \x1b[15~)
    send(b"\x1b[15~", 0.2)

    # Enter edit screen on TRK 1 (CH:10 Drums -> auto rhythm matrix),
    # add Cowbell (a -> 56 -> Enter)
    send(b"\r", 0.3)
    send(b"a", 0.2)
    send(b"56\r", 0.2)
    disp = "\n".join(screen.display)
    assert "Cowbell" in disp, f"added drum row Cowbell not shown:\n{disp}"

    # Back to track screen, Quit (dirty because of MUTE -> confirm y)
    send(b"\x1b", 0.2)
    send(b"q", 0.2)
    send(b"y", 0.3)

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
    print("7d TUI E2E PASS (GRAD94 GS BEND±12, port->null, LOOP, CLICK, live MUTE, add drum)")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_7a()
        check_7b()
        check_7c(tmp)
        check_tui_e2e()
    print("PHASE7 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

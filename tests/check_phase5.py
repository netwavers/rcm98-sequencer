#!/usr/bin/env python3
"""Phase 5 acceptance checks (5a..5d: new song, header conf, measure ops,
special event insertion/editing, range clipboard, undo/redo, and 80x25
TUI end-to-end composition -> SMF save -> reload).

Self-contained (no external corpus paths required).
Run: .venv/bin/python tests/check_phase5.py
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

from rcm98 import format_smf, format_smf_export, model  # noqa: E402
from rcm98.player import NullBackend, Player  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)


def check_5a():
    song = model.new_song()
    assert len(song.tracks) == 18
    assert song.time_base == 480 and song.tempo == 120
    assert (song.beat_n, song.beat_d) == (4, 4)
    assert song.tracks[0].midi_ch == 0
    assert song.tracks[9].midi_ch == 9 and song.tracks[9].memo_text() == "Drums"
    assert song.tracks[16].midi_ch == -1
    assert all(len(t.measures) == 1 for t in song.tracks)
    assert model.nominal_measure_ticks(song) == 1920

    # Key signature roundtrip
    for kb in list(range(0, 16)) + list(range(16, 32)):
        kn = model.key_name(kb)
        assert model.key_name(model.parse_key_name(kn)) == kn
    try:
        model.parse_key_name("H#")
        raise AssertionError("invalid key did not raise")
    except ValueError:
        pass

    # Player.load_song resets overrides and expands cleanly
    pl = Player(song, NullBackend())
    pl.set_override(0, 12)
    song2 = model.new_song(title="SECOND", tempo=140)
    pl.load_song(song2)
    assert pl.song is song2
    assert pl.program_overrides == {}
    assert pl.song_kind == "plain"
    print("5a PASS (new_song, key parse roundtrip, Player.load_song)")


def check_5b():
    song = model.new_song()
    tr = song.tracks[0]
    tr.measures[0] = [(60, 48, 44, 100), (64, 48, 44, 100)]
    m1 = model.insert_measure(tr, 0, before=False)
    assert m1 == 1 and len(tr.measures) == 2 and tr.measures[1] == []
    m0 = model.insert_measure(tr, 0, before=True)
    assert m0 == 0 and len(tr.measures) == 3 and tr.measures[0] == []
    assert tr.measures[1] == [(60, 48, 44, 100), (64, 48, 44, 100)]

    clip = model.copy_measure(tr, 1)
    model.paste_measure(tr, 2, clip)
    assert tr.measures[2] == clip and tr.measures[2] is not tr.measures[1]

    model.clear_measure(tr, 1)
    assert tr.measures[1] == []

    idx = model.delete_measure(tr, 1)
    assert idx == 1 and len(tr.measures) == 2
    idx = model.delete_measure(tr, 0)
    assert idx == 0 and len(tr.measures) == 1
    # Deleting the last remaining measure keeps 1 empty measure
    idx = model.delete_measure(tr, 0)
    assert idx == 0 and len(tr.measures) == 1 and tr.measures[0] == []
    print("5b PASS (insert/delete/clear/copy/paste measure)")


def check_5c(tmp):
    song = model.new_song()
    tr = song.tracks[0]
    for _k, _name, tmpl in model.SPECIAL_EVENT_SPECS:
        at = model.insert_event_after(tr, 0, len(tr.measures[0]) - 1, tmpl)
        assert tr.measures[0][at] == tmpl

    # Field editing for newly enabled special events
    tr.measures[0] = []
    i_prg = model.insert_event_after(tr, 0, -1, (model.PROGRAM, 0, 0, 0))
    model.set_event_field(song, tr, 0, i_prg, "gt", 25)
    assert tr.measures[0][i_prg] == (model.PROGRAM, 0, 25, 0)

    i_bnk = model.insert_event_after(tr, 0, i_prg, (model.BANK_PRG, 0, 0, 0))
    model.set_event_field(song, tr, 0, i_bnk, "gt", 10)
    model.set_event_field(song, tr, 0, i_bnk, "vel", 3)
    assert tr.measures[0][i_bnk] == (model.BANK_PRG, 0, 10, 3)

    i_tmp = model.insert_event_after(tr, 0, i_bnk, (model.TEMPO, 0, 64, 0))
    model.set_event_field(song, tr, 0, i_tmp, "gt", 96)  # 1.5x = 180 BPM
    model.set_event_field(song, tr, 0, i_tmp, "vel", 0)
    assert tr.measures[0][i_tmp] == (model.TEMPO, 0, 96, 0)

    i_aft = model.insert_event_after(tr, 0, i_tmp, (model.AFTER_C, 0, 0, 0))
    model.set_event_field(song, tr, 0, i_aft, "gt", 77)
    assert tr.measures[0][i_aft] == (model.AFTER_C, 0, 77, 0)

    i_ak = model.insert_event_after(tr, 0, i_aft, (model.AFTER_K, 0, 60, 0))
    model.set_event_field(song, tr, 0, i_ak, "gt", 64)
    model.set_event_field(song, tr, 0, i_ak, "vel", 55)
    assert tr.measures[0][i_ak] == (model.AFTER_K, 0, 64, 55)

    i_note = model.insert_note_after(song, tr, 0, i_ak)
    model.set_event_field(song, tr, 0, i_note, "st", 48)
    model.rebuild_extracted(tr)

    exp = model.expand_song(song)
    kinds = [ev[0] for _t, ev in exp.events]
    assert "program" in kinds and "after_ch" in kinds and "after_key" in kinds
    assert "note_on" in kinds

    dest = os.path.join(tmp, "special.mid")
    stats = format_smf_export.export_smf(song, dest)
    assert stats["notes"] == 1
    mid = mido.MidiFile(dest)
    msg_types = {m.type for t in mid.tracks for m in t}
    assert {"program_change", "control_change", "aftertouch", "polytouch",
            "note_on", "set_tempo"} <= msg_types
    print("5c PASS (special event insertion, field edit, SMF export)")


def check_5d():
    song = model.new_song()
    tr = song.tracks[0]
    tr.measures[0] = [
        (60, 48, 44, 100),
        (62, 48, 44, 100),
        (64, 48, 44, 100),
        (65, 48, 44, 100),
    ]
    base_st = model.measure_ticks(tr.measures[0])
    assert base_st == 192

    # Range copy & paste
    clip = model.copy_range(tr, 0, 1, 2)
    assert clip == [(62, 48, 44, 100), (64, 48, 44, 100)]

    # UndoStack across range delete + paste + duplicate + header edit
    undo = model.UndoStack()
    undo.push(song, "delete range")
    cur = model.delete_range(song, tr, 0, 1, 2)
    assert model.measure_ticks(tr.measures[0]) == base_st
    assert len(tr.measures[0]) == 2  # ST merged into event 0
    assert cur == 1

    undo.push(song, "paste")
    at = model.paste_events_after(tr, 0, 0, clip)
    assert at == 1 and len(tr.measures[0]) == 4

    undo.push(song, "dup")
    dup_at = model.duplicate_event(tr, 0, 0)
    assert dup_at == 1 and len(tr.measures[0]) == 5

    undo.push(song, "tempo")
    song.tempo = 150

    # Undo all 4 steps
    assert undo.undo(song) == "tempo" and song.tempo == 120
    assert undo.undo(song) == "dup" and len(tr.measures[0]) == 4
    assert undo.undo(song) == "paste" and len(tr.measures[0]) == 2
    assert undo.undo(song) == "delete range" and len(tr.measures[0]) == 4
    assert tr.measures[0][1] == (62, 48, 44, 100)
    assert undo.undo(song) is None

    # Redo 2 steps then push clears redo
    assert undo.redo(song) == "delete range" and len(tr.measures[0]) == 2
    assert undo.redo(song) == "paste" and len(tr.measures[0]) == 4
    assert undo.can_redo
    undo.push(song, "branch")
    assert not undo.can_redo
    print("5d PASS (range copy/delete/paste, duplicate, UndoStack)")


def check_tui_e2e(tmp):
    """Drive main.py with no arguments in a 80x25 pty:
    CONF title -> edit -> insert PRG + note -> copy/paste -> add measure ->
    jump -> undo/redo -> Save As SMF -> quit -> reload SMF."""
    out_mid = os.path.join(tmp, "composed.mid")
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
    disp = "\n".join(screen.display)
    assert "UNTITLED" in disp, f"blank song did not open:\n{disp}"

    # CONF: set tempo = 135
    send(b"h")
    send(b"2")
    send(b"\x7f\x7f\x7f135\r")
    disp = "\n".join(screen.display)
    assert "TEMPO:135" in disp, f"tempo not updated:\n{disp}"

    # Enter edit screen on TRK 1
    send(b"\r", 0.3)
    # Insert PROGRAM (I -> p), set PRG = 24
    send(b"i")
    send(b"p")
    send(b"24\r")
    # Insert a note (Enter -> C4, st=0, gt=480, vel=100), then set ST=480
    send(b"\r")
    send(b"\x1b[C")  # Right -> ST field
    send(b"480\r")
    # Duplicate note with Ctrl+D
    send(b"\x04")
    # Insert a 2nd measure (: -> i), insert a note there, then jump to meas 1
    send(b":")
    send(b"i")
    send(b"\r")
    send(b"j")
    send(b"1\r")
    # Undo and redo once
    send(b"u")
    send(b"\x12")  # Ctrl+R

    # Back to track screen (Esc)
    send(b"\x1b", 0.3)
    # Save As (F6 = \x1b[17~)
    send(b"\x1b[17~", 0.2)
    # Clear default buffer (send plenty of backspaces) and type out_mid
    send(b"\x7f" * 120 + out_mid.encode("utf-8") + b"\r", 0.4)
    # Quit (Q) -- should exit cleanly without prompt because Save cleared dirty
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
    assert "Traceback" not in blob, f"Traceback in TUI output:\n{blob[-800:]}"
    assert os.path.exists(out_mid), f"SMF not saved at {out_mid}"

    reloaded = format_smf.load_file(out_mid)
    assert reloaded.tempo == 135, reloaded.tempo
    exp = model.expand_song(reloaded)
    assert exp.note_on_count == 3, f"expected 3 notes, got {exp.note_on_count}"
    print(f"TUI E2E PASS (new->conf->ins->dup->meas->jump->undo/redo->save->reload: "
          f"tempo={reloaded.tempo}, notes={exp.note_on_count})")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_5a()
        check_5b()
        check_5c(tmp)
        check_5d()
        check_tui_e2e(tmp)
    print("PHASE5 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

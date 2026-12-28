#!/usr/bin/env python3
"""Phase 6 (per-measure chord detection + chord lane + MCP op='chords') checks:
  - I-V-vi-IV progression in F# major and C major
  - 6th vs relative m7 disambiguation (F#6 with F# bass vs D#m7 with D# bass; simple=True)
  - Slash chords (C/E), empty bars (N.C.), drum CH10 exclusion, SameMeas resolution
  - SessionController theory_analyze(op='chords')
  - Real-world Noel converted MIDI check (out/noel_stem_test/noel_stem_test_midi.rcp)
  - 80x25 TUI E2E: V toggles track chord lane & edit-screen header chord tag

Run: .venv/bin/python tests/check_chords.py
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

from rcm98 import controller, format_rcp, format_rcp_export, model, theory  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
NOEL_MIDI = os.path.join(PROJECT, "out", "noel_stem_test", "noel_stem_test_midi.rcp")


def _chord_bar(pitches: list[int], dur: int = 1920, vel: int = 100) -> list[tuple]:
    evs = []
    for i, p in enumerate(pitches):
        st = dur if i == len(pitches) - 1 else 0
        evs.append((p, st, dur, vel))
    return evs


def check_progressions():
    # F# major: F# -> C# -> D#m -> B -> (empty) -> SameMeas(0)
    song = model.new_song(title="F# PROG", tracks=12, key=model.parse_key_name("F#"))
    keys = song.tracks[0]
    keys.midi_ch = 0
    keys.memo = b"Piano"
    keys.measures = [
        _chord_bar([66, 70, 73]),  # F#
        _chord_bar([61, 65, 68]),  # C#
        _chord_bar([63, 66, 70]),  # D#m
        _chord_bar([59, 63, 66]),  # B
        [],                        # N.C.
        [(model.SAME_MEAS, 0, 0)], # SameMeas -> F#
    ]
    model.rebuild_extracted(keys)

    bass = song.tracks[1]
    bass.midi_ch = 1
    bass.memo = b"Bass"
    bass.measures = [
        [(42, 1920, 1800, 110)],   # F#2
        [(37, 1920, 1800, 110)],   # C#2
        [(39, 1920, 1800, 110)],   # D#2
        [(35, 1920, 1800, 110)],   # B1
        [],
        [(model.SAME_MEAS, 0, 0)],
    ]
    model.rebuild_extracted(bass)

    # Drum noise on CH10 must be ignored completely
    drm = song.tracks[9]
    drm.midi_ch = 9
    drm.measures = [_chord_bar([36, 38, 42, 49, 51]) for _ in range(6)]
    model.rebuild_extracted(drm)

    res = theory.detect_song_chords(song)
    assert res["key"] == "F#"
    assert res["bass_tracks"] == [2], res["bass_tracks"]
    labels = [m["chord"] for m in res["measures"]]
    assert labels == ["F#", "C#", "D#m", "B", "N.C.", "F#"], labels
    print("[PASS] F# I-V-vi-IV progression, N.C., drum exclusion & SameMeas resolution")


def check_6th_vs_relative_m7_and_slash():
    # Identical pitch-class set {F#, A#, C#, D#} -> F#6 with F# bass, D#m7 with D# bass
    song = model.new_song(title="AMBIG", tracks=4, key=model.parse_key_name("F#"))
    keys = song.tracks[0]
    keys.midi_ch = 0
    keys.memo = b"Pad"
    keys.measures = [
        _chord_bar([66, 70, 73, 75]),  # F#6 / D#m7
        _chord_bar([66, 70, 73, 75]),  # F#6 / D#m7
    ]
    model.rebuild_extracted(keys)
    bass = song.tracks[1]
    bass.midi_ch = 1
    bass.memo = b"Bass"
    bass.measures = [
        [(42, 1920, 1800, 110)],       # F#2 bass -> F#6
        [(39, 1920, 1800, 110)],       # D#2 bass -> D#m7
    ]
    model.rebuild_extracted(bass)

    res_full = theory.detect_song_chords(song)
    labels_full = [m["chord"] for m in res_full["measures"]]
    assert labels_full == ["F#6", "D#m7"], labels_full

    res_simple = theory.detect_song_chords(song, simple=True)
    labels_simple = [m["chord"] for m in res_simple["measures"]]
    assert labels_simple == ["F#", "D#m7"], labels_simple

    # Slash chord test (default include_slash=True): C major triad with E bass
    s2 = model.new_song(title="SLASH", tracks=4, key=0)
    s2.tracks[0].measures = [_chord_bar([60, 64, 67])]
    model.rebuild_extracted(s2.tracks[0])
    s2.tracks[1].memo = b"Bass"
    s2.tracks[1].measures = [[(40, 1920, 1800, 110)]]  # E2
    model.rebuild_extracted(s2.tracks[1])
    rs = theory.detect_song_chords(s2)
    assert rs["include_slash"] is True
    assert rs["measures"][0]["chord"] == "C/E", rs["measures"][0]
    rs_off = theory.detect_song_chords(s2, include_slash=False)
    assert rs_off["measures"][0]["chord"] == "C", rs_off["measures"][0]

    # MCP SessionController op='chords'
    ctrl = controller.SessionController(song=song, audio_mode="null")
    r_mcp = ctrl.theory_analyze("chords", start_meas=1, end_meas=2)
    assert r_mcp["ok"] and [m["chord"] for m in r_mcp["measures"]] == ["F#6", "D#m7"]
    assert r_mcp["split_bars"] == "auto" and r_mcp["include_slash"] is True
    r_bad = ctrl.theory_analyze("chords", split_bars="bogus")
    assert not r_bad["ok"], r_bad
    ctrl.close()
    print("[PASS] F#6 vs D#m7 disambiguation, simple mode, slash chords & MCP op='chords'")


def check_split_bars_and_hybrid_slash():
    # 1) Mid-bar chord change (F# -> C#) with a tie note sustaining across beat 2
    song = model.new_song(title="SPLIT", tracks=4, key=model.parse_key_name("F#"))
    keys = song.tracks[0]
    keys.midi_ch = 0
    keys.memo = b"Piano"
    # Bar 1: F# (beats 0..2), C# (beats 2..4); F#4 ties across the split? No, C#4 (61/73) sustains across beat 2
    bar1_keys = [
        (73, 0, 1920, 100),   # C#5 sustains full bar (common tone across F# -> C#)
        (66, 0, 960, 100),    # F#4 half 1
        (70, 960, 960, 100),  # A#4 half 1
        (65, 0, 960, 100),    # F4 (E#4) half 2
        (68, 960, 960, 100),  # G#4 half 2
    ]
    # Bar 2: single F# chord with a brief 16th passing tone G#4 on beat 3.5 -> must NOT split
    bar2_keys = [
        (66, 0, 1920, 100),
        (70, 0, 1920, 100),
        (73, 1440, 1920, 100),
        (68, 480, 120, 80),   # brief passing tone
    ]
    # Bar 3: inversion F#/A#
    bar3_keys = _chord_bar([66, 70, 73])
    # Bar 4: hybrid non-chord-tone slash B/C# (IV/V in F# major)
    bar4_keys = _chord_bar([59, 63, 66])
    # Bar 5: genuine F#maj7 (must NOT turn into A#m/F#)
    bar5_keys = _chord_bar([66, 70, 73, 77])
    # Bar 6: genuine C#sus4 (must NOT turn into B/C#)
    bar6_keys = _chord_bar([61, 66, 68])
    keys.measures = [bar1_keys, bar2_keys, bar3_keys, bar4_keys, bar5_keys, bar6_keys]
    model.rebuild_extracted(keys)

    bass = song.tracks[1]
    bass.midi_ch = 1
    bass.memo = b"Bass"
    bass.measures = [
        [(42, 960, 900, 110), (37, 960, 900, 110)],  # F#2 -> C#2
        [(42, 1920, 1800, 110)],                      # F#2
        [(46, 1920, 1800, 110)],                      # A#2 -> F#/A#
        [(37, 1920, 1800, 110)],                      # C#2 -> B/C#
        [(42, 1920, 1800, 110)],                      # F#2 -> F#maj7
        [(37, 1920, 1800, 110)],                      # C#2 -> C#sus4
    ]
    model.rebuild_extracted(bass)

    res = theory.detect_song_chords(song, split_bars="auto")
    m1, m2, m3, m4, m5, m6 = res["measures"]
    assert m1["chord"] == "F# -> C#", m1
    assert len(m1["segments"]) == 2
    assert (m1["segments"][0]["start_beat"], m1["segments"][0]["end_beat"]) == (0.0, 2.0), m1["segments"]
    assert (m1["segments"][1]["start_beat"], m1["segments"][1]["end_beat"]) == (2.0, 4.0), m1["segments"]
    assert len(m2["segments"]) == 1 and m2["chord"] == "F#", m2
    assert m3["chord"] == "F#/A#", m3
    assert m4["chord"] == "B/C#", m4
    assert m5["chord"] == "F#maj7", m5
    assert m6["chord"] == "C#sus4", m6
    assert res["summary"]["split_measures"] == 1, res["summary"]

    res_none = theory.detect_song_chords(song, split_bars="none")
    assert all(len(m["segments"]) <= 1 for m in res_none["measures"]), res_none["measures"]
    assert res_none["summary"]["split_measures"] == 0

    res_half = theory.detect_song_chords(song, split_bars="half")
    assert res_half["measures"][0]["chord"] == "F# -> C#", res_half["measures"][0]

    # Hybrid slash in C major: F/G
    sc = model.new_song(title="F_OVER_G", tracks=4, key=0)
    sc.tracks[0].memo = b"Keys"
    sc.tracks[0].measures = [_chord_bar([65, 69, 72])]  # F triad
    model.rebuild_extracted(sc.tracks[0])
    sc.tracks[1].memo = b"Bass"
    sc.tracks[1].measures = [[(43, 1920, 1800, 110)]]   # G2
    model.rebuild_extracted(sc.tracks[1])
    rc = theory.detect_song_chords(sc, key_sig="C")
    assert rc["measures"][0]["chord"] == "F/G", rc["measures"][0]
    print("[PASS] adaptive half-bar split (F# -> C#), passing-tone stability, inversions (F#/A#), hybrids (B/C#, F/G)")


def check_real_noel_chords():
    if not os.path.isfile(NOEL_MIDI):
        print("[SKIP] Noel converted MIDI not present")
        return
    song = format_rcp.load_file(NOEL_MIDI)
    res = theory.detect_song_chords(song)
    assert res["key"] == "F#", res["key"]
    assert 3 in res["bass_tracks"], res["bass_tracks"]
    assert res["summary"]["non_empty_measures"] >= 100, res["summary"]
    assert res["summary"]["split_measures"] >= 15, res["summary"]
    top = [item["chord"] for item in res["summary"]["top_chords"]]
    fsharp_diatonic_roots = {"F#", "C#", "D#m", "B", "G#m", "A#m"}
    hits = [c for c in top[:6] if any(c.startswith(r) for r in fsharp_diatonic_roots)]
    assert len(hits) >= 4, (top, res["summary"]["progression"])
    sample_22_28 = [(m["meas"], m["chord"]) for m in res["measures"] if 22 <= m["meas"] <= 28]
    print(f"[PASS] real Noel MIDI chords (key={res['key']}, bass={res['bass_tracks']}, split={res['summary']['split_measures']}, top={res['summary']['top_chords'][:6]})")
    print(f"       bars 22-28: {sample_22_28}")


def check_tui_e2e(tmp):
    g36_path = os.path.join(tmp, "chords_tui.g36")
    song = model.new_song(title="CHORD TUI", tracks=4, key=model.parse_key_name("F#"))
    song.tracks[0].memo = b"Piano"
    song.tracks[0].measures = [
        [
            (66, 0, 960, 100), (70, 0, 960, 100), (73, 960, 960, 100),
            (61, 0, 960, 100), (65, 0, 960, 100), (68, 960, 960, 100),
        ],  # F# -> C#
        _chord_bar([59, 63, 66]),  # B/C#
        _chord_bar([63, 66, 70]),  # D#m
        _chord_bar([59, 63, 66]),  # B
    ]
    model.rebuild_extracted(song.tracks[0])
    song.tracks[1].memo = b"Bass"
    song.tracks[1].measures = [
        [(42, 960, 900, 110), (37, 960, 900, 110)],
        [(37, 1920, 1800, 110)],
        [(39, 1920, 1800, 110)],
        [(35, 1920, 1800, 110)],
    ]
    model.rebuild_extracted(song.tracks[1])
    format_rcp_export.export_g36(song, g36_path)

    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py", g36_path])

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
    # Toggle chord lane ON with V
    send(b"v", 0.3)
    disp = "\n".join(screen.display)
    assert "CHORDS [F#]:" in disp and "1:F#→C#" in disp and "2:B/C#" in disp, f"chord lane missing:\n{disp}"

    # Enter edit screen -> header shows [F# -> C#]
    send(b"\r", 0.3)
    disp_ed = "\n".join(screen.display)
    assert "[F# -> C#]" in disp_ed, f"edit chord tag missing:\n{disp_ed}"

    # Back to track screen -> toggle OFF
    send(b"\x1b", 0.25)
    send(b"v", 0.25)
    disp_off = "\n".join(screen.display)
    assert "CHORD LANE OFF" in disp_off, disp_off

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
        raise AssertionError("TUI did not exit cleanly")
    assert os.waitstatus_to_exitcode(status) == 0
    assert "Traceback" not in b"".join(raw).decode("utf-8", errors="replace")
    print("[PASS] 80x25 TUI E2E (V chord lane shows F#→C# & B/C#, edit header [F# -> C#], V OFF)")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_progressions()
        check_6th_vs_relative_m7_and_slash()
        check_split_bars_and_hybrid_slash()
        check_real_noel_chords()
        check_tui_e2e(tmp)
    print("CHORD CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

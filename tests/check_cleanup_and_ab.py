#!/usr/bin/env python3
"""Phase 4 (cleanup transforms) & Phase 5 (quality report + A/B preview) checks:
  - theory scale helpers (scale_pitch_classes, is_in_scale, nearest_scale_pitch)
  - transform_scale_filter (remove / snap / same-tick dedup / drum CH10 guard)
  - transform_merge_splits & transform_min_duration & cleanup_track (dry_run + ΣST invariant + Undo)
  - theory.analyze_track_quality before/after cleanup
  - audio_to_midi quality report attachment & a2m_links G36+sidecar roundtrip
  - AbPreview / player_transport('ab_preview') cycle & full MUTE/SOLO restore
  - 80x25 TUI E2E: D->k cleanup, D->q quality, X A/B preview cycle

Run: .venv/bin/python tests/check_cleanup_and_ab.py
"""

import fcntl
import math
import os
import pty
import select
import struct
import sys
import tempfile
import termios
import time
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import numpy as np  # noqa: E402
import pyte  # noqa: E402

from rcm98 import (  # noqa: E402
    audio_to_midi,
    controller,
    format_rcp,
    format_rcp_export,
    model,
    theory,
)

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)


def _make_sine_wav(path: str, freq: float = 440.0, dur: float = 1.2, sr: int = 44100):
    t = np.arange(int(dur * sr), dtype=np.float32) / sr
    sig = 0.5 * np.sin(2.0 * math.pi * freq * t)
    pcm = (sig * 32767.0).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def check_scale_helpers():
    c_pcs = theory.scale_pitch_classes("C")
    assert c_pcs == frozenset({0, 2, 4, 5, 7, 9, 11})
    assert theory.is_in_scale(60, "C") is True
    assert theory.is_in_scale(61, "C") is False
    # In C major, C# (61) sits between C (60, profile=6.35) and D (62, profile=3.48) -> C (60)
    assert theory.nearest_scale_pitch(61, "C") == 60
    # In F# major, F# (66), A# (70), C# (61), B (59), D# (63), G# (68), E# (65)
    assert theory.scale_pitch_classes("F#") == frozenset({6, 8, 10, 11, 1, 3, 5})
    assert theory.is_in_scale(60, "F#") is False  # C natural is out of F# major
    print("[PASS] theory scale helpers (C, F#, profile-weighted snap)")


def check_cleanup_and_quality():
    song = model.new_song(title="CLEAN TEST", tracks=12, tempo=120)
    song.key = model.parse_key_name("C")
    tr = song.tracks[0]
    tr.midi_ch = 0
    tr.memo = b"Lead"
    # Total nominal = 1920 ticks:
    #   C4 split into two fragments (gap=20 <= 60)
    #   C#4 (61) out-of-scale note
    #   E4 (64) very short note (gt=30 < 60)
    #   G4 (67) clean note
    #   rest fills out 1920
    tr.measures = [[
        (60, 200, 180, 90),
        (60, 280, 240, 100),  # gap = 200 - 180 = 20 -> merge!
        (61, 480, 440, 95),   # out of C major
        (64, 480, 30, 80),    # short (< 60)
        (67, 480, 440, 100),  # clean
    ]]
    model.rebuild_extracted(tr)
    assert model.measure_ticks(tr.measures[0]) == 1920

    q_before = theory.analyze_track_quality(song, 0)
    assert q_before["note_count"] == 5
    assert q_before["out_of_scale_count"] == 1
    assert q_before["split_candidate_count"] == 1
    assert q_before["short_note_count"] == 1

    # Dry-run leaves track untouched
    dry = model.cleanup_track(song, tr, scale_mode="remove", min_gt=60, dry_run=True)
    assert dry["merged_splits"] == 1
    assert dry["removed_out_of_scale"] == 1
    assert dry["removed_short"] == 1
    assert dry["notes_before"] == 5 and dry["notes_after"] == 2
    assert theory.analyze_track_quality(song, 0)["note_count"] == 5

    # Real run via SessionController + Undo
    ctrl = controller.SessionController(song=song, audio_mode="null")
    r_cl = ctrl.transform(track=1, op="cleanup", scale_mode="remove", min_gt=60)
    assert r_cl["ok"] and r_cl["notes_after"] == 2, r_cl
    assert model.measure_ticks(ctrl.song.tracks[0].measures[0]) == 1920
    q_after = ctrl.theory_analyze("quality", track=1)
    assert q_after["ok"] and q_after["out_of_scale_count"] == 0 and q_after["split_candidate_count"] == 0

    # Undo restores original 5 notes
    assert ctrl.song_history("undo")["ok"]
    assert theory.analyze_track_quality(ctrl.song, 0)["note_count"] == 5

    # Scale snap with same-tick deduplication (C4 + C#4 at tick 0 -> single C4)
    tr_s = ctrl.song.tracks[1]
    tr_s.measures = [[(60, 0, 440, 100), (61, 480, 440, 90), (60, 1440, 0, 0)]]
    model.rebuild_extracted(tr_s)
    rs = model.transform_scale_filter(ctrl.song, tr_s, 0, 0, 2, "C", mode="snap")
    assert rs["removed"] == 1 and model.measure_ticks(tr_s.measures[0]) == 1920

    # Drum track (CH10, tracks[9]) is protected from scale filter
    drm = ctrl.song.tracks[9]
    drm.measures = [[(36, 480, 100, 100), (37, 1440, 100, 100)]]  # 37=C#2 (out of C)
    model.rebuild_extracted(drm)
    rd = model.transform_scale_filter(ctrl.song, drm, 0, 0, 1, "C", mode="remove")
    assert rd["skipped_drums"] is True and rd["changed"] == 0
    assert theory.analyze_track_quality(ctrl.song, 9)["out_of_scale_ratio"] is None
    ctrl.close()
    print("[PASS] cleanup transforms, ΣST invariant, Undo, snap dedup, drum guard & quality report")


def check_a2m_quality_links_and_ab(tmp):
    wav = _make_sine_wav(os.path.join(tmp, "vox.wav"), freq=440.0, dur=1.2)
    ctrl = controller.SessionController(audio_mode="null")
    assert ctrl.song_new(title="AB TEST", tempo=120.0, key="C")["ok"]
    assert ctrl.audio_track_op("add", path=wav, name="Vocal")["ok"]

    r_tm = ctrl.audio_track_op("to_midi", audio_track=1, mode="mono", quantize=16)
    assert r_tm["ok"] and "quality" in r_tm, r_tm
    assert r_tm["quality"]["note_count"] == r_tm["notes"]
    t_num = r_tm["target_track"]
    assert ctrl.song.a2m_links.get(t_num - 1) == 0

    # Roundtrip a2m_links through G36 + sidecar
    g36_path = os.path.join(tmp, "linked.g36")
    format_rcp_export.export_g36(ctrl.song, g36_path)
    re = format_rcp.load_file(g36_path)
    assert re.a2m_links == {t_num - 1: 0}, re.a2m_links

    # Set initial custom mute/solo state and verify full restore
    ctrl.song.tracks[2].mode |= 1  # muted
    ctrl.song.audio_tracks[0].muted = True

    r_a = ctrl.player_transport("ab_preview", ab_mode="audio", track=t_num)
    assert r_a["ok"] and r_a["ab_preview"]["mode"] == "audio"
    assert ctrl.song.audio_tracks[0].solo is True and ctrl.song.audio_tracks[0].muted is False
    assert ctrl.song.tracks[t_num - 1].solo is False

    r_m = ctrl.player_transport("ab_preview", ab_mode="midi")
    assert r_m["ok"] and r_m["ab_preview"]["mode"] == "midi"
    assert ctrl.song.tracks[t_num - 1].solo is True
    assert ctrl.song.audio_tracks[0].solo is False

    r_b = ctrl.player_transport("ab_preview", ab_mode="both")
    assert r_b["ok"] and r_b["ab_preview"]["mode"] == "both"
    assert ctrl.song.tracks[t_num - 1].solo is True and ctrl.song.audio_tracks[0].solo is True

    r_r = ctrl.player_transport("ab_preview", ab_mode="restore")
    assert r_r["ok"] and r_r["ab_preview"]["active"] is False
    assert ctrl.song.tracks[2].muted is True
    assert ctrl.song.audio_tracks[0].muted is True and ctrl.song.audio_tracks[0].solo is False
    ctrl.close()
    print("[PASS] A2M quality report, a2m_links G36+sidecar roundtrip & A/B preview restore")


def check_tui_e2e(tmp):
    wav = _make_sine_wav(os.path.join(tmp, "stem.wav"), freq=440.0, dur=0.8)
    g36_path = os.path.join(tmp, "tui_p45.g36")
    song = model.new_song(title="TUI P45", tempo=120.0, key=0)
    song.tracks[0].measures = [[(60, 480, 440, 100), (61, 480, 440, 95), (67, 960, 440, 100)]]
    model.rebuild_extracted(song.tracks[0])
    song.audio_tracks.append(model.AudioTrack(name="Stem", clips=[model.AudioClip(path=wav)]))
    song.a2m_links[0] = 0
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
    # D -> q (quality report on TRK1)
    send(b"dq", 0.25)
    disp = "\n".join(screen.display)
    assert "QUAL:" in disp and "3n" in disp, f"quality not shown:\n{disp}"

    # D -> k (cleanup TRK1 -> removes C#4)
    send(b"dk", 0.25)
    disp = "\n".join(screen.display)
    assert "3->2n" in disp, f"cleanup status not shown:\n{disp}"

    # X cycle: OFF -> A -> B -> A+B -> OFF
    send(b"x", 0.2)
    assert "AB:AUD" in "\n".join(screen.display)
    send(b"x", 0.2)
    assert "AB:MID" in "\n".join(screen.display)
    send(b"x", 0.2)
    assert "AB:A+B" in "\n".join(screen.display)
    send(b"x", 0.2)
    assert "restored" in "\n".join(screen.display)

    # Quit (confirm dirty with y)
    send(b"qy", 0.3)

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
    print("[PASS] 80x25 TUI E2E (D->q quality, D->k cleanup, X A/B cycle)")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_scale_helpers()
        check_cleanup_and_quality()
        check_a2m_quality_links_and_ab(tmp)
        check_tui_e2e(tmp)
    print("CLEANUP & AB CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

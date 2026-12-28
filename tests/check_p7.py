#!/usr/bin/env python3
"""Phase 7 verification suite:
  7A: Section markers (CRUD, Suno lyrics import w/ explicit @meas & proportional,
      sidecar v2 roundtrip, Undo/Redo, pure-MIDI no sidecar, MCP song_config/song_info)
  7B: Stem region gain automation & Suno late-rhythm patch (real-time AudioEngine vs
      offline ffmpeg render RMS parity, auto_boost & duck, sidecar v2, MCP)
  7C: 2-take bar-by-bar comparison & comping (Audio takes w/ crossfades & source mute,
      MIDI takes w/ scale purity & Undo)
  7D: 80x25 TUI E2E (H->8->1 add 2,Chorus, J jump to Chorus & §Chorus header,
      Audio Edit G->3 Suno late duck & AUTO:1 header, clean quit)

Run: .venv/bin/python tests/check_p7.py
"""

from __future__ import annotations

import array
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402
import pyte  # noqa: E402

from rcm98 import (  # noqa: E402
    audio_analysis,
    audio_engine,
    controller,
    format_project,
    format_rcp,
    format_rcp_export,
    model,
    render,
    theory,
)

SR = 44100


def _write_stereo_wav(path: str, mono_f32: np.ndarray, sr: int = SR) -> str:
    clipped = np.clip(mono_f32, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    stereo = np.stack([pcm, pcm], axis=1).reshape(-1)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return path


def _read_wav_mono_f32(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if ch == 2:
        arr = 0.5 * (arr[0::2] + arr[1::2])
    return arr, sr


def _rms_db(x: np.ndarray) -> float:
    r = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    return -80.0 if r <= 1e-6 else 20.0 * math.log10(r)


def _bar_song(n_bars: int, tempo: float = 120.0, key: str = "C") -> model.Song:
    song = model.new_song(title="P7 TEST", tracks=6, time_base=480, tempo=tempo)
    song.key = model.parse_key_name(key)
    nominal = model.nominal_measure_ticks(song)
    for t in song.tracks:
        t.measures = [[(model.CONTROL, nominal, 7, 100)] if t is song.tracks[0] else [] for _ in range(n_bars)]
        model.rebuild_extracted(t)
    return song


def check_7a_sections(tmp: str) -> None:
    song = _bar_song(16)
    undo = model.UndoStack()

    # Pure MIDI song without sections -> NO sidecar generated
    pure_path = os.path.join(tmp, "pure.g36")
    format_rcp_export.export_g36(song, pure_path)
    assert not os.path.exists(format_project.sidecar_path(pure_path))

    # CRUD + Undo/Redo
    undo.push(song, "add sections")
    model.set_section_marker(song, 8, "Chorus", "Line A\nLine B")
    model.set_section_marker(song, 0, "Intro")
    assert [s.name for s in song.sections] == ["Intro", "Chorus"]
    assert model.section_at_measure(song, 7).name == "Intro"
    assert model.section_at_measure(song, 8).name == "Chorus"
    assert model.section_at_measure(song, 12).name == "Chorus"
    assert model.remove_section_marker(song, 0) is True
    assert model.section_at_measure(song, 3) is None

    undo.undo(song)
    assert song.sections == []
    undo.redo(song)
    assert len(song.sections) == 1 and song.sections[0].name == "Chorus"

    # Suno lyrics parse: explicit @meas + proportional
    suno_explicit = """
[Intro @1]
[Verse 1 @5]
First line
Second line
[Chorus @9]
Big hook line
"""
    parsed = model.parse_suno_lyrics_sections(suno_explicit, total_measures=16)
    assert [(s.meas + 1, s.name) for s in parsed] == [(1, "Intro"), (5, "Verse 1"), (9, "Chorus")], parsed
    assert "Big hook line" in parsed[2].lyrics

    suno_prop = """
[Intro]
[Verse 1]
A
B
C
D
[Chorus]
E
F
G
H
[Outro]
"""
    parsed_p = model.parse_suno_lyrics_sections(suno_prop, total_measures=32)
    assert len(parsed_p) == 4
    ms = [s.meas for s in parsed_p]
    assert ms == sorted(ms) and len(set(ms)) == 4 and ms[0] == 0 and ms[-1] < 32, ms

    # Sidecar v2 roundtrip (preserving unknown sidecar_extras['synth'])
    song.sections = parsed
    song.sidecar_extras = {"synth": {"plugin": "fluidsynth", "preset": "fluidr3"}}
    sec_path = os.path.join(tmp, "with_sec.g36")
    format_rcp_export.export_g36(song, sec_path)
    sc_file = format_project.sidecar_path(sec_path)
    assert os.path.isfile(sc_file)
    reloaded = format_rcp.load_file(sec_path)
    assert [(s.meas + 1, s.name) for s in reloaded.sections] == [(1, "Intro"), (5, "Verse 1"), (9, "Chorus")]
    assert reloaded.sidecar_extras.get("synth", {}).get("preset") == "fluidr3"

    # MCP song_config(section_op=...) & song_info()["sections"]
    ctrl = controller.SessionController(song=_bar_song(16), audio_mode="null")
    r1 = ctrl.song_config(section_op="set", section_meas=1, section_name="Intro")
    assert r1["ok"] and len(r1["sections"]) == 1
    r2 = ctrl.song_config(section_op="import_suno", section_lyrics=suno_explicit)
    assert r2["ok"] and [s["name"] for s in r2["sections"]] == ["Intro", "Verse 1", "Chorus"]
    info = ctrl.song_info()
    assert len(info["sections"]) == 3
    r3 = ctrl.song_config(section_op="remove", section_meas=5)
    assert r3["ok"] and [s["name"] for s in r3["sections"]] == ["Intro", "Chorus"]
    r4 = ctrl.song_config(section_op="list")
    assert r4["ok"] and len(r4["sections"]) == 2
    r5 = ctrl.song_config(sections=[{"time_sec": 0.0, "name": "Start"}, {"time_sec": 4.0, "name": "Bar3"}])
    assert r5["ok"] and [(s["meas"], s["name"]) for s in r5["sections"]] == [(1, "Start"), (3, "Bar3")], r5
    r6 = ctrl.song_config(section_op="clear")
    assert r6["ok"] and r6["sections"] == []
    ctrl.close()
    print("[PASS] 7A section markers (CRUD, Suno parse, sidecar v2, Undo/Redo, MCP)")


def check_7b_gain_automation(tmp: str) -> None:
    # 120 BPM 4/4 -> 1 bar = 2.0 sec; 4 bars = 8.0 sec
    song = _bar_song(4, tempo=120.0)
    t = np.arange(int(8.0 * SR), dtype=np.float32) / float(SR)
    tone = 0.5 * np.sin(2.0 * math.pi * 440.0 * t).astype(np.float32)
    wav_path = _write_stereo_wav(os.path.join(tmp, "const_tone.wav"), tone)

    song.audio_tracks.append(
        model.AudioTrack(
            name="Tone",
            clips=[model.AudioClip(path=wav_path, start_meas=0)],
            gain_automation=[
                model.AudioGainRegion(start_meas=2, end_meas=4, gain_db=-6.0, ramp_sec=0.05, label="half down")
            ],
        )
    )
    # Track 0 already has only silent CC events (no notes) so measure_offsets keep nominal ticks.

    # Real-time AudioEngine check
    eng = audio_engine.AudioEngine(song, null_output=True)
    exp = model.expand_song(song, include_muted=True)
    eng.prepare(exp)
    # Measure mid bars (bar 1: 0.5..1.5s, bar 3: 4.5..5.5s) well clear of 0.05s ramp
    blk_early = eng.render_block(int(0.5 * SR), int(1.0 * SR), apply_smoothing=False)
    blk_late = eng.render_block(int(4.5 * SR), int(1.0 * SR), apply_smoothing=False)
    rt_diff = _rms_db(blk_late[:, 0]) - _rms_db(blk_early[:, 0])
    eng.close()
    assert abs(rt_diff - (-6.0)) <= 0.4, f"RT automation diff expected -6.0dB, got {rt_diff:.2f}dB"

    # Offline ffmpeg render check
    out_wav = os.path.join(tmp, "auto_render.wav")
    render.render_audio(song, out_wav, overwrite=True, tail_sec=0.0, include_audio=True)
    off_mono, off_sr = _read_wav_mono_f32(out_wav)
    off_early = _rms_db(off_mono[int(0.5 * off_sr):int(1.5 * off_sr)])
    off_late = _rms_db(off_mono[int(4.5 * off_sr):int(5.5 * off_sr)])
    off_diff = off_late - off_early
    assert abs(off_diff - (-6.0)) <= 0.5, f"Offline render diff expected -6.0dB, got {off_diff:.2f}dB"

    # Sidecar v2 roundtrip preserves gain_automation
    g36_path = os.path.join(tmp, "auto_test.g36")
    format_rcp_export.export_g36(song, g36_path)
    rel = format_rcp.load_file(g36_path)
    assert len(rel.audio_tracks[0].gain_automation) == 1
    ra = rel.audio_tracks[0].gain_automation[0]
    assert (ra.start_meas, ra.end_meas, ra.gain_db) == (2, 4, -6.0)

    # Suno late-rhythm sag test: 8 bars @ 120 BPM (16s), bars 5-8 drop -6.0 dB
    song_s = _bar_song(8, tempo=120.0)
    t8 = np.arange(int(16.0 * SR), dtype=np.float32) / float(SR)
    # Pulse-modulated 100 Hz drum-like tone
    env8 = np.where((t8 % 0.5) < 0.25, 1.0, 0.2).astype(np.float32)
    amp8 = np.where(t8 < 8.0, 0.6, 0.6 * (10.0 ** (-6.0 / 20.0))).astype(np.float32)
    drum8 = (amp8 * env8 * np.sin(2.0 * math.pi * 100.0 * t8)).astype(np.float32)
    d_wav = _write_stereo_wav(os.path.join(tmp, "suno_drums.wav"), drum8)
    song_s.audio_tracks.append(model.AudioTrack(name="Drums", clips=[model.AudioClip(path=d_wav, start_meas=0)]))

    patch = audio_analysis.analyze_suno_rhythm_patch(song_s, 0, mode="auto_boost")
    assert patch["drop_db"] >= 5.0, patch
    assert len(patch["regions"]) >= 1
    assert patch["regions"][0]["gain_db"] >= 4.0, patch["regions"]

    duck = audio_analysis.analyze_suno_rhythm_patch(song_s, 0, mode="duck")
    assert len(duck["regions"]) == 1 and duck["regions"][0]["gain_db"] == -60.0, duck

    # MCP audio_track_op suno_rhythm_patch + gain_auto_add/list/clear
    ctrl = controller.SessionController(song=song_s, audio_mode="null")
    rp = ctrl.audio_track_op("suno_rhythm_patch", audio_track=1, mode="auto_boost", apply=True)
    assert rp["ok"] and rp["applied"] is True and len(ctrl.song.audio_tracks[0].gain_automation) >= 1
    rl = ctrl.audio_track_op("gain_auto_list", audio_track=1)
    assert rl["ok"] and len(rl["gain_automation"]) >= 1
    rc = ctrl.audio_track_op("gain_auto_clear", audio_track=1)
    assert rc["ok"] and len(ctrl.song.audio_tracks[0].gain_automation) == 0
    ra_res = ctrl.audio_track_op("gain_auto_add", audio_track=1, start_meas=5, end_meas=8, gain_db=-3.0, ramp_sec=0.1)
    assert ra_res["ok"] and ctrl.song.audio_tracks[0].gain_automation[0].start_meas == 4
    ctrl.close()
    print(f"[PASS] 7B gain automation (RT={rt_diff:.2f}dB, ffmpeg={off_diff:.2f}dB, Suno drop={patch['drop_db']:.2f}dB)")


def check_7c_comping(tmp: str) -> None:
    # Audio 2-take: 4 bars @ 120 BPM (8.0s)
    # Take A: bright loud bars 1-2 (0..4s), quiet muffled bars 3-4 (4..8s)
    # Take B: quiet muffled bars 1-2 (0..4s), bright loud bars 3-4 (4..8s)
    t = np.arange(int(8.0 * SR), dtype=np.float32) / float(SR)
    # Transient clicks every 0.5s + high harmonic brightness on "good" half
    gate = np.exp(-((t % 0.5) / 0.06)).astype(np.float32)
    bright = 0.55 * gate * (0.6 * np.sin(2.0 * math.pi * 440.0 * t) + 0.4 * np.sin(2.0 * math.pi * 2400.0 * t))
    muffled = 0.12 * np.sin(2.0 * math.pi * 220.0 * t)
    sig_a = np.where(t < 4.0, bright, muffled).astype(np.float32)
    sig_b = np.where(t < 4.0, muffled, bright).astype(np.float32)
    wa = _write_stereo_wav(os.path.join(tmp, "take_a.wav"), sig_a)
    wb = _write_stereo_wav(os.path.join(tmp, "take_b.wav"), sig_b)

    song = _bar_song(4, tempo=120.0)
    song.audio_tracks.append(model.AudioTrack(name="TakeA", clips=[model.AudioClip(path=wa, start_meas=0)]))
    song.audio_tracks.append(model.AudioTrack(name="TakeB", clips=[model.AudioClip(path=wb, start_meas=0)]))

    ctrl = controller.SessionController(song=song, audio_mode="null")
    cmp_a = ctrl.audio_track_op("compare_takes", audio_track=1, take_b=2)
    assert cmp_a["ok"], cmp_a
    recs = [m["recommended"] for m in cmp_a["measures"]]
    assert recs == ["A", "A", "B", "B"], recs

    comp_a = ctrl.audio_track_op("comp_takes", audio_track=1, take_b=2, choices="auto", crossfade_sec=0.05)
    assert comp_a["ok"] and comp_a["target_audio_track"] == 3, comp_a
    assert comp_a["muted_sources"] == [1, 2]
    assert song.audio_tracks[0].muted and song.audio_tracks[1].muted
    assert not song.audio_tracks[2].muted

    # AudioEngine output of comped song must contain the bright signal across ALL 4 bars
    eng = audio_engine.AudioEngine(song, null_output=True)
    eng.prepare(model.expand_song(song, include_muted=True))
    for mi in range(4):
        blk = eng.render_block(int((mi * 2.0 + 0.05) * SR), int(1.8 * SR), apply_smoothing=False)
        metrics = audio_analysis._bar_audio_metrics(blk[:, 0], SR)
        assert metrics["centroid_hz"] > 900.0 and metrics["onset_clarity"] > 2.0, (
            f"comped bar {mi + 1} did not use bright take: {metrics}"
        )
    eng.close()

    # Undo reverts comp cleanly
    assert ctrl.song_history("undo")["ok"]
    assert len(song.audio_tracks) == 2 and not song.audio_tracks[0].muted

    # MIDI 2-take: C major key
    # Track 1: clean C major bars 1-2, out-of-scale bars 3-4
    # Track 2: out-of-scale bars 1-2, clean C major bars 3-4
    clean_bar = [(60, 480, 440, 100), (64, 480, 440, 100), (67, 480, 440, 100), (72, 480, 440, 100)]
    dirty_bar = [(61, 480, 440, 100), (63, 480, 440, 100), (66, 480, 440, 100), (70, 480, 440, 100)]
    song.tracks[0].measures = [list(clean_bar), list(clean_bar), list(dirty_bar), list(dirty_bar)]
    song.tracks[1].measures = [list(dirty_bar), list(dirty_bar), list(clean_bar), list(clean_bar)]
    song.tracks[0].midi_ch = 0
    song.tracks[1].midi_ch = 0
    model.rebuild_extracted(song.tracks[0])
    model.rebuild_extracted(song.tracks[1])

    cmp_m = ctrl.track_op("compare_takes", track=1, target_track=2, key="C")
    assert cmp_m["ok"]
    m_recs = [m["recommended"] for m in cmp_m["measures"]]
    assert m_recs == ["A", "A", "B", "B"], m_recs

    comp_m = ctrl.track_op("comp_takes", track=1, target_track=2, choices="auto", key="C")
    assert comp_m["ok"] and comp_m["from_a"] == 2 and comp_m["from_b"] == 2, comp_m
    dest_idx = comp_m["dest_track"] - 1
    q_dest = theory.analyze_track_quality(song, dest_idx, key_sig="C")
    assert q_dest["out_of_scale_ratio"] == 0.0, q_dest
    assert song.tracks[0].muted and song.tracks[1].muted

    assert ctrl.song_history("undo")["ok"]
    assert not song.tracks[0].muted
    ctrl.close()
    print("[PASS] 7C 2-take comping (Audio A/A/B/B + crossfade + RMS, MIDI scale-purity + Undo)")


def check_7d_tui_e2e(tmp: str) -> None:
    g36_path = os.path.join(tmp, "p7_tui.g36")
    t = np.arange(int(8.0 * SR), dtype=np.float32) / float(SR)
    tone = 0.4 * np.sin(2.0 * math.pi * 440.0 * t).astype(np.float32)
    wav_path = _write_stereo_wav(os.path.join(tmp, "tui_stem.wav"), tone)

    song = _bar_song(4, tempo=120.0)
    song.audio_tracks.append(model.AudioTrack(name="Stem1", clips=[model.AudioClip(path=wav_path, start_meas=0)]))
    format_rcp_export.export_g36(song, g36_path)

    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(ROOT)
        exe = os.path.join(ROOT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py", g36_path])

    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
    screen = pyte.Screen(80, 25)
    stream = pyte.Stream(screen)
    raw = []

    def wait(sec: float) -> None:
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

    def send(data: bytes, pause: float = 0.25) -> None:
        os.write(fd, data)
        wait(pause)

    wait(1.0)
    # Add section marker 2,Chorus via H -> 8 -> 1
    send(b"h", 0.2)
    send(b"8", 0.2)
    send(b"1", 0.2)
    send(b"2,Chorus\r", 0.3)

    # Enter MIDI Edit screen -> jump by section name "Chorus" -> expect §Chorus
    send(b"\r", 0.3)
    send(b"j", 0.2)
    send(b"Chorus\r", 0.3)
    disp_ed = "\n".join(screen.display)
    assert "§Chorus" in disp_ed and "MEAS   2/" in disp_ed, f"section jump failed:\n{disp_ed}"

    # Back to track screen -> move down to Audio row A1 -> Enter Audio Edit -> G -> 3 (Suno duck)
    send(b"\x1b", 0.25)
    for _ in range(len(song.tracks) + 2):
        send(b"\x1b[B", 0.05)
    wait(0.2)
    send(b"\r", 0.3)
    send(b"g", 0.2)
    send(b"3", 0.4)
    disp_aud = "\n".join(screen.display)
    assert "AUTO:1" in disp_aud, f"AUTO:1 missing in audio edit header:\n{disp_aud}"

    # Quit cleanly (confirm unsaved with y)
    send(b"\x1b", 0.2)
    send(b"q", 0.25)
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
        raise AssertionError("TUI did not exit cleanly")
    assert os.waitstatus_to_exitcode(status) == 0
    assert "Traceback" not in b"".join(raw).decode("utf-8", errors="replace")
    print("[PASS] 7D 80x25 TUI E2E (H->8->1 2,Chorus, J Chorus -> §Chorus, Audio Edit G->3 -> AUTO:1)")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        check_7a_sections(tmp)
        check_7b_gain_automation(tmp)
        check_7c_comping(tmp)
        check_7d_tui_e2e(tmp)
    print("ALL P7 CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())

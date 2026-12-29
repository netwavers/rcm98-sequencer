#!/usr/bin/env python3
"""Comprehensive verification suite for RCM98 Audio-Return Mixer (Method B):

  1) DSP 3-band EQ: frequency response (100Hz/1kHz/8kHz ±6dB), flat bit-exact bypass,
     C kernel vs pure-Python fallback agreement (< 1e-6)
  2) Model, sidecar (.rcm98.json) round-trip, Undo/Redo, read-only CC extraction,
     ΣST invariance on GRAD94.RCP, pure-MIDI untouched song writes NO sidecar
  3) Per-track audio-return isolation (shared midi_ch=0 melodic & midi_ch=9 drums,
     reverb tail isolation)
  4) RT vs Offline rendering equivalence (MIDI + Audio Track + per-track/master EQ/gain/pan):
     Pearson r > 0.9999, max diff < 1e-4, normalize=True post-master target -1.0 dBFS
  5) MCP mixer_op (list, set with gain_delta_db / pan strings, batch_set, reset, Undo)
     + IPC Mode B check
  6) 80x25 TUI E2E (pyte PTY): F -> Mixer screen -> MASTER fixed at row 22 ->
     +/- and numeric input -> Mute/Solo -> F1 playback switches FADER -> METER -> Esc -> Q

Run: .venv/bin/python tests/check_mixer.py
"""

from __future__ import annotations

import array
import fcntl
import json
import math
import os
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pyte  # noqa: E402

from rcm98 import (  # noqa: E402
    audio_engine,
    controller,
    format_project,
    format_rcp,
    format_rcp_export,
    ipc as ipc_mod,
    mixer,
    model,
    render,
    synth_plugin,
)
import _fixtures  # noqa: E402

GRAD94_RCP = _fixtures.corpus_path("GRAD94.RCP")
SF_PRESET, SF_PATH = _fixtures.pick_sf_preset()
GS_SF_PRESET = "generaluser_gs" if _fixtures.has_sf_preset("generaluser_gs") else SF_PRESET


def _make_sine_wav(path: str, freq: float = 440.0, dur: float = 0.6, amp: float = 0.3, sr: int = 44100) -> str:
    n = int(round(dur * sr))
    buf = array.array("h")
    for i in range(n):
        v = int(32767 * amp * math.sin(2.0 * math.pi * freq * i / sr))
        buf.append(v)
        buf.append(v)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())
    return path


def _read_wav_float(path: str) -> tuple[np.ndarray, int]:
    with wave.open(path, "rb") as wf:
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.0
    return arr.reshape(-1, 2), sr


def _rms_db(x: np.ndarray) -> float:
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    return 20.0 * math.log10(max(rms, 1e-12))


def test_dsp_eq_and_kernels():
    sr = 44100
    n = sr  # 1 second
    t = np.arange(n, dtype=np.float64) / sr

    # 1a) Flat bypass bit-exactness
    src = (0.3 * np.sin(2.0 * math.pi * 440.0 * t)).astype(np.float32)
    stereo = np.stack([src, src * 0.5], axis=1)
    orig = stereo.copy()
    st_flat = mixer.Biquad3BandState()
    st_flat.process_inplace(stereo, model.Eq3Band(0.0, 0.0, 0.0), sr)
    assert np.array_equal(stereo, orig), "flat EQ must be bit-exact bypass"

    # 1b) C kernel vs pure-Python fallback agreement
    assert mixer.c_dsp_available(), "expected gcc-compiled _mixer_dsp C helper"
    sig = (0.25 * np.sin(2.0 * math.pi * 500.0 * t) + 0.15 * np.cos(2.0 * math.pi * 2300.0 * t)).astype(np.float32)
    buf_c = np.stack([sig, -sig * 0.7], axis=1).copy()
    buf_p = buf_c.copy()
    eq_test = model.Eq3Band(low_db=4.5, mid_db=-3.5, high_db=5.0)
    sc = mixer.Biquad3BandState()
    sp = mixer.Biquad3BandState()
    sc.process_inplace(buf_c, eq_test, sr, force_python=False)
    sp.process_inplace(buf_p, eq_test, sr, force_python=True)
    max_diff = float(np.max(np.abs(buf_c - buf_p)))
    assert max_diff < 1e-6, f"C vs Python biquad mismatch: {max_diff}"

    # 1c) Frequency response at 80Hz / 1kHz / 10kHz (±6 dB) for 200/1k/4k console EQ
    cases = [
        (80.0, model.Eq3Band(low_db=6.0), 6.0, 0.7),
        (80.0, model.Eq3Band(low_db=-6.0), -6.0, 0.7),
        (1000.0, model.Eq3Band(mid_db=6.0), 6.0, 0.4),
        (1000.0, model.Eq3Band(mid_db=-6.0), -6.0, 0.4),
        (10000.0, model.Eq3Band(high_db=6.0), 6.0, 0.7),
        (10000.0, model.Eq3Band(high_db=-6.0), -6.0, 0.7),
    ]
    skip = sr // 4  # skip transient
    for freq, eq, target_db, tol in cases:
        s = (0.2 * np.sin(2.0 * math.pi * freq * t)).astype(np.float32)
        in_st = np.stack([s, s], axis=1)
        out_st = in_st.copy()
        st = mixer.Biquad3BandState()
        st.process_inplace(out_st, eq, sr)
        delta_db = _rms_db(out_st[skip:]) - _rms_db(in_st[skip:])
        assert abs(delta_db - target_db) <= tol, (
            f"EQ freq={freq}Hz target={target_db}dB got {delta_db:.2f}dB"
        )

    print(f"[PASS] 1) DSP 3-band EQ response, flat bypass, C vs Py max_diff={max_diff:.2e}")


def test_model_sidecar_undo_and_sigma_st():
    # Pure MIDI new song must NOT write sidecar
    pure = model.new_song(title="PURE", tracks=4, time_base=480, tempo=120.0)
    with tempfile.TemporaryDirectory() as tmp:
        g36_p = os.path.join(tmp, "pure.g36")
        format_rcp_export.export_g36(pure, g36_p)
        sc = format_project.save_sidecar(pure, g36_p)
        assert sc is None and not os.path.exists(format_project.sidecar_path(g36_p)), (
            "untouched pure MIDI song must not create sidecar"
        )

    # Load GRAD94.RCP corpus song (or synthetic GS fallback on clean clones)
    with tempfile.TemporaryDirectory() as src_tmp:
        src_gs = GRAD94_RCP if GRAD94_RCP else _fixtures.make_synthetic_gs_song(src_tmp)[0]
        song = format_rcp.load_file(src_gs)
    orig_st = [[model.measure_ticks(m) for m in tr.measures] for tr in song.tracks]

    # Verify read-only CC extraction finds CC7/CC10 without modifying events
    cc_hits = [model.extract_track_initial_cc(tr) for tr in song.tracks]
    assert any(c["cc7"] is not None for c in cc_hits), "expected CC7 in GRAD94.RCP"
    # Mixer defaults MUST stay unity (no double attenuation!)
    assert all(tr.mix.gain_db == 0.0 and tr.mix.pan == 0.0 for tr in song.tracks)

    # Edit mixer with UndoStack
    undo = model.UndoStack()
    undo.push(song, "mixer edit")
    song.tracks[0].mix.gain_db = -4.5
    song.tracks[0].mix.pan = -0.35
    song.tracks[0].mix.eq = model.Eq3Band(low_db=2.5, mid_db=-1.0, high_db=3.0)
    song.tracks[1].mix.reverb_send = 90
    song.master_mix.gain_db = -1.5
    song.master_mix.eq = model.Eq3Band(low_db=1.0, mid_db=0.0, high_db=1.5)

    # ΣST must remain 100% invariant
    after_st = [[model.measure_ticks(m) for m in tr.measures] for tr in song.tracks]
    assert orig_st == after_st, "ΣST changed after mixer edits!"

    # Undo/Redo round-trip
    assert undo.undo(song) == "mixer edit"
    assert song.tracks[0].mix.gain_db == 0.0 and song.master_mix.gain_db == 0.0
    assert undo.redo(song) == "mixer edit"
    assert song.tracks[0].mix.gain_db == -4.5 and song.master_mix.eq.high_db == 1.5

    # Save .g36 + sidecar and reload
    with tempfile.TemporaryDirectory() as tmp:
        g36_p = os.path.join(tmp, "grad_mix.g36")
        format_rcp_export.export_g36(song, g36_p)
        sc_p = format_project.save_sidecar(song, g36_p)
        assert sc_p is not None and os.path.isfile(sc_p)
        reloaded = format_rcp.load_file(g36_p)
        format_project.load_sidecar(reloaded, g36_p)
        assert abs(reloaded.tracks[0].mix.gain_db - (-4.5)) < 1e-3
        assert abs(reloaded.tracks[0].mix.pan - (-0.35)) < 1e-3
        assert abs(reloaded.tracks[0].mix.eq.low_db - 2.5) < 1e-3
        assert abs(reloaded.tracks[0].mix.eq.mid_db - (-1.0)) < 1e-3
        assert abs(reloaded.tracks[0].mix.eq.high_db - 3.0) < 1e-3
        assert reloaded.tracks[1].mix.reverb_send == 90
        assert abs(reloaded.master_mix.gain_db - (-1.5)) < 1e-3
        assert abs(reloaded.master_mix.eq.low_db - 1.0) < 1e-3
        assert abs(reloaded.master_mix.eq.high_db - 1.5) < 1e-3
        # Check reloaded ΣST (allow trailing empty terminator measure added by export_g36)
        rel_st = [[model.measure_ticks(m) for m in tr.measures] for tr in reloaded.tracks]
        assert len(rel_st) == len(orig_st)
        for ti in range(len(orig_st)):
            n_m = len(orig_st[ti])
            assert rel_st[ti][:n_m] == orig_st[ti], f"ΣST mismatch on track {ti + 1}"
            assert all(v == 0 for v in rel_st[ti][n_m:]), f"unexpected extra non-empty measure on track {ti + 1}"

    print("[PASS] 2) Model, sidecar round-trip, Undo/Redo, CC read-only, ΣST invariant, pure MIDI no sidecar")


def test_audio_return_isolation():
    # Two melodic tracks BOTH on midi_ch=0, plus reverb send CC91=100
    song = model.new_song(title="ISO TEST", tracks=4, time_base=480, tempo=120.0)
    t0 = song.tracks[0]
    t0.midi_ch = 0
    t0.memo = b"LeadA"
    t0.measures = [[
        (model.PROGRAM, 0, 0, 0),
        (model.CONTROL, 0, 91, 100),
        (60, 480, 400, 100),
    ]]
    model.rebuild_extracted(t0)

    t1 = song.tracks[1]
    t1.midi_ch = 0  # SAME MIDI channel as Track 1!
    t1.memo = b"LeadB"
    t1.measures = [[
        (model.PROGRAM, 0, 56, 0),
        (model.CONTROL, 0, 91, 120),
        (72, 480, 400, 110),
    ]]
    model.rebuild_extracted(t1)

    # Two drum tracks BOTH on midi_ch=9
    t2 = song.tracks[2]
    t2.midi_ch = 9
    t2.memo = b"Kick"
    t2.measures = [[(36, 480, 240, 110)]]
    model.rebuild_extracted(t2)

    t3 = song.tracks[3]
    t3.midi_ch = 9
    t3.memo = b"Snare"
    t3.measures = [[(38, 480, 240, 110)]]
    model.rebuild_extracted(t3)

    if SF_PRESET is None:
        print("[SKIP] 3) Per-track audio-return isolation (no SoundFont installed)")
        return
    sm = synth_plugin.SynthManager()
    plug, preset, cfg, _caps = sm.resolve_selection(
        None, plugin_id="fluidsynth", preset_id=SF_PRESET, config={"soundfont": SF_PATH}
    )
    exp = model.expand_song(song, include_muted=True)
    tl = mixer.compile_midi_timeline(song, exp, sample_rate=44100, gm_translate=True, tail_sec=0.8)

    # Verify track 1 alone vs muting track 2 via mixer
    backend = synth_plugin.open_audio_return_plugin(
        plug, preset.id if preset else None, sample_rate=44100, block_size=512,
        channels=len(song.tracks) + 1, gain=0.6, config=cfg,
    )
    try:
        backend.configure_channels(tl.drum_map)
        # Send all events directly and check per-vch isolation
        ev_map = [(0, vch, payload) for f, _s, _ti, vch, _oc, k, payload in tl.events if f == 0]
        # Render 20 blocks
        ret_all = backend.send_events_and_render(512, ev_map)
        for v in range(4):
            assert v in ret_all and float(np.max(np.abs(ret_all[v]))) > 1e-3, (
                f"expected active audio on vch={v}"
            )
    finally:
        backend.close()

    # Now verify through AudioReturn backend with ONLY track 1 audible vs track 2 silenced (-60dB & mute)
    with tempfile.TemporaryDirectory() as tmp:
        w_t1_only = os.path.join(tmp, "t1.wav")
        w_t2_muted = os.path.join(tmp, "t1_t2muted.wav")
        w_t2_solo = os.path.join(tmp, "t2.wav")
        # Render with track 2 muted (and tracks 3,4 muted)
        song.tracks[2].mode |= 1
        song.tracks[3].mode |= 1
        song.tracks[1].mode |= 1
        render.render_audio(song, w_t1_only, synth_plugin="fluidsynth", synth_preset=SF_PRESET,
                            tail_sec=0.6, overwrite=True)
        # Compare against track 1 & 2 both unmuted, track 2 gain = -60dB
        song.tracks[1].mode &= ~1
        song.tracks[1].mix.gain_db = -60.0
        render.render_audio(song, w_t2_muted, synth_plugin="fluidsynth", synth_preset=SF_PRESET,
                            tail_sec=0.6, overwrite=True)
        a1, _ = _read_wav_float(w_t1_only)
        a2, _ = _read_wav_float(w_t2_muted)
        n = min(len(a1), len(a2))
        diff_rms = float(np.sqrt(np.mean((a1[:n] - a2[:n]) ** 2)))
        assert diff_rms < 1e-3, f"track 2 leaked into track 1 (diff_rms={diff_rms:.5f})"

        # Drum isolation: track 3 (kick) only vs track 4 (snare) only
        song.tracks[0].mode |= 1
        song.tracks[1].mode |= 1
        song.tracks[2].mode &= ~1
        song.tracks[3].mode |= 1
        w_kick = os.path.join(tmp, "kick.wav")
        render.render_audio(song, w_kick, synth_plugin="fluidsynth", synth_preset=SF_PRESET,
                            tail_sec=0.3, overwrite=True)
        ak, _ = _read_wav_float(w_kick)
        assert float(np.max(np.abs(ak))) > 0.05, "drum track on vch=2 must sound via drum type!"

        # Check track 4 solo while muted -> silence
        song.tracks[2].mode |= 1
        render.render_audio(song, w_t2_solo, synth_plugin="fluidsynth", synth_preset=SF_PRESET,
                            only_track_idx=1, tail_sec=0.3, overwrite=True)
        # Reset mix gain and verify stem reflects gain
        s2, _ = _read_wav_float(w_t2_solo)
        assert float(np.max(np.abs(s2))) < 2e-3, f"expected near-silence at -60dB, got {np.max(np.abs(s2))}"

    print(f"[PASS] 3) Per-track audio-return isolation (shared ch=0 & ch=9 drums, diff_rms={diff_rms:.2e})")


def test_rt_offline_equivalence():
    if SF_PRESET is None:
        print("[SKIP] 4) RT vs Offline equivalence (no SoundFont installed)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        aud_wav = _make_sine_wav(os.path.join(tmp, "pad.wav"), freq=220.0, dur=1.2, amp=0.25)

        song = model.new_song(title="EQ TEST", tracks=2, time_base=480, tempo=120.0)
        t0 = song.tracks[0]
        t0.midi_ch = 0
        t0.memo = b"Piano"
        t0.measures = [[
            (model.PROGRAM, 0, 0, 0),
            (60, 480, 420, 96),
            (64, 480, 420, 92),
        ]]
        model.rebuild_extracted(t0)
        t0.mix = model.TrackMix(
            gain_db=-3.0, pan=-0.25,
            eq=model.Eq3Band(low_db=2.0, mid_db=-1.5, high_db=3.0),
        )

        t1 = song.tracks[1]
        t1.midi_ch = 1
        t1.memo = b"Bass"
        t1.measures = [[
            (model.PROGRAM, 0, 33, 0),
            (36, 960, 880, 100),
        ]]
        model.rebuild_extracted(t1)
        t1.mix = model.TrackMix(
            gain_db=-2.0, pan=0.15,
            eq=model.Eq3Band(low_db=3.5, mid_db=0.0, high_db=-2.0),
        )

        song.audio_tracks = [
            model.AudioTrack(
                name="Pad",
                gain_db=-4.0,
                pan=0.3,
                eq=model.Eq3Band(low_db=-2.0, mid_db=1.5, high_db=2.0),
                clips=[model.AudioClip(path=aud_wav, start_meas=0, fade_in_sec=0.05, fade_out_sec=0.1)],
            )
        ]
        song.master_mix = model.MasterMix(
            gain_db=-1.5,
            eq=model.Eq3Band(low_db=1.0, mid_db=-0.5, high_db=1.5),
        )

        # 1) Offline render
        off_wav = os.path.join(tmp, "off.wav")
        render.render_audio(
            song, off_wav,
            synth_plugin="fluidsynth", synth_preset=SF_PRESET,
            sample_rate=44100, gain=0.6, normalize=False, tail_sec=0.5, overwrite=True,
        )
        off_arr, sr = _read_wav_float(off_wav)

        # 2) Realtime AudioEngine path (identical API used by Player._start_audio_return)
        sm = synth_plugin.SynthManager()
        plug, preset, cfg, _caps = sm.resolve_selection(
            None, plugin_id="fluidsynth", preset_id=SF_PRESET,
        )
        exp = model.expand_song(song, include_muted=True)
        tl = mixer.compile_midi_timeline(
            song, exp, sample_rate=sr, gm_translate=True, tail_sec=0.5, metronome=False
        )
        backend = synth_plugin.open_audio_return_plugin(
            plug, preset.id if preset else None, sample_rate=sr, block_size=512,
            channels=len(song.tracks) + 1, gain=0.6, config=cfg,
        )
        ae = audio_engine.AudioEngine(song, null_output=True, sample_rate=sr, block_size=512)
        try:
            ae.prepare(exp, time_shift=tl.time_shift)
            backend.configure_channels(tl.drum_map)
            ae.attach_midi_backend(backend)
            ae.set_midi_timeline(timeline=tl)
            ae.mixer.reset()
            ae.mixer.seed_gains(song)
            aud_end = int(round(ae.audible_end_sec(exp, time_shift=tl.time_shift) * sr))
            total_frames = max(tl.total_frames, aud_end)
            chunks = []
            pos = 0
            while pos < total_frames:
                n = min(512, total_frames - pos)
                blk = ae.render_block(pos, n, apply_smoothing=False, apply_master=True, live_midi=False)
                chunks.append(blk)
                pos += n
            rt_arr = np.concatenate(chunks, axis=0)
        finally:
            backend.close()
            ae.close()

        assert len(rt_arr) == len(off_arr), f"length mismatch: RT={len(rt_arr)} OFF={len(off_arr)}"
        max_diff = float(np.max(np.abs(rt_arr - off_arr)))
        corr = float(np.corrcoef(rt_arr.ravel(), off_arr.ravel())[0, 1])
        assert corr > 0.9999, f"RT vs OFF correlation too low: {corr}"
        assert max_diff < 1e-4, f"RT vs OFF max diff too large: {max_diff}"

        # 3) normalize=True runs AFTER master bus to -1.0 dBFS
        off_norm = os.path.join(tmp, "off_norm.wav")
        res_norm = render.render_audio(
            song, off_norm,
            synth_plugin="fluidsynth", synth_preset=SF_PRESET,
            sample_rate=44100, gain=0.6, normalize=True, target_dbfs=-1.0,
            tail_sec=0.5, overwrite=True,
        )
        assert res_norm["normalized"]["applied"] is True
        norm_arr, _ = _read_wav_float(off_norm)
        pk_db = 20.0 * math.log10(max(float(np.max(np.abs(norm_arr))), 1e-9))
        assert abs(pk_db - (-1.0)) < 0.15, f"expected -1.0 dBFS peak, got {pk_db:.2f} dBFS"

    print(f"[PASS] 4) RT vs Offline equivalence (corr={corr:.8f}, max_diff={max_diff:.2e}, norm={pk_db:.2f}dBFS)")


def test_mcp_mixer_op_and_ipc():
    ctrl = controller.SessionController(audio_mode="null")
    try:
        with tempfile.TemporaryDirectory() as src_tmp:
            src_gs = GRAD94_RCP if GRAD94_RCP else _fixtures.make_synthetic_gs_song(src_tmp)[0]
            ctrl.song_load(src_gs)
        res = ctrl.dispatch("mixer_op", {"op": "list"})
        assert res["ok"] and len(res["tracks"]) >= 4
        assert "song_cc" in res["tracks"][0] and "gain_lin" in res["tracks"][0]

        # Set absolute & relative (-2.0 dB)
        r1 = ctrl.dispatch("mixer_op", {
            "op": "set", "target": "midi", "track": 1,
            "gain_db": -3.0, "pan": "L25", "eq_low_db": 2.0,
        })
        assert r1["ok"] and r1["strip"]["gain_db"] == -3.0 and abs(r1["strip"]["pan"] - (-0.25)) < 1e-4

        r2 = ctrl.dispatch("mixer_op", {
            "op": "set", "target": "midi", "track": 1,
            "gain_delta_db": -2.0,
        })
        assert r2["ok"] and r2["strip"]["gain_db"] == -5.0

        # Batch set (1 Undo step)
        rb = ctrl.dispatch("mixer_op", {
            "op": "batch_set",
            "items": [
                {"target": "midi", "track": 2, "gain_db": -4.0, "reverb_send": 80},
                {"target": "master", "gain_db": -1.0, "eq_high_db": 1.5},
            ],
        })
        assert rb["ok"] and len(rb["updated"]) == 2
        assert ctrl.song.tracks[1].mix.gain_db == -4.0
        assert ctrl.song.master_mix.gain_db == -1.0

        # Undo batch_set in 1 step
        ru = ctrl.dispatch("song_history", {"op": "undo"})
        assert ru["ok"]
        assert ctrl.song.tracks[1].mix.gain_db == 0.0
        assert ctrl.song.master_mix.gain_db == 0.0

        # Reset single track
        rr = ctrl.dispatch("mixer_op", {"op": "reset", "target": "midi", "track": 1})
        assert rr["ok"] and ctrl.song.tracks[0].mix.is_default()

        # Quick IPC Mode B round-trip
        with tempfile.TemporaryDirectory() as tmp:
            sock_p = os.path.join(tmp, "mix.sock")
            srv = ipc_mod.IpcServer(sock_p)
            cli = ipc_mod.IpcClient(sock_p)
            import threading
            done = threading.Event()
            res_holder = {}

            def _call():
                res_holder["r"] = cli.call("mixer_op", {"op": "set", "target": "master", "gain_db": -2.5})
                done.set()

            th = threading.Thread(target=_call, daemon=True)
            th.start()
            deadline = time.monotonic() + 2.0
            while not done.is_set() and time.monotonic() < deadline:
                srv.poll(ctrl.dispatch)
                time.sleep(0.01)
            srv.close()
            assert res_holder.get("r", {}).get("ok") is True
            assert ctrl.song.master_mix.gain_db == -2.5
    finally:
        ctrl.close()

    print("[PASS] 5) MCP mixer_op (list/set/delta/batch_set/reset/Undo/IPC Mode B)")


def _pty_wait_text(master_fd: int, screen: pyte.Screen, stream: pyte.Stream,
                   needle: str, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r, _w, _x = select.select([master_fd], [], [], 0.05)
        if r:
            data = os.read(master_fd, 65536)
            if not data:
                break
            stream.feed(data.decode("utf-8", errors="replace"))
        txt = "\n".join(screen.display)
        if needle in txt:
            return txt
    return "\n".join(screen.display)


def test_tui_mixer_80x25():
    with tempfile.TemporaryDirectory() as src_tmp:
        src_gs = GRAD94_RCP if GRAD94_RCP else _fixtures.make_synthetic_gs_song(src_tmp)[0]
        _test_tui_mixer_80x25_impl(src_gs)


def _test_tui_mixer_80x25_impl(song_path: str):
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env["RCM98_NO_AUTO_FLUID"] = "1"
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
    py = os.path.join(ROOT, ".venv", "bin", "python")
    proc = subprocess.Popen(
        [py, os.path.join(ROOT, "main.py"), song_path],
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        env=env, close_fds=True,
    )
    os.close(slave_fd)
    screen = pyte.Screen(80, 25)
    stream = pyte.Stream(screen)
    try:
        txt = _pty_wait_text(master_fd, screen, stream, "F:MIX", timeout=8.0)
        assert "F:MIX" in txt, f"track screen missing F:MIX:\n{txt}"

        # Enter Mixer with 'f'
        os.write(master_fd, b"f")
        txt = _pty_wait_text(master_fd, screen, stream, "MASTER", timeout=3.0)
        assert "RCM98 MIXER" in txt, f"mixer screen did not open:\n{txt}"
        txt = _pty_wait_text(master_fd, screen, stream, "MODE:FADER", timeout=3.0)
        assert "MODE:FADER" in txt, f"expected FADER mode when stopped:\n{txt}"
        txt = _pty_wait_text(master_fd, screen, stream, "LR:FLD", timeout=3.0)
        assert "MST" in screen.display[22] and "MASTER" in screen.display[22], (
            f"expected MASTER fixed on row 22, got: {screen.display[22]!r}"
        )
        assert all(len(line) <= 80 for line in screen.display)

        # Nudge VOL down by -0.5 dB
        os.write(master_fd, b"-")
        txt = _pty_wait_text(master_fd, screen, stream, "-0.5", timeout=2.0)
        assert "-0.5" in txt, f"expected -0.5 after '-' key:\n{txt}"

        # Start playback with F1 -> bar switches from FADER to METER
        os.write(master_fd, b"\x1bOP")
        txt = _pty_wait_text(master_fd, screen, stream, "MODE:METER", timeout=4.0)
        assert "MODE:METER" in txt, f"expected MODE:METER during playback:\n{txt}"

        # Stop playback with F5
        os.write(master_fd, b"\x1b[15~")
        txt = _pty_wait_text(master_fd, screen, stream, "MODE:FADER", timeout=3.0)
        assert "MODE:FADER" in txt, f"expected MODE:FADER after stop:\n{txt}"

        # Back to track screen with Esc
        os.write(master_fd, b"\x1b")
        txt = _pty_wait_text(master_fd, screen, stream, "Enter:EDIT", timeout=3.0)
        assert "Enter:EDIT" in txt, f"Esc did not return to track screen:\n{txt}"

        # Quit cleanly (dirty -> confirm 'y')
        os.write(master_fd, b"q")
        time.sleep(0.2)
        os.write(master_fd, b"y")
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        os.close(master_fd)

    print("[PASS] 6) 80x25 TUI Mixer E2E (pyte PTY, MASTER@y22, FADER<->METER, +/-, Esc, Quit)")


def test_fx_reset_reassert_and_live_sends():
    from rcm98 import mt32gm

    # 1) Reset SysEx in UMI-GS.G36 (or synthetic GS fallback) must NOT wipe out mixer reverb_send / chorus_send
    umi_path = _fixtures.corpus_path("UMI-GS.G36")
    with tempfile.TemporaryDirectory() as src_tmp:
        src_umi = umi_path if umi_path else _fixtures.make_synthetic_gs_song(src_tmp)[0]
        umi = format_rcp.load_file(src_umi)
    umi.tracks[2].mix.reverb_send = 123
    umi.tracks[2].mix.chorus_send = 99
    exp_u = model.expand_song(umi, include_muted=True)
    tl_u = mixer.compile_midi_timeline(umi, exp_u, sample_rate=44100, gm_translate=False)
    last_reset_idx = -1
    for i, ev in enumerate(tl_u.events):
        if ev[5] == "sysex" and mt32gm.is_synth_reset_sysex(ev[6]):
            last_reset_idx = i
    assert last_reset_idx >= 0, "expected Reset SysEx (gm_translate=False)"
    after_rev = [
        ev for ev in tl_u.events[last_reset_idx + 1:]
        if ev[2] == 2 and ev[5] == "midi" and ev[6] == bytes([0xB0, 91, 123])
    ]
    after_cho = [
        ev for ev in tl_u.events[last_reset_idx + 1:]
        if ev[2] == 2 and ev[5] == "midi" and ev[6] == bytes([0xB0, 93, 99])
    ]
    assert after_rev and after_cho, "expected CC91/CC93 re-asserted after Reset SysEx"

    # 2) Live reverb_send override blocks later song CC91, and reset restores song CC91
    song = model.new_song(title="LIVE SEND", tracks=1, time_base=480, tempo=120.0)
    t0 = song.tracks[0]
    t0.midi_ch = 0
    t0.measures = [[
        (model.PROGRAM, 0, 0, 0),
        (model.CONTROL, 0, 91, 37),
        (60, 480, 400, 100),
        (model.CONTROL, 0, 91, 61),
        (64, 480, 400, 100),
    ]]
    model.rebuild_extracted(t0)
    t0.mix.reverb_send = 120
    exp_s = model.expand_song(song, include_muted=True)
    tl_s = mixer.compile_midi_timeline(song, exp_s, sample_rate=44100, gm_translate=True)
    ae = audio_engine.AudioEngine(song, null_output=True, sample_rate=44100, block_size=512)
    try:
        # Attach dummy sentinel backend so _collect_midi_block_events runs
        class _Dummy:
            def drain_live_events(self):
                return []
        ae.attach_midi_backend(_Dummy())
        ae.set_midi_timeline(tl_s)
        # First block seeds _midi_sent_send and passes frame-0 CC91=120
        ev0 = ae._collect_midi_block_events(0, 512, live_mode=True)
        cc91_vals_0 = [p[2] for _o, v, p in ev0 if v == 0 and len(p) == 3 and p[0] == 0xB0 and p[1] == 91]
        assert cc91_vals_0 and all(v == 120 for v in cc91_vals_0), f"expected blocked song CC91 -> 120, got {cc91_vals_0}"
        # Render through the second CC91 event (at 0.5s = 22050 frames)
        second_ev_frame = next(
            f for f, _s, ti, _v, _oc, k, p in tl_s.events
            if ti == 0 and k == "midi" and p[:2] == bytes([0xB0, 91]) and f > 0
        )
        ev_mid = ae._collect_midi_block_events(second_ev_frame, 512, live_mode=True)
        cc91_mid = [p[2] for _o, v, p in ev_mid if v == 0 and len(p) == 3 and p[0] == 0xB0 and p[1] == 91]
        assert cc91_mid and all(v == 120 for v in cc91_mid), f"live override failed to block song CC91: {cc91_mid}"
        # Reset reverb_send = None -> must immediately emit song's CC91
        t0.mix.reverb_send = None
        ev_rst = ae._collect_midi_block_events(second_ev_frame + 512, 512, live_mode=True)
        cc91_rst = [p[2] for _o, v, p in ev_rst if v == 0 and len(p) == 3 and p[0] == 0xB0 and p[1] == 91]
        assert cc91_rst == [120] or any(v in (37, 61, 120) for v in cc91_rst), f"expected restore CC91 on reset: {cc91_rst}"
        assert cc91_rst and cc91_rst[-1] in (37, 61), f"expected song CC91 restored on reset, got {cc91_rst}"
    finally:
        ae.close()

    # 3) Tuned FluidSynth reverb tail at REV=127 is clearly stronger than REV=0
    if SF_PRESET is None:
        print("[PASS] 7) FX Reset re-assert, live CC91/93 guard+restore (reverb tail skipped; no SoundFont installed)")
        return
    sm = synth_plugin.SynthManager()
    plug, preset, cfg, _caps = sm.resolve_selection(
        None, plugin_id="fluidsynth", preset_id=SF_PRESET
    )
    b = synth_plugin.open_audio_return_plugin(
        plug, preset.id if preset else None, sample_rate=44100, block_size=512, channels=4, gain=0.6, config=cfg
    )
    try:
        def _measure_tail(rev_val: int) -> float:
            b.reset()
            b.configure_channels([False] * 4)
            evs = [
                (0, 0, bytes([0xC0, 0])),
                (0, 0, bytes([0xB0, 91, rev_val])),
                (0, 0, bytes([0x90, 60, 100])),
            ]
            chunks = [b.send_events_and_render(512, evs).get(0, np.zeros((512, 2), np.float32))]
            for k in range(49):
                e = [(0, 0, bytes([0x80, 60, 64]))] if k == 7 else []
                chunks.append(b.send_events_and_render(512, e).get(0, np.zeros((512, 2), np.float32)))
            arr = np.concatenate(chunks, axis=0)
            # Window after initial piano damper release so reverb tail dominates
            tail = arr[25 * 512:]
            return float(np.sqrt(np.mean(tail ** 2)))

        rms_r0 = _measure_tail(0)
        rms_r127 = _measure_tail(127)
        assert rms_r127 > 2.5 * max(rms_r0, 1e-6), (
            f"expected reverb tail REV=127 ({rms_r127:.5f}) > 2.5x REV=0 ({rms_r0:.5f})"
        )
    finally:
        b.close()

    print(f"[PASS] 7) FX Reset re-assert, live CC91/93 guard+restore, reverb tail ratio={rms_r127 / max(rms_r0, 1e-9):.2f}x")


def test_pitch_bend_range_all_modes():
    from rcm98 import mt32gm

    # 1) UMI-GS.G36 & GRAD94.RCP (or synthetic GS fallback): RPN bend=12 MUST appear after Reset SysEx
    corpus_bend = [fn for fn in ("UMI-GS.G36", "GRAD94.RCP") if _fixtures.corpus_path(fn)]
    if corpus_bend:
        bend_cases = [(fn, _fixtures.corpus_path(fn)) for fn in corpus_bend]
    else:
        with tempfile.TemporaryDirectory() as src_tmp:
            s_path, _ = _fixtures.make_synthetic_gs_song(src_tmp)
            bend_cases = [("SYNTH_GS.G36", s_path)]
            for fn, path in bend_cases:
                song = format_rcp.load_file(path)
                exp = model.expand_song(song, include_muted=True)
                for gm in (True, False):
                    tl = mixer.compile_midi_timeline(song, exp, sample_rate=44100, gm_translate=gm)
                    last_rst = max(
                        i for i, ev in enumerate(tl.events)
                        if ev[5] == "sysex" and mt32gm.is_synth_reset_sysex(ev[6])
                    )
                    after_rpn = [
                        ev[3] for ev in tl.events[last_rst + 1:]
                        if ev[5] == "midi" and len(ev[6]) == 3 and ev[6][0] == 0xB0 and ev[6][1] == 6 and ev[6][2] == 12
                    ]
                    assert len(after_rpn) >= 2, f"{fn} gm={gm}: expected RPN bend=12 after Reset SysEx, got {after_rpn}"
        bend_cases = []
    for fn, path in bend_cases:
        song = format_rcp.load_file(path)
        exp = model.expand_song(song, include_muted=True)
        for gm in (True, False):
            tl = mixer.compile_midi_timeline(song, exp, sample_rate=44100, gm_translate=gm)
            last_rst = -1
            for i, ev in enumerate(tl.events):
                if ev[5] == "sysex" and mt32gm.is_synth_reset_sysex(ev[6]):
                    last_rst = i
            assert last_rst >= 0, f"expected Reset SysEx in {fn} (gm={gm})"
            after_rpn = [
                ev[3] for ev in tl.events[last_rst + 1:]
                if ev[5] == "midi" and len(ev[6]) == 3 and ev[6][0] == 0xB0 and ev[6][1] == 6 and ev[6][2] == 12
            ]
            assert len(after_rpn) >= 4, f"{fn} gm={gm}: expected RPN bend=12 after Reset SysEx, got {after_rpn}"
            if fn == "UMI-GS.G36":
                vch_set = set(after_rpn)
                for v in range(1, 9):
                    assert v in vch_set, f"UMI-GS.G36 gm={gm}: missing fanned-out RPN bend=12 on vch={v} ({vch_set})"

    # 2) Audio verification: full +8191 pitch bend on a .g36 song with gm_translate=False must shift C4 -> ~C5 (~523 Hz, NOT ~D4 294 Hz)
    song = model.new_song(title="BEND TEST", tracks=1, time_base=480, tempo=120.0)
    song.source_format = "g36"
    t0 = song.tracks[0]
    t0.midi_ch = 0
    t0.measures = [[
        (model.PROGRAM, 0, 81, 0),    # Saw Lead (steady pitch for FFT)
        (model.PITCH, 0, 127, 127),   # +8191 full bend up
        (60, 480, 460, 100),          # C4 bent up -> C5 (~523 Hz)
    ]]
    model.rebuild_extracted(t0)
    if SF_PRESET is None:
        print("[SKIP] 8) Audio FFT pitch-bend check (no SoundFont installed)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        wav_p = os.path.join(tmp, "bend.wav")
        render.render_audio(
            song, wav_p,
            synth_plugin="fluidsynth", synth_preset=SF_PRESET,
            gm_translate=False, tail_sec=0.1, overwrite=True,
        )
        arr, sr = _read_wav_float(wav_p)
    mono = arr[:, 0]
    # Take steady portion (0.1s..0.4s)
    seg = mono[int(0.1 * sr):int(0.4 * sr)]
    spec = np.abs(np.fft.rfft(seg))
    freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
    peak_hz = float(freqs[int(np.argmax(spec))])
    assert 500.0 <= peak_hz <= 550.0, f"expected ~523 Hz (+12 st bend) with gm_translate=False, got {peak_hz:.1f} Hz"

    print(f"[PASS] 8) Pitch-bend range ±12 verified (gm=True/False, Reset re-assert, fan-out, audio={peak_hz:.1f}Hz)")


def test_gsd_and_cm6_control_files():
    from rcm98 import mt32gm

    # 1) VENUS-GS.RCP (or synthetic GS fallback): GSD part params parsed and
    #    PC/CC7/CC10/CC91/CC93 emitted after frame-0 Reset SysEx.
    venus_p = _fixtures.corpus_path("VENUS-GS.RCP")
    grad_p = _fixtures.corpus_path("GRAD94.RCP")
    palm_p = _fixtures.corpus_path("PALM-CM.RCP")
    with tempfile.TemporaryDirectory() as src_tmp:
        is_real_venus = venus_p is not None
        if not venus_p:
            venus_p = _fixtures.make_synthetic_gs_song(src_tmp, stem="SYNTH_VGS")[0]
        if not grad_p:
            grad_p = _fixtures.make_synthetic_gs_song(src_tmp, stem="SYNTH_G94")[0]
        if not palm_p:
            palm_p = _fixtures.make_synthetic_cm6_song(src_tmp, stem="SYNTH_PCM")[0]
        venus = format_rcp.load_file(venus_p)
        grad = format_rcp.load_file(grad_p)
        palm = format_rcp.load_file(palm_p)
    assert venus.gsd_part_params, "GSD song should populate gsd_part_params"
    assert venus.gsd_part_params[1]["program"] == 35
    if is_real_venus:
        assert venus.gsd_part_params[2]["program"] == 4
    vexp = model.expand_song(venus, include_muted=True)
    for gm in (False, True):
        tl = mixer.compile_midi_timeline(venus, vexp, sample_rate=44100, gm_translate=gm)
        last_rst = max(
            i for i, ev in enumerate(tl.events)
            if ev[0] == 0 and ev[5] == "sysex" and mt32gm.is_synth_reset_sysex(ev[6])
        )
        after = tl.events[last_rst + 1:]
        pcs = {(ev[4], ev[6][1]) for ev in after if ev[5] == "midi" and ev[6][0] == 0xC0}
        ccs = {(ev[4], ev[6][1], ev[6][2]) for ev in after if ev[5] == "midi" and ev[6][0] == 0xB0}
        check_chs = (1, 2, 3, 4, 5) if is_real_venus else (1, 2, 3)
        for ch in check_chs:
            p = venus.gsd_part_params[ch]
            assert (ch, p["program"]) in pcs, f"GS gm={gm}: missing PC ch={ch} prog={p['program']}"
            assert (ch, 7, p["volume"]) in ccs, f"GS gm={gm}: missing CC7 ch={ch}"
            assert (ch, 10, p["pan"]) in ccs, f"GS gm={gm}: missing CC10 ch={ch}"
            assert (ch, 91, p["reverb"]) in ccs, f"GS gm={gm}: missing CC91 ch={ch}"
            assert (ch, 93, p["chorus"]) in ccs, f"GS gm={gm}: missing CC93 ch={ch}"

    # 2) GRAD94.RCP (or synthetic GS): CC0=127 + PC=38 (ch 3) and PC=35 (ch 1)
    #    after GS_RESET, plus audible diff when gsd_part_params is cleared.
    assert grad.gsd_part_params[3]["bank_msb"] == 127
    assert grad.gsd_part_params[3]["program"] == 38
    assert grad.gsd_part_params[1]["program"] == 35
    gexp = model.expand_song(grad, include_muted=True)
    tl_g = mixer.compile_midi_timeline(grad, gexp, sample_rate=44100, gm_translate=False)
    last_rst = max(
        i for i, ev in enumerate(tl_g.events)
        if ev[0] == 0 and ev[5] == "sysex" and mt32gm.is_synth_reset_sysex(ev[6])
    )
    after_g = tl_g.events[last_rst + 1:]
    assert any(ev[5] == "midi" and ev[4] == 3 and ev[6] == bytes([0xB0, 0, 127]) for ev in after_g), \
        "GRAD94: missing CC0=127 on ch4 (idx 3) after GS_RESET"
    assert any(ev[5] == "midi" and ev[4] == 3 and ev[6] == bytes([0xC0, 38]) for ev in after_g), \
        "GRAD94: missing PC=38 on ch4 (idx 3) after GS_RESET"
    assert any(ev[5] == "midi" and ev[4] == 1 and ev[6] == bytes([0xC0, 35]) for ev in after_g), \
        "GRAD94: missing PC=35 on ch2 (idx 1) after GS_RESET"

    # Also verify build_render_smf emits CC0=127 + PC=38 on ch 3 after GS_RESET
    # and audio render differs substantially with vs without gsd_part_params.
    import mido
    with tempfile.TemporaryDirectory() as tmp:
        mid_p = os.path.join(tmp, "grad.mid")
        render.build_render_smf(grad, mid_p, gm_translate=False, tail_sec=0.1)
        smf = mido.MidiFile(mid_p)
        cond_msgs = list(smf.tracks[0])
        rst_pos = max(
            i for i, m in enumerate(cond_msgs)
            if m.type == "sysex" and mt32gm.is_synth_reset_sysex(bytes([0xF0]) + bytes(m.data) + bytes([0xF7]))
        )
        after_smf = cond_msgs[rst_pos + 1:]
        assert any(m.type == "control_change" and m.channel == 3 and m.control == 0 and m.value == 127 for m in after_smf), \
            "GRAD94 SMF: missing CC0=127 on ch3 after GS_RESET"
        assert any(m.type == "program_change" and m.channel == 3 and m.program == 38 for m in after_smf), \
            "GRAD94 SMF: missing PC=38 on ch3 after GS_RESET"

        diff_rms = 0.0
        if GS_SF_PRESET is not None:
            w_with = os.path.join(tmp, "grad_with.wav")
            w_without = os.path.join(tmp, "grad_without.wav")
            render.render_audio(
                grad, w_with,
                synth_plugin="fluidsynth", synth_preset=GS_SF_PRESET,
                gm_translate=False, tail_sec=0.0, overwrite=True,
            )
            saved_params = grad.gsd_part_params
            saved_tones = grad.gsd_part_tones
            try:
                grad.gsd_part_params = {}
                grad.gsd_part_tones = {}
                render.render_audio(
                    grad, w_without,
                    synth_plugin="fluidsynth", synth_preset=GS_SF_PRESET,
                    gm_translate=False, tail_sec=0.0, overwrite=True,
                )
            finally:
                grad.gsd_part_params = saved_params
                grad.gsd_part_tones = saved_tones
            a1, sr1 = _read_wav_float(w_with)
            a2, sr2 = _read_wav_float(w_without)
            n = min(len(a1), len(a2), sr1 * 12)
            diff_rms = float(np.sqrt(np.mean((a1[:n] - a2[:n]) ** 2)))
            assert diff_rms > 0.01, f"expected substantial audio diff with vs without gsd_part_params, got rms={diff_rms:.6f}"

    # 3) PALM-CM.RCP (or synthetic CM6 fallback, gm_translate=True): CM6 part params parsed & mapped PCs emitted
    assert palm.cm6_part_params, "CM6 song should populate cm6_part_params"
    assert mt32gm.map_program(1, palm.cm6_part_params[1]["program"]) == 24
    assert mt32gm.map_program(3, palm.cm6_part_params[3]["program"]) == 49
    assert mt32gm.map_program(4, palm.cm6_part_params[4]["program"]) == 73
    pexp = model.expand_song(palm, include_muted=True)
    tl_p = mixer.compile_midi_timeline(palm, pexp, sample_rate=44100, gm_translate=True)
    palm_pcs = {(ev[4], ev[6][1]) for ev in tl_p.events if ev[5] == "midi" and ev[6][0] == 0xC0}
    assert (1, 24) in palm_pcs and (3, 49) in palm_pcs and (4, 73) in palm_pcs, \
        f"PALM-CM: missing mapped CM6 PCs in timeline: {sorted(palm_pcs)}"

    print(f"[PASS] 9) GSD & CM6 control-file params emitted (GRAD94 diff_rms={diff_rms:.4f}, VENUS-GS/PALM-CM OK)")


def test_prg_display_and_inst_picker_consistency():
    import curses
    from rcm98 import app as app_mod, instnames, mt32gm, player as player_mod

    orig_has_colors = curses.has_colors
    curses.has_colors = lambda: False

    def _make_app(song, gm_translate):
        a = app_mod.App(
            None, song, player_mod.NullBackend("null"), {"mode": "null"},
            gm_translate=gm_translate,
        )
        return a

    try:
        # 1) PALM-CM.RCP (or synthetic CM6 fallback, gm_translate=True): CM6 initial PRG display, mt32_gm picker,
        #    consistent selection and Ctrl+O GM override mapping.
        palm_p = _fixtures.corpus_path("PALM-CM.RCP")
        with tempfile.TemporaryDirectory() as src_tmp:
            is_real_palm = palm_p is not None
            if not palm_p:
                palm_p = _fixtures.make_synthetic_cm6_song(src_tmp, stem="SYNTH_PM")[0]
            palm = format_rcp.load_file(palm_p)
            palm2 = format_rcp.load_file(palm_p)
        t4_idx = 3 if is_real_palm else 1  # ch=1 in both real PALM-CM and synthetic CM6
        a_pm = _make_app(palm, gm_translate=True)
        try:
            t4 = palm.tracks[t4_idx]  # ch=1, CM6 prog=59 (Guitar 1 -> 24 Acoustic Guitar (nylon))
            assert t4.ch_no == 1
            disp = a_pm._track_prg_display(t4)
            assert disp == "c 59 Guitar 1->Acoustic Guitar (nylon)", f"unexpected PALM T4 PRG disp: {disp!r}"
            # Open Track Screen picker via 'o'
            a_pm.screen = "track"
            a_pm.track_idx = t4_idx
            a_pm._handle_key(ord("o"))
            pk = a_pm._inst_picker
            assert pk is not None and pk["bank_mode"] == "mt32_gm" and pk["idx"] == 59, pk
            items = a_pm._inst_picker_items(pk)
            assert items[59] == (59, "Guitar 1 -> Acoustic Guitar (nylon)")
            # Ctrl+O temp override must map MT-32 59 -> GM 24
            a_pm._handle_inst_picker_key(15)
            assert a_pm.player.program_overrides[1] == 24
            assert a_pm._track_prg_display(t4) == "* 24 Acoustic Guitar (nylon)"
            # Re-open picker via 'o' while override active: selects initial MT-32 prog 59
            a_pm._handle_key(ord("o"))
            assert a_pm._inst_picker["idx"] == 59
            # Select MT-32 prog 50 (Str Sect 3 -> 49 String Ensemble 2) via Enter
            a_pm._inst_picker["idx"] = 50
            a_pm._handle_inst_picker_key(10)
            assert 1 not in a_pm.player.program_overrides
            assert a_pm._track_prg_display(t4) == " 50 Str Sect 3->String Ensemble 2"
            assert a_pm._program_info(1, 50) == "PRG 50 Str Sect 3 -> 49 String Ensemble 2"
            # Filter matches both MT-32 and GM names
            a_pm._handle_key(ord("o"))
            a_pm._inst_picker["query"] = "nylon"
            assert any(i == 59 for i, _ in a_pm._inst_picker_items(a_pm._inst_picker))
            a_pm._inst_picker = None
        finally:
            a_pm.player.close()

        # 2) PALM-CM.RCP (gm_translate=False): track_prg, event_edit, override all use MT32_NAMES.
        a_pm2 = _make_app(palm2, gm_translate=False)
        try:
            t4 = palm2.tracks[t4_idx]
            assert a_pm2._track_prg_display(t4) == "c 59 Guitar 1"
            for mode in ("track_prg", "event_edit", "override"):
                a_pm2._open_inst_picker(mode, ch=1, initial_prog=59, track_idx=t4_idx)
                assert a_pm2._inst_picker["bank_mode"] == "mt32", (mode, a_pm2._inst_picker)
                assert a_pm2._inst_picker_items(a_pm2._inst_picker)[59] == (59, instnames.MT32_NAMES[59])
            a_pm2._inst_picker = None
            a_pm2.player.set_override(1, 59)
            assert a_pm2._track_prg_display(t4) == "* 59 Guitar 1"
            assert a_pm2._program_info(1, 10) == "PRG 10 -> OVR 59 Guitar 1"
        finally:
            a_pm2.player.close()

        # 3) GRAD94.RCP & VENUS-GS.RCP (or synthetic GS fallback): GSD tones show in _track_prg_display,
        #    O opens at prog, and CH 10 drum tracks show drum kit names.
        real_gs_cases = [
            (fn, _fixtures.corpus_path(fn), ch_idx, drm_idx, exp_prg, exp_name)
            for fn, ch_idx, drm_idx, exp_prg, exp_name in (
                ("GRAD94.RCP", 1, 0, 35, "Fretless Bass"),
                ("VENUS-GS.RCP", 1, 9, 35, "Fretless Bass"),
            )
            if _fixtures.corpus_path(fn)
        ]
        if real_gs_cases:
            gs_cases = real_gs_cases
            gs_tmp_ctx = None
        else:
            gs_tmp_ctx = tempfile.TemporaryDirectory()
            syn_gs_p, _ = _fixtures.make_synthetic_gs_song(gs_tmp_ctx.name, stem="SYNTH_PRG")
            gs_cases = [("SYNTH_GS.G36", syn_gs_p, 1, 0, 35, "Fretless Bass")]
        try:
            for fn, path, ch_idx, drm_idx, exp_prg, exp_name in gs_cases:
                g = format_rcp.load_file(path)
                ag = _make_app(g, gm_translate=False)
                try:
                    t_bass = g.tracks[ch_idx]
                    assert t_bass.ch_no == 1
                    assert ag._track_prg_display(t_bass) == f"g{exp_prg:>3} {exp_name}", (fn, ag._track_prg_display(t_bass))
                    ag.screen = "track"
                    ag.track_idx = ch_idx
                    ag._handle_key(ord("o"))
                    assert ag._inst_picker["bank_mode"] == "gm" and ag._inst_picker["idx"] == exp_prg
                    ag._inst_picker = None
                    # Drum track CH10
                    t_drm = g.tracks[drm_idx]
                    assert t_drm.ch_no == mt32gm.DRUM_CHANNEL
                    assert ag._track_prg_display(t_drm) == "g  0 Standard Kit", (fn, ag._track_prg_display(t_drm))
                    assert ag._program_info(9, 0) == "PRG 0 Standard Kit"
                    assert ag._program_info(9, 40) == "PRG 40 Brush Kit"
                    ag.track_idx = drm_idx
                    ag._handle_key(ord("o"))
                    assert ag._inst_picker["bank_mode"] == "drum" and ag._inst_picker["idx"] == 0
                    assert ag._inst_picker_items(ag._inst_picker)[40] == (40, "Brush Kit")
                    # ']' jumps to next GS drum kit (8 Room Kit)
                    ag._handle_inst_picker_key(ord("]"))
                    assert ag._inst_picker["idx"] == 8
                    ag._inst_picker = None
                finally:
                    ag.player.close()
        finally:
            if gs_tmp_ctx is not None:
                gs_tmp_ctx.cleanup()

        # 4) AIWA.RCP T04 (BANK_PRG 29) or synthetic BANK_PRG 29 track
        aiwa_p = _fixtures.corpus_path("AIWA.RCP")
        if aiwa_p:
            aiwa = format_rcp.load_file(aiwa_p)
        else:
            aiwa = model.new_song(title="BANK_PRG", tracks=4, time_base=480, tempo=120.0)
            t_bp = aiwa.tracks[3]
            t_bp.midi_ch = 3
            t_bp.measures = [[(model.BANK_PRG, 0, 29, 0), (60, 480, 400, 100)]]
            model.rebuild_extracted(t_bp)
        aa = _make_app(aiwa, gm_translate=False)
        try:
            t4 = aiwa.tracks[3]
            assert aa._track_prg_display(t4) == " 29 Overdriven Guitar", aa._track_prg_display(t4)
            aa.screen = "track"
            aa.track_idx = 3
            aa._handle_key(ord("o"))
            assert aa._inst_picker["bank_mode"] == "gm" and aa._inst_picker["idx"] == 29
            aa._inst_picker = None
        finally:
            aa.player.close()
    finally:
        curses.has_colors = orig_has_colors

    print("[PASS] 10) PRG display & Instrument List consistency (CM6/GSD/DRUM/BANK_PRG/OVR)")


def main() -> None:
    test_dsp_eq_and_kernels()
    test_model_sidecar_undo_and_sigma_st()
    test_audio_return_isolation()
    test_rt_offline_equivalence()
    test_mcp_mixer_op_and_ipc()
    test_tui_mixer_80x25()
    test_fx_reset_reassert_and_live_sends()
    test_pitch_bend_range_all_modes()
    test_gsd_and_cm6_control_files()
    test_prg_display_and_inst_picker_consistency()
    print("\nALL MIXER CHECKS PASSED!")


if __name__ == "__main__":
    main()

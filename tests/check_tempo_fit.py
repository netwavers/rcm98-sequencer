#!/usr/bin/env python3
"""Phase 3 checks: onset-based fractional BPM & head-offset fitting.
  - Synthetic 117.5 BPM 4/4 click track with 135ms leading silence
  - SessionController audio_track_op('fit_tempo', apply=True) + Undo
  - Real-world stem check on out/noel_stem_test/stems/noel_Drums.mp3 (if present)

Run: .venv/bin/python tests/check_tempo_fit.py
"""

import math
import os
import sys
import tempfile
import wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import numpy as np  # noqa: E402

from rcm98 import audio_analysis, controller  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
NOEL_DRUMS = os.path.join(PROJECT, "out", "noel_stem_test", "stems", "noel_Drums.mp3")


def _make_click_wav(path: str, bpm: float = 117.5, lead_sec: float = 0.135, dur_sec: float = 30.0, sr: int = 44100):
    n = int(round(dur_sec * sr))
    sig = np.zeros(n, dtype=np.float32)
    period = 60.0 / bpm

    # Kick (100Hz decaying sine) for beat 1, hi-click (1.2kHz) for beats 2-4
    kick_len = int(0.08 * sr)
    tk = np.arange(kick_len, dtype=np.float32) / sr
    kick = 0.85 * np.sin(2.0 * math.pi * 95.0 * tk) * np.exp(-tk * 35.0)

    hat_len = int(0.04 * sr)
    th = np.arange(hat_len, dtype=np.float32) / sr
    click = 0.45 * np.sin(2.0 * math.pi * 1200.0 * th) * np.exp(-th * 80.0)

    k = 0
    while True:
        pos = int(round((lead_sec + k * period) * sr))
        if pos >= n:
            break
        hit = kick if (k % 4 == 0) else click
        end = min(n, pos + len(hit))
        sig[pos:end] += hit[:end - pos]
        k += 1

    pcm = (np.clip(sig, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def check_synthetic_and_controller(tmp):
    wav_path = _make_click_wav(os.path.join(tmp, "click_117_5.wav"), bpm=117.5, lead_sec=0.135, dur_sec=30.0)
    ctrl = controller.SessionController(audio_mode="null")
    assert ctrl.song_new(title="FIT TEST", tempo=120.0)["ok"]
    assert ctrl.audio_track_op("add", path=wav_path, name="Drums")["ok"]

    # Dry-run estimate
    r_est = ctrl.audio_track_op("fit_tempo", audio_track=1, apply=False)
    assert r_est["ok"], r_est
    est_bpm = r_est["estimated_bpm"]
    est_off = r_est["recommended_offset_ms"]
    assert abs(est_bpm - 117.5) <= 0.05, r_est
    assert abs(est_off - (-135.0)) <= 15.0, r_est
    assert r_est["confidence"] >= 0.4, r_est
    assert r_est["applied"] is False and ctrl.song.tempo == 120.0

    # Apply + Undo
    r_app = ctrl.audio_track_op("fit_tempo", audio_track=1, apply=True)
    assert r_app["ok"] and r_app["applied"] is True
    assert abs(ctrl.song.tempo - 117.5) <= 0.05
    assert abs(ctrl.song.audio_offset_ms - (-135.0)) <= 15.0
    assert ctrl.song_history("undo")["ok"]
    assert ctrl.song.tempo == 120.0 and ctrl.song.audio_offset_ms == 0.0
    ctrl.close()
    print(f"[PASS] synthetic click fit (est={est_bpm} BPM, off={est_off:+.1f}ms, conf={r_est['confidence']:.2f}, err={r_est['mean_onset_err_ms']:.1f}ms)")


def check_real_noel_drums():
    if not os.path.isfile(NOEL_DRUMS):
        print("[SKIP] Noel Drums stem not present")
        return
    ctrl = controller.SessionController(audio_mode="null")
    assert ctrl.song_new(title="NOEL FIT", tempo=118.0)["ok"]
    assert ctrl.audio_track_op("add", path=NOEL_DRUMS, name="noel_Drums")["ok"]
    r = ctrl.audio_track_op("fit_tempo", audio_track=1, apply=False)
    ctrl.close()
    assert r["ok"], r
    bpm = r["estimated_bpm"]
    assert 116.5 <= bpm <= 118.5, f"unexpected Noel Drums BPM: {r}"
    print(
        f"[PASS] real Noel Drums fit: {bpm} BPM, "
        f"off={r['recommended_offset_ms']:+.1f}ms, "
        f"conf={r['confidence']:.2f}, err={r['mean_onset_err_ms']:.1f}ms, "
        f"top={r['candidates'][:3]}"
    )


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_synthetic_and_controller(tmp)
    check_real_noel_drums()
    print("TEMPO FIT CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

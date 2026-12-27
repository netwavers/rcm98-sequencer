#!/usr/bin/env python3
"""Tests for Phase A4 Audio -> MIDI transcription & external MIDI import.

Verifies:
- Built-in numpy YIN monophonic tracker (C4 -> E4 -> G4) with strict sum(ST)==nominal
- Built-in numpy 3-band drum onset detector (Kick 36 & HiHat 42 -> CH10)
- Spotify basic-pitch CLI (.venv-a2m) polyphonic chord transcription
- External .mid import with time_base rescaling (480 -> 48)
- SessionController audio_track_op('to_midi' / 'import_midi') + Undo/Redo
"""

from __future__ import annotations

import array
import math
import os
import random
import sys
import tempfile
import wave

import mido

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98 import audio_to_midi, model  # noqa: E402
from rcm98.controller import SessionController  # noqa: E402


def _write_wav(path: str, samples: list[float], sr: int = 44100) -> str:
    buf = array.array("h")
    for x in samples:
        s = int(max(-32767, min(32767, round(x * 32767))))
        buf.append(s)
        buf.append(s)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())
    return path


def _make_melody_wav(path: str, sr: int = 44100) -> str:
    # C4 (0-0.5s), E4 (0.5-1.0s), G4 (1.0-1.5s)
    freqs = [261.63, 329.63, 392.00]
    seg_n = int(0.5 * sr)
    samples: list[float] = []
    for f in freqs:
        for i in range(seg_n):
            env = min(1.0, i / 400.0, (seg_n - 1 - i) / 400.0)
            samples.append(0.6 * env * math.sin(2.0 * math.pi * f * i / sr))
    return _write_wav(path, samples, sr=sr)


def _make_chord_wav(path: str, sr: int = 44100) -> str:
    # C major triad (C4+E4+G4) for 1.5s
    n = int(1.5 * sr)
    freqs = [261.63, 329.63, 392.00]
    samples: list[float] = []
    for i in range(n):
        env = min(1.0, i / 800.0, (n - 1 - i) / 800.0)
        val = sum(math.sin(2.0 * math.pi * f * i / sr) for f in freqs) / len(freqs)
        samples.append(0.65 * env * val)
    return _write_wav(path, samples, sr=sr)


def _make_drum_wav(path: str, sr: int = 44100) -> str:
    rng = random.Random(42)
    n = int(2.0 * sr)
    samples = [0.0] * n
    # Kick bursts at t=0.25s, 0.75s (60Hz decaying sine)
    for t0 in (0.25, 0.75):
        s0 = int(t0 * sr)
        for i in range(int(0.15 * sr)):
            if s0 + i < n:
                env = math.exp(-i / (0.03 * sr))
                samples[s0 + i] += 0.85 * env * math.sin(2.0 * math.pi * 65.0 * i / sr)
    # Hi-hat bursts at t=0.50s, 1.00s, 1.50s (high-frequency alternating noise)
    for t0 in (0.50, 1.00, 1.50):
        s0 = int(t0 * sr)
        for i in range(int(0.06 * sr)):
            if s0 + i < n:
                env = math.exp(-i / (0.015 * sr))
                alt = 1.0 if (i % 2 == 0) else -1.0
                samples[s0 + i] += 0.65 * env * alt * (0.5 + 0.5 * rng.random())
    return _write_wav(path, samples, sr=sr)


def _track_pitches(tr: model.Track) -> list[int]:
    return [ev[0] for m in tr.measures for ev in m if ev[0] < 0x80 and ev[2] > 0 and ev[3] > 0]


def test_mono_yin():
    with tempfile.TemporaryDirectory() as tmp:
        mel = _make_melody_wav(os.path.join(tmp, "melody.wav"))
        song = model.new_song(title="YIN", tracks=4, time_base=48, tempo=120)
        song.audio_tracks = [model.AudioTrack(name="Lead", clips=[model.AudioClip(path=mel)])]
        res = audio_to_midi.transcribe_audio_track(song, 0, mode="mono", quantize=16)
        assert res["backend"] == "mono"
        tr = song.tracks[res["target_track"] - 1]
        pitches = _track_pitches(tr)
        assert set(pitches) >= {60, 64, 67}, f"expected C4/E4/G4, got {pitches}"
        nom = model.nominal_measure_ticks(song)
        for m in tr.measures:
            assert model.measure_ticks(m) == nom, f"sum(ST) mismatch: {model.measure_ticks(m)} != {nom}"
    print(f"[PASS] mono YIN transcription -> pitches={pitches}")


def test_drums_dsp():
    with tempfile.TemporaryDirectory() as tmp:
        drm = _make_drum_wav(os.path.join(tmp, "Suno_Drums.wav"))
        song = model.new_song(title="DRUMS", tracks=4, time_base=48, tempo=120)
        song.audio_tracks = [model.AudioTrack(name="Drums", clips=[model.AudioClip(path=drm)])]
        assert audio_to_midi.resolve_backend("auto", "Drums") == "drums"
        res = audio_to_midi.transcribe_audio_track(song, 0, mode="auto", quantize=16)
        assert res["backend"] == "drums" and res["midi_ch"] == 10
        tr = song.tracks[res["target_track"] - 1]
        pitches = _track_pitches(tr)
        assert 36 in pitches, f"expected kick 36 in {pitches}"
        assert 42 in pitches, f"expected hi-hat 42 in {pitches}"
    print(f"[PASS] drums 3-band onset transcription -> CH10 pitches={sorted(set(pitches))}")


def test_basic_pitch():
    bp = audio_to_midi.find_basic_pitch()
    assert bp is not None, "expected .venv-a2m/bin/basic-pitch to be installed"
    with tempfile.TemporaryDirectory() as tmp:
        chd = _make_chord_wav(os.path.join(tmp, "chord.wav"))
        song = model.new_song(title="BP", tracks=4, time_base=48, tempo=120)
        song.audio_tracks = [model.AudioTrack(name="Piano", clips=[model.AudioClip(path=chd)])]
        res = audio_to_midi.transcribe_audio_track(song, 0, mode="basic_pitch", quantize=16)
        assert res["backend"] == "basic_pitch"
        tr = song.tracks[res["target_track"] - 1]
        pitches = set(_track_pitches(tr))
        # C4/E4/G4 triad (allow octave/harmonic extras from ML model)
        hit_pcs = {p % 12 for p in pitches}
        assert {0, 4, 7}.issubset(hit_pcs), f"expected C/E/G pitch classes, got {sorted(pitches)}"
    print(f"[PASS] basic-pitch ONNX polyphonic transcription -> pitches={sorted(pitches)}")


def test_import_midi_and_controller():
    with tempfile.TemporaryDirectory() as tmp:
        mid_path = os.path.join(tmp, "suno_out.mid")
        mid = mido.MidiFile(type=1, ticks_per_beat=480)
        mt = mido.MidiTrack()
        mid.tracks.append(mt)
        mt.append(mido.MetaMessage("track_name", name="SunoKeys", time=0))
        mt.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=0))
        mt.append(mido.Message("note_off", channel=0, note=60, velocity=64, time=480))
        mt.append(mido.Message("note_on", channel=0, note=67, velocity=90, time=0))
        mt.append(mido.Message("note_off", channel=0, note=67, velocity=64, time=480))
        mid.save(mid_path)

        mel = _make_melody_wav(os.path.join(tmp, "vox.wav"))
        ctrl = SessionController(audio_mode="null")
        ctrl.song_new(title="A4_CTRL", tracks=6, time_base=48, tempo=120)
        assert ctrl.audio_track_op("add", path=mel, name="Vocal")["ok"]
        r_tm = ctrl.audio_track_op("to_midi", audio_track=1, mode="mono", quantize=16)
        assert r_tm["ok"] and r_tm["notes"] >= 3, r_tm
        r_im = ctrl.audio_track_op("import_midi", path=mid_path)
        assert r_im["ok"] and r_im["count"] == 1 and r_im["notes_total"] == 2, r_im

        imp_ti = r_im["tracks"][0]["target_track"] - 1
        imp_tr = ctrl.song.tracks[imp_ti]
        assert _track_pitches(imp_tr) == [60, 67]

        # Undo import_midi clears imported track
        assert ctrl.song_history("undo")["ok"]
        assert _track_pitches(ctrl.song.tracks[imp_ti]) == []
    print("[PASS] import_midi (480->48 rescale) & SessionController to_midi/import_midi + Undo")


def main():
    test_mono_yin()
    test_drums_dsp()
    test_basic_pitch()
    test_import_midi_and_controller()
    print("ALL PHASE A4 AUDIO->MIDI TESTS PASSED")


if __name__ == "__main__":
    main()

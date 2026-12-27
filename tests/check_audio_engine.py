#!/usr/bin/env python3
"""Tests for Phase A2 real-time AudioEngine & Player synchronization.

Verifies:
- AudioCache ffmpeg decode (WAV & MP3), cache reuse, and 10ms peak envelope
- AudioEngine.render_block() mixing, gain_db, pan, fades, negative offset trim
- Live MUTE / SOLO (including cross-domain MIDI SOLO) with anti-click ramp
- audio_latency_ms playback delay / advance alignment
- Player integration: audio-only playback length, live MUTE without stopping,
  pause/resume, and loop wrap invoking AudioEngine.seek()
"""

from __future__ import annotations

import array
import math
import os
import subprocess
import sys
import tempfile
import time
import wave

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98 import audio_engine, model  # noqa: E402
from rcm98.player import NullBackend, Player  # noqa: E402


def _make_const_wav(path: str, val: float = 0.5, duration: float = 0.5, sr: int = 44100) -> str:
    n = int(round(sr * duration))
    s = int(max(-32767, min(32767, round(val * 32767))))
    buf = array.array("h", [s, s] * n)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())
    return path


def _make_sine_wav(path: str, freq: float = 440.0, duration: float = 0.5,
                   amp: float = 0.5, sr: int = 44100) -> str:
    n = int(round(sr * duration))
    buf = array.array("h")
    for i in range(n):
        s = int(32767 * amp * math.sin(2.0 * math.pi * freq * i / sr))
        buf.append(s)
        buf.append(s)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())
    return path


def test_cache_and_peaks():
    assert audio_engine.is_available(), "numpy/sounddevice/ffmpeg must be available"
    cache = audio_engine.AudioCache()
    with tempfile.TemporaryDirectory() as tmp:
        wav_p = _make_sine_wav(os.path.join(tmp, "s.wav"), duration=0.5, amp=0.6)
        mp3_p = os.path.join(tmp, "s.mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-i", wav_p, "-codec:a", "libmp3lame", "-qscale:a", "2", mp3_p],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        e1 = cache.get(wav_p)
        e2 = cache.get(wav_p)
        assert e1 is not None and e1 is e2, "cache must reuse identical file"
        assert e1.data.shape == (22050, 2) and e1.data.dtype == np.float32

        emp3 = cache.get(mp3_p)
        assert emp3 is not None and emp3.duration_sec >= 0.48

        peaks = cache.get_peaks(wav_p, bucket_ms=10.0)
        assert peaks is not None and peaks.shape == (50, 2)
        assert float(peaks[:, 1].max()) > 0.55 and float(peaks[:, 0].min()) < -0.55
    cache.close()
    print("[PASS] AudioCache decode (WAV/MP3), reuse, and 10ms peak cache")


def test_render_block_mix_gain_pan_fade_and_offset():
    with tempfile.TemporaryDirectory() as tmp:
        c1 = _make_const_wav(os.path.join(tmp, "c1.wav"), val=0.4, duration=0.5)
        c2 = _make_const_wav(os.path.join(tmp, "c2.wav"), val=0.2, duration=0.5)
        song = model.new_song(title="MIX", tracks=2, time_base=48, tempo=120)
        song.audio_tracks = [
            model.AudioTrack(
                name="Left",
                gain_db=0.0,
                pan=-1.0,
                clips=[model.AudioClip(path=c1)],
            ),
            model.AudioTrack(
                name="Right",
                gain_db=-6.0206,  # ~0.5x linear
                pan=1.0,
                clips=[model.AudioClip(path=c2, fade_in_sec=0.02, fade_out_sec=0.02)],
            ),
        ]
        exp = model.expand_song(song)
        eng = audio_engine.AudioEngine(song, null_output=True)
        eng.prepare(exp)

        # Mid block (past fade-in): L has c1 (~0.4), R has c2 * 0.5 (~0.1)
        blk = eng.render_block(2000, 512, apply_smoothing=False)
        assert abs(float(blk[:, 0].mean()) - 0.4) < 0.01, blk[0]
        assert abs(float(blk[:, 1].mean()) - 0.1) < 0.01, blk[0]

        # Fade-in start on right track starts at 0 and ramps up
        blk_fi = eng.render_block(0, 512, apply_smoothing=False)
        assert abs(float(blk_fi[0, 1])) < 0.005
        assert float(blk_fi[-1, 1]) > float(blk_fi[0, 1])

        # Negative global offset trims head -> 0.5s - 0.2s = 0.3s
        song.audio_offset_ms = -200.0
        eng.prepare(exp)
        assert abs(eng.audible_end_sec() - 0.3) < 0.005
        # Past 0.3s is silent
        blk_end = eng.render_block(int(0.35 * 44100), 256, apply_smoothing=False)
        assert float(np.abs(blk_end).max()) == 0.0

        # Positive latency shifts start frame later (frame_pos = base - latency)
        song.audio_offset_ms = 0.0
        song.audio_latency_ms = 50.0  # 2205 frames delay
        eng.start(0.0, expanded=exp)
        assert eng._frame_pos == -2205
        eng.stop()
        eng.close()
    print("[PASS] AudioEngine mix, gain_db, pan, fades, negative offset, latency")


def test_live_mute_solo_and_ramp():
    with tempfile.TemporaryDirectory() as tmp:
        c1 = _make_const_wav(os.path.join(tmp, "m1.wav"), val=0.5, duration=0.5)
        song = model.new_song(title="SOLO", tracks=2, time_base=48, tempo=120)
        song.audio_tracks = [
            model.AudioTrack(name="Stem", clips=[model.AudioClip(path=c1)]),
        ]
        exp = model.expand_song(song)
        eng = audio_engine.AudioEngine(song, null_output=True)
        eng.start(0.0, expanded=exp)

        b1 = eng.render_block(0, 256)
        assert abs(float(b1[-1, 0]) - 0.5) < 0.01

        # Mute live -> first block ramps smoothly down, next block is completely silent
        song.audio_tracks[0].muted = True
        b2 = eng.render_block(256, 256)
        assert float(b2[0, 0]) > float(b2[-1, 0])
        assert abs(float(b2[-1, 0])) < 0.01
        b3 = eng.render_block(512, 256)
        assert float(np.abs(b3).max()) == 0.0

        # Unmute + solo MIDI track -> cross-domain SOLO silences AudioTrack
        song.audio_tracks[0].muted = False
        song.tracks[0].solo = True
        b4 = eng.render_block(768, 256)
        assert float(np.abs(b4).max()) == 0.0

        # Clear MIDI solo -> AudioTrack returns smoothly
        song.tracks[0].solo = False
        b5 = eng.render_block(1024, 256)
        assert float(b5[-1, 0]) > 0.45
        eng.stop()
        eng.close()
    print("[PASS] live MUTE/SOLO (cross-domain) and anti-click ramping")


class _SpyAudioEngine(audio_engine.AudioEngine):
    def __init__(self, song):
        super().__init__(song, null_output=True)
        self.events = []

    def start(self, base_sec, expanded=None, time_shift=0):
        self.events.append(("start", round(base_sec, 4)))
        super().start(base_sec, expanded=expanded, time_shift=time_shift)

    def seek(self, base_sec):
        self.events.append(("seek", round(base_sec, 4)))
        super().seek(base_sec)

    def stop(self):
        self.events.append(("stop",))
        super().stop()


def test_player_sync_audio_only_and_loop():
    with tempfile.TemporaryDirectory() as tmp:
        wav_p = _make_sine_wav(os.path.join(tmp, "stem.wav"), duration=0.45, amp=0.4)

        # A) Audio-only song (no MIDI notes) plays for audio duration
        ao = model.new_song(title="AUDIO ONLY", tracks=2, time_base=48, tempo=120)
        ao.audio_tracks = [model.AudioTrack(name="Stem", clips=[model.AudioClip(path=wav_p)])]
        spy = _SpyAudioEngine(ao)
        pl = Player(ao, NullBackend(), audio_engine=spy)
        pl.play(0)
        time.sleep(0.15)
        assert pl.state == "playing", f"expected playing, got {pl.state}"
        assert pl.total_ticks > 0
        # Live mute keeps playing
        ao.audio_tracks[0].muted = True
        pl.sync_mute_solo()
        assert pl.state == "playing"
        ao.audio_tracks[0].muted = False
        pl.pause()
        assert pl.state == "paused"
        pl.resume()
        assert pl.state == "playing"
        pl.stop()
        assert pl.state == "stopped"
        assert any(e[0] == "start" for e in spy.events)
        assert any(e[0] == "stop" for e in spy.events)
        spy.close()

        # B) Loop playback triggers AudioEngine.seek() on wrap
        loop_song = model.new_song(title="LOOP", tracks=2, time_base=48, tempo=240, beat_n=1, beat_d=4)
        loop_song.tracks[0].measures = [[(60, 48, 24, 100)], [(64, 48, 24, 100)]]
        model.rebuild_extracted(loop_song.tracks[0])
        loop_song.audio_tracks = [model.AudioTrack(name="Backing", clips=[model.AudioClip(path=wav_p)])]
        spy2 = _SpyAudioEngine(loop_song)
        pl2 = Player(loop_song, NullBackend(), audio_engine=spy2)
        pl2.set_loop(0, 0)  # 0.25s per measure @ 240 BPM
        pl2.play(0)
        time.sleep(0.65)
        pl2.stop()
        seeks = [e for e in spy2.events if e[0] == "seek"]
        assert len(seeks) >= 1, f"expected loop seek(), got events={spy2.events}"
        assert seeks[0][1] == 0.0
        spy2.close()
    print("[PASS] Player sync (audio-only, live mute, pause/resume, loop seek)")


def main():
    test_cache_and_peaks()
    test_render_block_mix_gain_pan_fade_and_offset()
    test_live_mute_solo_and_ramp()
    test_player_sync_audio_only_and_loop()
    print("ALL PHASE A2 AUDIO ENGINE TESTS PASSED")


if __name__ == "__main__":
    main()

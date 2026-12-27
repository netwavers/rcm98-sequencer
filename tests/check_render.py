#!/usr/bin/env python3
"""Tests for playback-faithful offline sound rendering (WAV/MP3/FLAC/OGG/stems)."""

from __future__ import annotations

import array
import asyncio
import json
import os
import sys
import tempfile
import wave

import mido

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98 import model, render  # noqa: E402
from rcm98.controller import SessionController  # noqa: E402


def _make_demo_song() -> model.Song:
    song = model.new_song(title="RENDER TEST", tracks=4, time_base=48, tempo=120)
    # TRK 1: Piano (audible)
    t1 = song.tracks[0]
    t1.midi_ch = 0
    t1.memo = b"Piano"
    t1.measures = [[
        (model.PROGRAM, 0, 0, 0),
        (60, 48, 44, 96),
        (64, 48, 44, 92),
        (67, 48, 44, 98),
        (72, 48, 44, 100),
    ]]
    model.rebuild_extracted(t1)

    # TRK 2: Bass (audible)
    t2 = song.tracks[1]
    t2.midi_ch = 1
    t2.memo = b"Bass"
    t2.measures = [[
        (model.PROGRAM, 0, 33, 0),
        (36, 96, 88, 100),
        (43, 96, 88, 96),
    ]]
    model.rebuild_extracted(t2)

    # TRK 3: Muted pad (must be excluded from mix & stems)
    t3 = song.tracks[2]
    t3.midi_ch = 2
    t3.mode = 1  # muted
    t3.memo = b"MutedPad"
    t3.measures = [[
        (model.PROGRAM, 0, 88, 0),
        (72, 192, 180, 100),
    ]]
    model.rebuild_extracted(t3)
    return song


def _wav_peak(path: str) -> float:
    with wave.open(path, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    samples = array.array("h")
    samples.frombytes(raw)
    if not samples:
        return 0.0
    return max(abs(s) for s in samples) / 32767.0


def test_build_render_smf_fidelity():
    song = _make_demo_song()
    with tempfile.TemporaryDirectory() as tmp:
        mid_path = os.path.join(tmp, "fid.mid")
        info = render.build_render_smf(song, mid_path, gm_translate=True, bend_override=12, tail_sec=1.0)
        # TRK1 (4 notes) + TRK2 (2 notes); muted TRK3 excluded
        assert info["notes"] == 6, f"expected 6 audible notes, got {info['notes']}"
        mid = mido.MidiFile(mid_path)
        has_rpn_12 = False
        for tr in mid.tracks:
            for msg in tr:
                if msg.type == "control_change" and msg.control == 6 and msg.value == 12:
                    has_rpn_12 = True
        assert has_rpn_12, "bend_override=12 should inject RPN data entry CC6=12"
    print("1) build_render_smf fidelity (mute + RPN bend=12): PASS")


def test_render_formats_and_normalize():
    song = _make_demo_song()
    with tempfile.TemporaryDirectory() as tmp:
        # Plain WAV
        wav_path = os.path.join(tmp, "mix.wav")
        r_wav = render.render_audio(song, wav_path, sample_rate=44100, gain=0.35, tail_sec=0.5)
        assert os.path.isfile(wav_path) and r_wav["bytes"] > 10000
        with wave.open(wav_path, "rb") as wf:
            assert wf.getframerate() == 44100
            assert wf.getnframes() > 44100
        peak_raw = _wav_peak(wav_path)
        assert peak_raw > 0.01, f"WAV appears silent: peak={peak_raw}"

        # Overwrite refusal
        refused = False
        try:
            render.render_audio(song, wav_path, overwrite=False)
        except FileExistsError:
            refused = True
        assert refused, "overwrite=False must refuse existing file"

        # Normalized WAV (~ -1 dBFS => ~0.891)
        norm_path = os.path.join(tmp, "mix_norm.wav")
        r_norm = render.render_audio(
            song, norm_path, sample_rate=44100, gain=0.35, normalize=True, tail_sec=0.5
        )
        assert r_norm["normalized"]["applied"] is True
        peak_norm = _wav_peak(norm_path)
        assert 0.85 <= peak_norm <= 0.93, f"expected peak ~0.891, got {peak_norm}"

        # MP3, FLAC, OGG
        for ext in (".mp3", ".flac", ".ogg"):
            p = os.path.join(tmp, f"mix{ext}")
            res = render.render_audio(song, p, sample_rate=44100, tail_sec=0.5)
            assert os.path.isfile(p) and res["bytes"] > 1000, f"{ext} output invalid: {res}"

        # Stems (only TRK1 & TRK2; muted TRK3 skipped)
        stem_dir = os.path.join(tmp, "stems")
        sr = render.render_stems(song, stem_dir, fmt="wav", normalize=True, tail_sec=0.5)
        assert sr["count"] == 2, f"expected 2 audible stems, got {sr}"
        names = sorted(os.path.basename(s["path"]) for s in sr["stems"])
        assert names == ["trk01_Piano.wav", "trk02_Bass.wav"], f"unexpected stems: {names}"
    print("2) render WAV/MP3/FLAC/OGG, overwrite guard, normalize & stems: PASS")


async def _test_mcp_audio_render():
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    with tempfile.TemporaryDirectory() as tmp:
        out_wav = os.path.join(tmp, "mcp_out.wav")
        stem_dir = os.path.join(tmp, "mcp_stems")
        params = StdioServerParameters(
            command=os.path.join(ROOT, "rcm98-mcp.sh"),
            args=["--audio", "null"],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                def _parse(res, lbl):
                    assert not res.is_error, f"{lbl} error: {res}"
                    d = json.loads(res.content[0].text)
                    assert d.get("ok") is True, f"{lbl} failed: {d}"
                    return d

                _parse(await session.call_tool("song_new", {"title": "MCP_RENDER", "tempo": 120}), "new")
                _parse(await session.call_tool("measure_write_notes", {
                    "track": 1,
                    "measures": [{"index": 1, "notes": [
                        {"pitch": 60, "startBeat": 0, "durationBeats": 1, "velocity": 100},
                        {"pitch": 67, "startBeat": 1, "durationBeats": 1, "velocity": 95},
                    ]}],
                }), "write")
                r1 = _parse(await session.call_tool("audio_render", {
                    "path": out_wav, "normalize": True, "tail_sec": 0.5,
                }), "render wav")
                assert os.path.isfile(out_wav) and r1["bytes"] > 10000
                assert r1["normalized"]["applied"] is True

                r2 = _parse(await session.call_tool("audio_render", {
                    "path": stem_dir, "stems": True, "format": "flac", "tail_sec": 0.5,
                }), "render stems")
                assert r2["count"] == 1 and r2["stems"][0]["format"] == "flac"
    print("3) MCP stdio audio_render (WAV + normalize + FLAC stems): PASS")


def main():
    test_build_render_smf_fidelity()
    test_render_formats_and_normalize()
    asyncio.run(_test_mcp_audio_render())
    print("RENDER CHECKS: PASS")


if __name__ == "__main__":
    main()

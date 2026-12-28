#!/usr/bin/env python3
"""Tests for Phase A1 Audio Track support:
- AudioTrack / AudioClip model, cross-domain SOLO, and Undo/Redo
- Sidecar JSON (<stem>.rcm98.json) auto save/load for RCP/G36/SMF
- Missing audio warning & non-generation for pure MIDI songs
- Offline ffmpeg mixdown (MIDI + Audio, Audio-only, negative offset, stems)
- SessionController & MCP stdio roundtrip for `audio_track_op` (incl. import_dir)
"""

from __future__ import annotations

import array
import asyncio
import json
import math
import os
import sys
import tempfile
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98 import (  # noqa: E402
    format_project,
    format_rcp,
    format_rcp_export,
    format_smf,
    format_smf_export,
    model,
    render,
)
from rcm98.controller import SessionController  # noqa: E402


def _make_sine_wav(path: str, freq: float = 440.0, duration: float = 1.0,
                   sr: int = 44100, amp: float = 0.5) -> str:
    nframes = int(sr * duration)
    buf = array.array("h")
    for i in range(nframes):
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


def _wav_duration(path: str) -> float:
    with wave.open(path, "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def _wav_peak(path: str) -> float:
    with wave.open(path, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    samples = array.array("h")
    samples.frombytes(raw)
    if not samples:
        return 0.0
    return max(abs(s) for s in samples) / 32767.0


def _make_midi_song() -> model.Song:
    song = model.new_song(title="AUDIO TEST", tracks=2, time_base=480, tempo=120)
    t1 = song.tracks[0]
    t1.midi_ch = 0
    t1.memo = b"Keys"
    t1.measures = [[
        (model.PROGRAM, 0, 0, 0),
        (60, 480, 440, 100),
        (64, 480, 440, 100),
    ]]
    model.rebuild_extracted(t1)
    return song


def test_model_solo_and_undo():
    song = _make_midi_song()
    undo = model.UndoStack()
    assert model.track_audible(song, 0) is True

    undo.push(song, "add audio")
    song.audio_tracks.append(
        model.AudioTrack(
            name="Vocals",
            gain_db=-3.0,
            pan=-0.25,
            clips=[model.AudioClip(path="vocals.wav", start_meas=0, offset_ms=-12.5)],
        )
    )
    song.audio_offset_ms = -20.0
    assert model.track_audible(song, 0) is True
    assert model.audio_track_audible(song, 0) is True

    # Cross-domain SOLO: AudioTrack SOLO silences MIDI track
    song.audio_tracks[0].solo = True
    assert model.any_solo(song) is True
    assert model.audio_track_audible(song, 0) is True
    assert model.track_audible(song, 0) is False

    # MIDI SOLO + Audio unsoloed: MIDI audible, Audio silent
    song.audio_tracks[0].solo = False
    song.tracks[0].solo = True
    assert model.track_audible(song, 0) is True
    assert model.audio_track_audible(song, 0) is False

    # Undo restores empty audio_tracks and offset=0
    assert undo.undo(song) == "add audio"
    assert len(song.audio_tracks) == 0
    assert song.audio_offset_ms == 0.0

    # Redo restores track & clip
    assert undo.redo(song) == "add audio"
    assert len(song.audio_tracks) == 1
    assert song.audio_tracks[0].name == "Vocals"
    assert song.audio_offset_ms == -20.0
    assert song.audio_tracks[0].clips[0].offset_ms == -12.5
    print("[PASS] model, cross-domain SOLO, and Undo/Redo")


def test_sidecar_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        # 1) Pure MIDI song must NOT emit a sidecar file
        pure = _make_midi_song()
        pure_mid = os.path.join(tmp, "pure.mid")
        res_pure = format_smf_export.export_smf(pure, pure_mid)
        assert "sidecar" not in res_pure
        assert not os.path.exists(format_project.sidecar_path(pure_mid))

        # 2) Song with AudioTracks writes relative paths and reloads for SMF/RCP/G36
        stems_dir = os.path.join(tmp, "Audio")
        wav_a = _make_sine_wav(os.path.join(stems_dir, "vocals.wav"), freq=440.0, duration=0.5)
        song = _make_midi_song()
        song.audio_offset_ms = -50.0
        song.audio_latency_ms = 12.0
        song.audio_tracks.append(
            model.AudioTrack(
                name="Vocals",
                muted=False,
                solo=False,
                gain_db=-2.5,
                pan=0.2,
                clips=[
                    model.AudioClip(
                        path=wav_a,
                        start_meas=1,
                        start_tick=240,
                        offset_ms=10.0,
                        trim_in_sec=0.05,
                        trim_out_sec=0.45,
                        fade_in_sec=0.02,
                        fade_out_sec=0.03,
                        gain_db=-1.0,
                    )
                ],
            )
        )

        for ext, exporter, loader in [
            (".mid", format_smf_export.export_smf, format_smf.load_file),
            (".rcp", format_rcp_export.export_rcp, format_rcp.load_file),
            (".g36", format_rcp_export.export_g36, format_rcp.load_file),
        ]:
            fp = os.path.join(tmp, f"proj{ext}")
            out = exporter(song, fp)
            sc = format_project.sidecar_path(fp)
            assert out.get("sidecar") == sc and os.path.isfile(sc), f"missing sidecar for {ext}"
            with open(sc, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            assert raw["audio_tracks"][0]["clips"][0]["path"] == os.path.join("Audio", "vocals.wav")

            loaded = loader(fp)
            assert loaded.audio_offset_ms == -50.0
            assert loaded.audio_latency_ms == 12.0
            assert len(loaded.audio_tracks) == 1
            at = loaded.audio_tracks[0]
            assert at.name == "Vocals" and at.gain_db == -2.5 and at.pan == 0.2
            c = at.clips[0]
            assert c.start_meas == 1 and c.start_tick == 240, c.start_tick
            assert c.trim_in_sec == 0.05 and c.trim_out_sec == 0.45
            assert c.fade_in_sec == 0.02 and c.fade_out_sec == 0.03

        # 3) Missing audio file yields a warning without crashing
        missing_song = _make_midi_song()
        missing_song.audio_tracks.append(
            model.AudioTrack(
                name="Ghost",
                clips=[model.AudioClip(path=os.path.join(tmp, "Audio", "does_not_exist.wav"))],
            )
        )
        miss_fp = os.path.join(tmp, "miss.mid")
        format_smf_export.export_smf(missing_song, miss_fp)
        reloaded = format_smf.load_file(miss_fp)
        assert any("does_not_exist.wav" in w for w in reloaded.warnings), reloaded.warnings
    print("[PASS] sidecar save/load roundtrip (SMF/RCP/G36) & missing-file warning")


def test_offline_mixdown_and_stems():
    with tempfile.TemporaryDirectory() as tmp:
        wav1 = _make_sine_wav(os.path.join(tmp, "stem_vox.wav"), freq=440.0, duration=1.0, amp=0.4)
        wav2 = _make_sine_wav(os.path.join(tmp, "stem_gtr.wav"), freq=660.0, duration=0.8, amp=0.3)

        # A) Audio-only song (no MIDI notes -> must succeed without SoundFont!)
        ao = model.new_song(title="AUDIO ONLY", tracks=2, time_base=48, tempo=120)
        ao.audio_offset_ms = -200.0  # trims first 0.2s of 1.0s clip -> ~0.8s
        ao.audio_tracks.append(
            model.AudioTrack(name="Vox", gain_db=0.0, pan=0.0, clips=[model.AudioClip(path=wav1)])
        )
        ao_out = os.path.join(tmp, "audio_only.wav")
        res_ao = render.render_audio(ao, ao_out, soundfont="/nonexistent.sf2", tail_sec=0.0)
        assert res_ao["audio_tracks_mixed"] == 1 and res_ao["audio_clips_mixed"] == 1
        assert res_ao["notes"] == 0
        dur = _wav_duration(ao_out)
        assert 0.75 <= dur <= 0.85, f"expected ~0.8s after -200ms head trim, got {dur:.3f}s"
        assert _wav_peak(ao_out) > 0.2

        # B) MIDI + Audio mixdown + MP3 export
        song = _make_midi_song()
        song.audio_tracks.append(
            model.AudioTrack(
                name="Vox",
                gain_db=-1.0,
                pan=-0.5,
                clips=[model.AudioClip(path=wav1, fade_in_sec=0.05, fade_out_sec=0.05)],
            )
        )
        song.audio_tracks.append(
            model.AudioTrack(
                name="Gtr",
                gain_db=-3.0,
                pan=0.5,
                muted=True,  # muted -> excluded
                clips=[model.AudioClip(path=wav2)],
            )
        )
        mix_wav = os.path.join(tmp, "mix.wav")
        res_mix = render.render_audio(song, mix_wav, normalize=True, tail_sec=0.5)
        assert res_mix["notes"] == 2
        assert res_mix["audio_tracks_mixed"] == 1
        assert res_mix["audio_clips_mixed"] == 1
        assert res_mix["normalized"]["applied"] is True
        assert _wav_peak(mix_wav) > 0.8

        mix_mp3 = os.path.join(tmp, "mix.mp3")
        res_mp3 = render.render_audio(song, mix_mp3, tail_sec=0.5)
        assert os.path.isfile(mix_mp3) and res_mp3["bytes"] > 1000

        # C) include_audio=False excludes AudioTracks
        midi_only = os.path.join(tmp, "midi_only.wav")
        res_mo = render.render_audio(song, midi_only, include_audio=False, tail_sec=0.2)
        assert res_mo["audio_tracks_mixed"] == 0 and res_mo["notes"] == 2

        # D) Stems output emits trk01_* and aud01_* (muted Gtr excluded)
        stem_dir = os.path.join(tmp, "stems")
        stems_res = render.render_stems(song, stem_dir, fmt="wav", tail_sec=0.3)
        assert stems_res["count"] == 2, stems_res
        names = sorted(os.path.basename(s["path"]) for s in stems_res["stems"])
        assert names[0].startswith("aud01_Vox")
        assert names[1].startswith("trk01_Keys")
    print("[PASS] offline ffmpeg mixdown (audio-only, MIDI+audio, MP3, stems)")


def test_controller_and_mcp_stdio():
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    with tempfile.TemporaryDirectory() as tmp:
        stems_dir = os.path.join(tmp, "suno_stems")
        os.makedirs(stems_dir)
        _make_sine_wav(os.path.join(stems_dir, "01_Vocals.wav"), freq=440.0, duration=0.4)
        _make_sine_wav(os.path.join(stems_dir, "02_Drums.wav"), freq=180.0, duration=0.4)
        extra_wav = _make_sine_wav(os.path.join(tmp, "extra_se.wav"), freq=880.0, duration=0.3)

        ctrl = SessionController(audio_mode="null")
        imp = ctrl.audio_track_op("import_dir", path=stems_dir)
        assert imp["ok"] and imp["count"] == 2, imp
        assert ctrl.song_info()["audio_track_count"] == 2

        cfg = ctrl.audio_track_op("config", audio_track=1, gain_db=-4.0, pan=-0.3, muted=False, solo=False)
        assert cfg["ok"] and cfg["track"]["gain_db"] == -4.0

        off = ctrl.audio_track_op("set_offset", offset_ms=-35.0, latency_ms=15.0)
        assert off["ok"] and off["audio_offset_ms"] == -35.0 and off["audio_latency_ms"] == 15.0

        cadd = ctrl.audio_track_op("clip_add", audio_track=1, path=extra_wav, start_meas=2, offset_ms=5.0)
        assert cadd["ok"] and cadd["clip_idx"] == 1

        cedit = ctrl.audio_track_op(
            "clip_edit", audio_track=1, clip_idx=1, start_meas=2,
            trim_in_sec=0.05, trim_out_sec=0.25, fade_in_sec=0.01, gain_db=-2.0,
        )
        assert cedit["ok"] and cedit["track"]["clips"][1]["trim_out_sec"] == 0.25

        cedit_clr = ctrl.audio_track_op("clip_edit", audio_track=1, clip_idx=1, start_meas=2, clear_trim_out=True)
        assert cedit_clr["ok"] and cedit_clr["track"]["clips"][1]["trim_out_sec"] is None

        crem = ctrl.audio_track_op("clip_remove", audio_track=1, clip_idx=1)
        assert crem["ok"] and len(crem["track"]["clips"]) == 1

        rem = ctrl.audio_track_op("remove", audio_track=2)
        assert rem["ok"] and rem["audio_track_count"] == 1

        # Undo remove -> 2 tracks restored
        assert ctrl.song_history("undo")["ok"]
        assert ctrl.song_info()["audio_track_count"] == 2

        clr = ctrl.audio_track_op("clear")
        assert clr["ok"] and clr["cleared"] == 2
        assert ctrl.song_info()["audio_track_count"] == 0

        # MCP stdio roundtrip
        async def _run_stdio():
            params = StdioServerParameters(
                command=os.path.join(ROOT, ".venv", "bin", "python"),
                args=[os.path.join(ROOT, "scripts", "rcm98_mcp.py"), "--audio", "null"],
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {t.name for t in (await session.list_tools()).tools}
                    assert "audio_track_op" in tools and "audio_render" in tools
                    assert len(tools) == 22, f"expected 22 tools, got {len(tools)}: {sorted(tools)}"
                    r1 = await session.call_tool("audio_track_op", {"op": "import_dir", "path": stems_dir})
                    d1 = json.loads(r1.content[0].text)
                    assert d1["ok"] and d1["count"] == 2, d1
                    out_wav = os.path.join(tmp, "mcp_mix.wav")
                    r2 = await session.call_tool(
                        "audio_render",
                        {"path": out_wav, "include_audio": True, "tail_sec": 0.0},
                    )
                    d2 = json.loads(r2.content[0].text)
                    assert d2["ok"] and d2["audio_tracks_mixed"] == 2, d2

        asyncio.run(_run_stdio())
    print("[PASS] controller audio_track_op & MCP stdio roundtrip (22 tools)")


def main():
    test_model_solo_and_undo()
    test_sidecar_roundtrip()
    test_offline_mixdown_and_stems()
    test_controller_and_mcp_stdio()
    print("ALL PHASE A1 AUDIO TRACK TESTS PASSED")


if __name__ == "__main__":
    main()

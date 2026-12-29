#!/usr/bin/env python3
"""Synth Plugin System verification suite:
  1) Built-in FluidSynth plugin #1 discovery & real offline render
     (fluidr3 vs generaluser_gs)
  2) Custom third-party subprocess plugins via RCM98_PLUGIN_DIRS:
     - stdio_midi + offline plugin (probe, render, realtime MIDI/SysEx, latency_ms, clean exit)
     - offline-only plugin (silent realtime fallback + warning, working offline render)
     - crashing plugin (isolated SynthPluginError / MCP _err)
  3) Capability warnings & GS auto-translation on GRAD94.RCP
  4) Per-song sidecar persistence, Undo/Redo, pure-MIDI no sidecar, MCP player_config/audio_render
  5) 80x25 TUI E2E (F9 Synth Picker -> GeneralUser GS -> OUT:GenUserGS -> F7->0 null -> quit)

Run: .venv/bin/python tests/check_synth_plugin.py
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
import sys
import tempfile
import termios
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import mido  # noqa: E402
import pyte  # noqa: E402

from rcm98 import (  # noqa: E402
    controller,
    format_project,
    format_rcp,
    format_rcp_export,
    model,
    player as player_mod,
    render,
    synth_plugin,
)

GRAD94_RCP = os.path.join(ROOT, "tests", "refs_corpus2", "GRAD94.RCP")


def _make_short_song() -> model.Song:
    song = model.new_song(title="SYNTH TEST", tracks=2, time_base=480, tempo=120.0)
    t0 = song.tracks[0]
    t0.midi_ch = 0
    t0.memo = b"Piano"
    t0.measures = [[
        (model.PROGRAM, 0, 0, 0),
        (60, 480, 420, 100),
        (64, 480, 420, 100),
        (67, 480, 420, 100),
        (72, 480, 420, 100),
    ]]
    model.rebuild_extracted(t0)
    return song


def _wav_peak(path: str) -> float:
    with wave.open(path, "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    s = array.array("h")
    s.frombytes(raw)
    return max((abs(v) for v in s), default=0) / 32767.0


def _write_dummy_plugins(base_dir: str, log_path: str) -> None:
    # 1) stdio_midi + offline plugin with 35ms latency
    d1 = os.path.join(base_dir, "mock_stdio")
    os.makedirs(d1, exist_ok=True)
    with open(os.path.join(d1, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "schema_version": 1,
            "id": "mock_stdio",
            "name": "Mock Stdio Synth",
            "executable": "runner.py",
            "runtime": "python",
            "capabilities": {
                "realtime": True,
                "offline": True,
                "gm": True,
                "gs": True,
                "mt32": False,
                "latency_ms": 35.0,
            },
        }, fh)
    with open(os.path.join(d1, "runner.py"), "w", encoding="utf-8") as fh:
        fh.write(f'''#!/usr/bin/env python3
import array, json, math, sys, wave, argparse
LOG = {log_path!r}
def emit(d):
    sys.stdout.write(json.dumps(d) + "\\n"); sys.stdout.flush()
ap = argparse.ArgumentParser()
sub = ap.add_subparsers(dest="cmd", required=True)
p = sub.add_parser("probe"); p.add_argument("--preset"); p.add_argument("--config")
r = sub.add_parser("render"); r.add_argument("--mid", required=True); r.add_argument("--out", required=True); r.add_argument("--sr", type=int, default=44100); r.add_argument("--gain", type=float, default=0.6); r.add_argument("--preset"); r.add_argument("--config")
rt = sub.add_parser("realtime"); rt.add_argument("--preset"); rt.add_argument("--config"); rt.add_argument("--gain", type=float, default=0.6)
a = ap.parse_args()
if a.cmd == "probe":
    emit({{"ok": True, "available": True, "reason": "", "capabilities": {{"latency_ms": 35.0}}}})
elif a.cmd == "render":
    n = int(a.sr * 0.25)
    buf = array.array("h")
    for i in range(n):
        v = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / a.sr))
        buf.append(v); buf.append(v)
    with wave.open(a.out, "wb") as wf:
        wf.setnchannels(2); wf.setsampwidth(2); wf.setframerate(a.sr); wf.writeframes(buf.tobytes())
    emit({{"ok": True, "wav": a.out, "sample_rate": a.sr, "soundfont": "mock://stdio"}})
elif a.cmd == "realtime":
    emit({{"ok": True, "mode": "stdio_midi", "latency_ms": 35.0}})
    with open(LOG, "a", encoding="utf-8") as lf:
        for line in sys.stdin:
            s = line.strip()
            if not s: continue
            msg = json.loads(s)
            if msg.get("cmd") == "quit":
                lf.write("QUIT\\n"); lf.flush(); break
            lf.write(json.dumps(msg) + "\\n"); lf.flush()
''')

    # 2) Offline-only plugin (e.g. Suno MCP style)
    d2 = os.path.join(base_dir, "mock_offline")
    os.makedirs(d2, exist_ok=True)
    with open(os.path.join(d2, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "schema_version": 1,
            "id": "mock_offline",
            "name": "Mock Offline Only",
            "executable": "runner.py",
            "runtime": "python",
            "capabilities": {
                "realtime": False,
                "offline": True,
                "gm": True,
                "gs": False,
                "mt32": False,
                "latency_ms": 0.0,
            },
        }, fh)
    with open(os.path.join(d2, "runner.py"), "w", encoding="utf-8") as fh:
        fh.write('''#!/usr/bin/env python3
import array, json, math, sys, wave, argparse
def emit(d):
    sys.stdout.write(json.dumps(d) + "\\n"); sys.stdout.flush()
ap = argparse.ArgumentParser()
sub = ap.add_subparsers(dest="cmd", required=True)
p = sub.add_parser("probe"); p.add_argument("--preset"); p.add_argument("--config")
r = sub.add_parser("render"); r.add_argument("--mid", required=True); r.add_argument("--out", required=True); r.add_argument("--sr", type=int, default=44100); r.add_argument("--gain", type=float, default=0.6); r.add_argument("--preset"); r.add_argument("--config")
a = ap.parse_args()
if a.cmd == "probe":
    emit({"ok": True, "available": True})
elif a.cmd == "render":
    n = int(a.sr * 0.2)
    buf = array.array("h")
    for i in range(n):
        v = int(8000 * math.sin(2.0 * math.pi * 880.0 * i / a.sr))
        buf.append(v); buf.append(v)
    with wave.open(a.out, "wb") as wf:
        wf.setnchannels(2); wf.setsampwidth(2); wf.setframerate(a.sr); wf.writeframes(buf.tobytes())
    emit({"ok": True, "wav": a.out, "sample_rate": a.sr, "soundfont": "mock://offline"})
''')

    # 3) Crashing plugin
    d3 = os.path.join(base_dir, "mock_crash")
    os.makedirs(d3, exist_ok=True)
    with open(os.path.join(d3, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "schema_version": 1,
            "id": "mock_crash",
            "name": "Mock Crash Synth",
            "executable": "runner.py",
            "runtime": "python",
            "capabilities": {"realtime": True, "offline": True},
        }, fh)
    with open(os.path.join(d3, "runner.py"), "w", encoding="utf-8") as fh:
        fh.write('import sys; sys.stderr.write("boom\\n"); sys.exit(42)\n')


def check_1_fluidsynth_discovery_and_render(tmp: str) -> None:
    sm = synth_plugin.SynthManager()
    assert "fluidsynth" in sm.registry, list(sm.registry)
    fs = sm.registry["fluidsynth"]
    p_r3 = fs.get_preset("fluidr3")
    p_gs = fs.get_preset("generaluser_gs")
    has_r3 = p_r3 is not None and p_r3.available and not p_r3.capabilities.gs
    has_gs = p_gs is not None and p_gs.available and p_gs.capabilities.gs
    if not has_r3 or not has_gs:
        print(f"[SKIP] 1) FluidSynth A/B preset check (fluidr3={has_r3}, generaluser_gs={has_gs})")
        return

    song = _make_short_song()
    w1 = os.path.join(tmp, "out_fluidr3.wav")
    w2 = os.path.join(tmp, "out_genuser.wav")
    r1 = render.render_audio(song, w1, synth_plugin="fluidsynth", synth_preset="fluidr3", tail_sec=0.3, overwrite=True)
    r2 = render.render_audio(song, w2, synth_plugin="fluidsynth", synth_preset="generaluser_gs", tail_sec=0.3, overwrite=True)
    assert "FluidR3_GM.sf2" in r1["soundfont"], r1
    assert "GeneralUser-GS.sf2" in r2["soundfont"], r2
    assert r1["synth"]["preset"] == "fluidr3"
    assert r2["synth"]["preset"] == "generaluser_gs"
    assert _wav_peak(w1) > 0.05 and _wav_peak(w2) > 0.05
    print(f"[PASS] 1) FluidSynth plugin #1 discovery & render (FluidR3 peak={_wav_peak(w1):.2f}, GenUserGS peak={_wav_peak(w2):.2f})")

    # 1b) Live realtime switch FluidR3 -> GeneralUser GS stays alive (audio_return or ALSA port)
    sm_live = synth_plugin.SynthManager()
    b_r3, _info = sm_live.start_realtime("fluidsynth", "fluidr3", null_mode=False)
    pl_live = player_mod.Player(song, b_r3, synth_manager=sm_live)
    port_name = None
    try:
        sw_gs = pl_live.switch_synth("fluidsynth", "generaluser_gs", null_mode=False, save_to_song=False)
        assert sw_gs["synth"]["preset"] == "generaluser_gs", sw_gs
        assert isinstance(pl_live.backend, (synth_plugin.AudioReturnSynthBackend, synth_plugin.SubprocessSynthBackend))
        time.sleep(0.3)
        assert pl_live.backend._proc is not None and pl_live.backend._proc.poll() is None, "GenUserGS fluidsynth exited after switch"
        if isinstance(pl_live.backend, synth_plugin.AudioReturnSynthBackend):
            ret = pl_live.backend.send_events_and_render(512, [(0, 0, bytes([0x90, 60, 90]))])
            assert 0 in ret and float(max(abs(ret[0].ravel()))) > 1e-3, "GenUserGS audio_return silent"
            pl_live.backend.send_events_and_render(64, [(0, 0, bytes([0x80, 60, 64]))])
        else:
            port_name = pl_live.backend._mido_port.name
            assert port_name in mido.get_output_names(), f"port {port_name!r} disappeared: {mido.get_output_names()}"
            pl_live.backend.send(mido.Message("note_on", channel=0, note=60, velocity=90))
            pl_live.backend.send(mido.Message("note_off", channel=0, note=60, velocity=64))
    finally:
        pl_live.close()
    time.sleep(0.2)
    if port_name is not None:
        assert port_name not in mido.get_output_names(), f"port {port_name!r} leaked after close"
    print("[PASS] 1b) Live switch FluidR3 -> GenUserGS keeps subprocess alive & clean close")


def check_2_custom_subprocess_plugins(tmp: str) -> None:
    pdir = os.path.join(tmp, "custom_plugins")
    log_path = os.path.join(tmp, "stdio_midi.log")
    _write_dummy_plugins(pdir, log_path)
    old_env = os.environ.get("RCM98_PLUGIN_DIRS")
    os.environ["RCM98_PLUGIN_DIRS"] = pdir
    try:
        sm = synth_plugin.SynthManager()
        assert {"mock_stdio", "mock_offline", "mock_crash"}.issubset(sm.registry.keys()), list(sm.registry)

        # stdio_midi realtime + latency_ms propagation + clean exit
        song = _make_short_song()
        pl = player_mod.Player(song, player_mod.NullBackend(), synth_manager=sm)
        sw = pl.switch_synth("mock_stdio", save_to_song=False)
        assert isinstance(pl.backend, synth_plugin.SubprocessSynthBackend)
        assert pl.backend.mode == "stdio_midi"
        assert pl.audio_engine._plugin_latency_ms == 35.0
        expected_lat_f = int(round(35.0 * pl.audio_engine.sample_rate / 1000.0))
        assert pl.audio_engine._latency_frames() == expected_lat_f
        pl.backend.send(mido.Message("note_on", channel=0, note=60, velocity=100))
        pl.backend.send(mido.Message("note_off", channel=0, note=60, velocity=64))
        pl.backend.send_sysex(b"\xF0\x7E\x7F\x09\x01\xF7")
        pl.close()

        with open(log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        assert len(lines) >= 4 and lines[-1] == "QUIT", lines
        assert json.loads(lines[0]) == {"cmd": "midi", "bytes": [144, 60, 100]}
        assert json.loads(lines[1]) == {"cmd": "midi", "bytes": [128, 60, 64]}
        assert json.loads(lines[2]) == {"cmd": "sysex", "bytes": [240, 126, 127, 9, 1, 247]}

        # Offline render via custom stdio plugin
        w_std = os.path.join(tmp, "mock_stdio.wav")
        rs = render.render_audio(song, w_std, synth_plugin="mock_stdio", tail_sec=0.0, overwrite=True)
        assert rs["synth"]["plugin"] == "mock_stdio" and _wav_peak(w_std) > 0.1

        # Offline-only plugin: realtime returns NullBackend + warning; render succeeds
        pl2 = player_mod.Player(song, player_mod.NullBackend(), synth_manager=synth_plugin.SynthManager())
        sw_off = pl2.switch_synth("mock_offline", save_to_song=False)
        assert isinstance(pl2.backend, player_mod.NullBackend)
        assert any("offline" in w.lower() or "realtime" in w.lower() for w in sw_off["warnings"]), sw_off
        pl2.close()

        w_off = os.path.join(tmp, "mock_offline.wav")
        ro = render.render_audio(song, w_off, synth_plugin="mock_offline", tail_sec=0.0, overwrite=True)
        assert ro["synth"]["plugin"] == "mock_offline" and _wav_peak(w_off) > 0.1

        # Crashing plugin isolated cleanly via SynthPluginError / MCP _err
        ctrl = controller.SessionController(song=song, audio_mode="auto")
        err_res = ctrl.player_config(synth_plugin="mock_crash")
        assert err_res["ok"] is False and "mock_crash" in err_res["error"], err_res
        ctrl.close()
        print("[PASS] 2) Custom subprocess plugins (stdio_midi, latency=35ms, offline-only, crash isolation)")
    finally:
        if old_env is None:
            os.environ.pop("RCM98_PLUGIN_DIRS", None)
        else:
            os.environ["RCM98_PLUGIN_DIRS"] = old_env


def check_3_gs_warnings_and_persistence(tmp: str) -> None:
    import _fixtures  # noqa: E402

    has_gs = _fixtures.has_sf_preset("generaluser_gs")
    has_r3 = _fixtures.has_sf_preset("fluidr3")
    gs_src = GRAD94_RCP if os.path.isfile(GRAD94_RCP) else _fixtures.make_synthetic_gs_song(tmp, stem="SP_GS")[0]
    if has_r3 and has_gs:
        gs_song = format_rcp.load_file(gs_src)
        ctrl_gs = controller.SessionController(song=gs_song, audio_mode="null")
        r_r3 = ctrl_gs.player_config(synth_plugin="fluidsynth", synth_preset="fluidr3", save_to_song=False)
        assert r_r3["ok"] and r_r3["gm_translate"] is True
        assert any("GS" in w for w in r_r3.get("warnings", [])), r_r3

        r_gu = ctrl_gs.player_config(synth_plugin="fluidsynth", synth_preset="generaluser_gs", save_to_song=False)
        assert r_gu["ok"] and r_gu["gm_translate"] is False
        assert not any("GS song on non-GS" in w for w in r_gu.get("warnings", [])), r_gu
        ctrl_gs.close()

    # Pure MIDI default creates NO sidecar
    pure = _make_short_song()
    pure_g36 = os.path.join(tmp, "pure_default.g36")
    format_rcp_export.export_g36(pure, pure_g36)
    assert not os.path.exists(format_project.sidecar_path(pure_g36))

    # MCP switch -> sidecar save -> reload -> auto-restore & render uses saved preset
    ctrl = controller.SessionController(song=_make_short_song(), audio_mode="null")
    cat = ctrl.player_config(list_synths=True)
    assert cat["ok"] and any(s["id"] == "fluidsynth" for s in cat["available_synths"])

    sw = ctrl.player_config(synth_plugin="fluidsynth", synth_preset="generaluser_gs", save_to_song=True)
    assert sw["ok"] and sw["synth"]["preset"] == "generaluser_gs"
    assert ctrl.song.sidecar_extras["synth"] == {"plugin": "fluidsynth", "preset": "generaluser_gs"}

    # Undo/Redo on synth selection
    assert ctrl.song_history("undo")["ok"]
    assert "synth" not in ctrl.song.sidecar_extras
    assert ctrl.song_history("redo")["ok"]
    assert ctrl.song.sidecar_extras["synth"]["preset"] == "generaluser_gs"

    saved_g36 = os.path.join(tmp, "with_synth.g36")
    assert ctrl.song_save(saved_g36, overwrite=True)["ok"]
    sc_path = format_project.sidecar_path(saved_g36)
    assert os.path.isfile(sc_path)
    with open(sc_path, "r", encoding="utf-8") as fh:
        raw_sc = json.load(fh)
    assert raw_sc["synth"] == {"plugin": "fluidsynth", "preset": "generaluser_gs"}

    # Reload into fresh controller -> auto-syncs preset & renders with GeneralUser GS
    if not has_gs:
        ctrl.close()
        print("[PASS] 3) sidecar persistence & Undo/Redo (generaluser_gs render skipped; sf2 absent)")
        return
    ctrl2 = controller.SessionController(audio_mode="null")
    assert ctrl2.song_load(saved_g36)["ok"]
    assert ctrl2.player.synth_manager.active_preset_id == "generaluser_gs"
    out_wav = os.path.join(tmp, "auto_reloaded.wav")
    rr = ctrl2.audio_render(out_wav, tail_sec=0.2, overwrite=True)
    assert rr["ok"] and "GeneralUser-GS.sf2" in rr["soundfont"], rr
    ctrl.close()
    ctrl2.close()
    print("[PASS] 3) GS capability warnings/auto-map, sidecar persistence, Undo/Redo & auto-render")


def check_4_tui_e2e(tmp: str) -> None:
    import _fixtures  # noqa: E402

    if not _fixtures.has_sf_preset("generaluser_gs"):
        print("[SKIP] 4) TUI F9 GenUserGS switch (GeneralUser GS sf2 not installed)")
        return
    g36_path = os.path.join(tmp, "synth_tui.g36")
    format_rcp_export.export_g36(_make_short_song(), g36_path)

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

    wait(1.5)
    # Open Synth Picker with F9 (\x1b[20~)
    send(b"\x1b[20~", 0.4)
    disp_pk = "\n".join(screen.display)
    assert "SYNTH PLUGINS" in disp_pk and "FluidR3 GM" in disp_pk and "GeneralUser GS" in disp_pk, (
        f"synth picker missing:\n{disp_pk}"
    )

    # Select GeneralUser GS (row below FluidR3 GM) and activate
    send(b"\x1b[B", 0.2)
    send(b"\r", 1.2)
    disp_after = "\n".join(screen.display)
    assert "OUT:GenUserGS" in disp_after, f"header did not switch to GenUserGS:\n{disp_after}"

    # Switch to null via F7 -> 0
    send(b"\x1b[18~", 0.2)
    send(b"0", 0.3)
    disp_null = "\n".join(screen.display)
    assert "OUT:null" in disp_null, f"F7->0 null failed:\n{disp_null}"

    # Quit cleanly (unsaved prompt -> y)
    send(b"q", 0.25)
    send(b"y", 0.4)

    deadline = time.time() + 3.0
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
    print("[PASS] 4) 80x25 TUI E2E (F9 Synth Picker -> OUT:GenUserGS -> F7->0 OUT:null -> quit)")


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        check_1_fluidsynth_discovery_and_render(tmp)
        check_2_custom_subprocess_plugins(tmp)
        check_3_gs_warnings_and_persistence(tmp)
        check_4_tui_e2e(tmp)
    print("ALL SYNTH PLUGIN CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())

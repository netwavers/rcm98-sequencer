#!/usr/bin/env python3
"""Phase 2 (fractional BPM / float tempo) & sidecar reservation checks:
  - 117.5 BPM timing accuracy (242.8s song drift < 1ms vs old 1.03s)
  - Relative TEMPO event preserves fractional BPM (no math.trunc)
  - SMF export -> reload preserves fractional BPM (< 0.001 BPM)
  - G36 + sidecar roundtrip preserves 117.5; pure int 120.0 writes no sidecar
  - Sidecar unknown/reserved key ("synth") preserved transparently across save/load
  - set_song_tempo() updates smf_tempo_events after SMF load
  - AudioEngine.set_plugin_latency_ms() adds cleanly to audio_latency_ms
  - MCP song_new / song_config float tempo
  - 80x25 TUI E2E: H -> 2 -> 117.5 -> TEMPO:117.5 -> F6 Save As default .g36 -> reload

Run: .venv/bin/python tests/check_float_tempo.py
"""

import fcntl
import json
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

from rcm98 import (  # noqa: E402
    audio_engine,
    controller,
    format_project,
    format_rcp,
    format_rcp_export,
    format_smf,
    format_smf_export,
    model,
)
from rcm98.player import NullBackend, Player  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)


def check_float_math_and_relative_tempo():
    assert model.format_tempo(120.0) == "120"
    assert model.format_tempo(117.5) == "117.5"
    assert model.format_tempo(127.75) == "127.75"
    assert model.format_tempo(117.125) == "117.125"

    song = model.new_song(title="NOEL", tempo=117.5)
    song.tracks[0].measures = [
        [(model.TEMPO, 0, 64, 0), (60, 480, 440, 100), (model.TEMPO, 0, 32, 0), (64, 480, 440, 100)]
    ]
    model.rebuild_extracted(song.tracks[0])
    pl = Player(song, NullBackend())
    # 475 beats at 117.5 BPM = 242.55319s (at 118 BPM = 241.52542s -> 1.03s drift)
    song_plain = model.new_song(tempo=117.5)
    pl_plain = Player(song_plain, NullBackend())
    sec = pl_plain.tick_to_seconds(475 * 480)
    assert abs(sec - (475 * 60.0 / 117.5)) < 1e-4, sec

    # Relative TEMPO events keep fractional BPM
    tmap = dict(pl.expanded.tempo_events)
    bpm_0 = 60_000_000.0 / tmap[0]
    bpm_480 = 60_000_000.0 / tmap[480]
    assert abs(bpm_0 - 117.5) < 1e-6, bpm_0
    assert abs(bpm_480 - 58.75) < 1e-6, bpm_480
    print("[PASS] float BPM timing (117.5) & fractional relative TEMPO events")


def check_smf_and_g36_sidecar_roundtrip(tmp):
    # Pure integer tempo: no sidecar created
    s_int = model.new_song(title="INT ONLY", tempo=120.0)
    s_int.tracks[0].measures = [[(60, 480, 440, 100)]]
    model.rebuild_extracted(s_int.tracks[0])
    g_int = os.path.join(tmp, "int_only.g36")
    res_int = format_rcp_export.export_g36(s_int, g_int)
    assert "sidecar" not in res_int
    assert not os.path.exists(format_project.sidecar_path(g_int))

    # Fractional tempo: sidecar auto-saved & restored, G36 header rounded (118)
    s_frac = model.new_song(title="NOEL TEST", tempo=117.5)
    s_frac.tracks[0].measures = [[(60, 480, 440, 100), (64, 480, 440, 100)]]
    model.rebuild_extracted(s_frac.tracks[0])
    # Reserved synth plugin key must roundtrip untouched
    s_frac.sidecar_extras["synth"] = {"plugin": "fluidsynth", "preset": "FluidR3_GM"}

    g_frac = os.path.join(tmp, "noel.g36")
    res_g = format_rcp_export.export_g36(s_frac, g_frac)
    assert res_g.get("sidecar") and os.path.isfile(res_g["sidecar"])
    with open(res_g["sidecar"], "r", encoding="utf-8") as fh:
        raw_sc = json.load(fh)
    assert raw_sc["version"] == 2
    assert raw_sc["time_base"] == 480
    assert raw_sc["tempo"] == 117.5
    assert raw_sc["synth"] == {"plugin": "fluidsynth", "preset": "FluidR3_GM"}

    re_g = format_rcp.load_file(g_frac)
    assert re_g.tempo == 117.5, re_g.tempo
    assert re_g.sidecar_extras.get("synth") == {"plugin": "fluidsynth", "preset": "FluidR3_GM"}

    # SMF export/reload preserves fractional BPM via us/beat even without sidecar
    mid_path = os.path.join(tmp, "noel.mid")
    format_smf_export.export_smf(s_frac, mid_path)
    os.unlink(format_project.sidecar_path(mid_path))  # force pure SMF tempo read
    re_m = format_smf.load_file(mid_path)
    assert abs(re_m.tempo - 117.5) < 0.001, re_m.tempo

    # Updating tempo after SMF load must update smf_tempo_events too
    model.set_song_tempo(re_m, 123.4)
    exp_m = model.expand_song(re_m)
    assert abs((60_000_000.0 / exp_m.tempo_events[0][1]) - 123.4) < 0.001
    print("[PASS] SMF/G36/sidecar float BPM roundtrip, int no-sidecar & synth reservation")


def check_plugin_latency_hook_and_mcp():
    song = model.new_song(tempo=117.5)
    song.audio_latency_ms = 10.0
    eng = audio_engine.AudioEngine(song, null_output=True)
    eng.set_plugin_latency_ms(25.0)
    expected = int(round(35.0 * eng.sample_rate / 1000.0))
    assert eng._latency_frames() == expected
    eng.close()

    ctrl = controller.SessionController(audio_mode="null")
    r_new = ctrl.song_new(title="FRAC_MCP", tempo=117.5)
    assert r_new["ok"] and r_new["info"]["tempo"] == 117.5
    assert r_new["info"]["time_base"] == 480
    r_bad_tb = ctrl.song_new(title="BAD_TB", time_base=48)
    assert not r_bad_tb["ok"]
    r_cfg = ctrl.song_config(tempo=128.25)
    assert r_cfg["ok"] and r_cfg["tempo"] == 128.25
    assert ctrl.song_history("undo")["ok"]
    assert ctrl.song.tempo == 117.5
    ctrl.close()
    print("[PASS] AudioEngine plugin latency hook & MCP float tempo / TB480 validation")


def check_tui_e2e(tmp):
    out_g36 = os.path.join(tmp, "tui_noel.g36")
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.chdir(PROJECT)
        exe = os.path.join(PROJECT, ".venv/bin/python")
        os.execv(exe, [exe, "main.py"])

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
    disp = "\n".join(screen.display)
    assert "TB:480" in disp, f"TB:480 not shown:\n{disp}"

    # Set fractional tempo 117.5 via H -> 2
    send(b"h")
    send(b"2")
    send(b"\x7f" * 8 + b"117.5\r", 0.3)
    disp = "\n".join(screen.display)
    assert "TEMPO:117.5" in disp, f"TEMPO:117.5 not shown:\n{disp}"

    # Open Save As (F6) and verify default extension is .g36
    send(b"\x1b[17~", 0.2)
    disp_fb = "\n".join(screen.display)
    assert ".g36" in disp_fb, f"Save As default should be .g36:\n{disp_fb}"
    send(b"\x7f" * 120 + out_g36.encode("utf-8") + b"\r", 0.3)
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

    reloaded = format_rcp.load_file(out_g36)
    assert reloaded.time_base == 480 and reloaded.tempo == 117.5, (reloaded.time_base, reloaded.tempo)
    print("[PASS] 80x25 TUI E2E (TB:480, TEMPO:117.5, F6 default .g36 save & reload)")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_float_math_and_relative_tempo()
        check_smf_and_g36_sidecar_roundtrip(tmp)
        check_plugin_latency_hook_and_mcp()
        check_tui_e2e(tmp)
    print("FLOAT TEMPO CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

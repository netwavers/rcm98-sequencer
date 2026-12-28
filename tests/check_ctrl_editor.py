#!/usr/bin/env python3
"""Comprehensive verification suite for GSD / CM6 Control-File Editor & Bake-to-Track.

Tests:
  1) Corpus lossless binary round-trip + GRAD95.GSD (2670B) rescue
  2) Init templates & full GSD/CM6 parameter accessors (basic, detail, sys/fx, drum, mem, PCM)
  3) Song sync + mixer timeline propagation + Undo/Redo
  4) Bake-to-Track minimal DT1 SysEx (valid Roland checksums, st=0 ΣST invariant) + G36 round-trip
  5) SessionController MCP ctrl_file_op tool suite
  6) 80x25 TUI PTY E2E with pyte (GSD tabs 1..4, edit, InstPicker, CM6 tabs 1..5, Bake + Undo, quit)
"""

from __future__ import annotations

import glob
import os
import pty
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import fcntl

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rcm98 import (  # noqa: E402
    format_ctrl,
    format_rcp,
    format_rcp_export,
    mixer as mixer_mod,
    model,
    player as player_mod,
)
from rcm98.controller import SessionController  # noqa: E402

CORPUS = os.path.join(ROOT, "tests", "refs_corpus2")


def _verify_roland_checksum(sx: bytes) -> bool:
    if len(sx) < 10 or sx[0] != 0xF0 or sx[-1] != 0xF7 or sx[1] != 0x41:
        return False
    body = sx[5:-2]
    expected = (128 - (sum(body) % 128)) % 128
    return sx[-2] == expected


def test_1_corpus_roundtrip_and_grad95():
    gsd_files = sorted(glob.glob(os.path.join(CORPUS, "*.GSD")))
    cm6_files = sorted(glob.glob(os.path.join(CORPUS, "*.CM6")))
    assert gsd_files and cm6_files, "corpus GSD/CM6 fixtures missing"

    for path in gsd_files:
        orig = open(path, "rb").read()
        assert format_ctrl.is_valid_gsd(orig), f"should validate {os.path.basename(path)}"
        song = model.new_song()
        res = format_ctrl.load_ctrl_file(song, path)
        assert res["kind"] == "GSD"
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, os.path.basename(path))
            format_ctrl.save_ctrl_file(song, "GSD", out)
            saved = open(out, "rb").read()
        assert saved == orig, f"non-lossless GSD round-trip: {os.path.basename(path)}"

    # Specifically verify GRAD95.GSD (2670B) is rescued via load_file too.
    g95_rcp = os.path.join(CORPUS, "GRAD95.RCP")
    s95 = format_rcp.load_file(g95_rcp)
    assert "GSD" in s95.ctrl_raw, "GRAD95.GSD (2670B) should be loaded into ctrl_raw"
    assert len(s95.ctrl_raw["GSD"]) == 2670
    assert s95.gsd_part_params, "GRAD95.GSD should populate gsd_part_params"

    # Non-destructive single-byte edit check on GSD
    orig_g94 = open(os.path.join(CORPUS, "GRAD94.GSD"), "rb").read()
    buf = bytearray(orig_g94)
    changed = format_ctrl.gsd_set_part(buf, 0, volume=77)
    assert changed == ["volume"]
    diffs = [i for i in range(len(orig_g94)) if buf[i] != orig_g94[i]]
    assert diffs == [0x0036 + 0x19], f"unexpected GSD byte diffs: {diffs}"

    for path in cm6_files:
        orig = open(path, "rb").read()
        assert format_ctrl.detect_cm6_kind(orig) == "CM6"
        song = model.new_song()
        res = format_ctrl.load_ctrl_file(song, path)
        assert res["kind"] == "CM6"
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, os.path.basename(path))
            format_ctrl.save_ctrl_file(song, "CM6", out)
            saved = open(out, "rb").read()
        assert saved == orig, f"non-lossless CM6 round-trip: {os.path.basename(path)}"

    # Non-destructive edit check on CM6 (timbre partials untouched)
    orig_palm = open(os.path.join(CORPUS, "PALM.CM6"), "rb").read()
    cbuf = bytearray(orig_palm)
    cchg = format_ctrl.cm6_set_part(cbuf, 0, level=55)
    assert cchg == ["level"]
    cdiffs = [i for i in range(len(orig_palm)) if cbuf[i] != orig_palm[i]]
    assert cdiffs == [0x00A0 + 8], f"unexpected CM6 byte diffs: {cdiffs}"

    print(f"[PASS] 1) Corpus lossless round-trip ({len(gsd_files)} GSD incl. 2670B GRAD95, {len(cm6_files)} CM6)")


def test_2_templates_and_accessors():
    # GSD Init template
    gbuf = format_ctrl.new_gsd_bytes()
    assert len(gbuf) == format_ctrl.GSD_SIZE
    assert format_ctrl.is_valid_gsd(gbuf)
    assert format_rcp.convert_gsd_to_sysex(bytes(gbuf))
    assert format_rcp.parse_gsd_part_params(bytes(gbuf))
    assert format_ctrl.gsd_voice_reserve_total(gbuf) == 24

    format_ctrl.gsd_set_system(gbuf, master_vol=110, master_key=-2, rev_macro=5, cho_level=80)
    gsys = format_ctrl.gsd_get_system(gbuf)
    assert gsys["master_vol"] == 110 and gsys["master_key"] == -2
    assert gsys["rev_macro"] == 5 and gsys["cho_level"] == 80

    format_ctrl.gsd_set_part(gbuf, 1, bank_msb=8, program=35, volume=92, pan=50,
                             reverb=60, chorus=20, bend=12, tvf_cutoff=-10, voice_reserve=4)
    gp = format_ctrl.gsd_get_part(gbuf, 1)
    assert gp["bank_msb"] == 8 and gp["program"] == 35 and gp["volume"] == 92
    assert gp["pan"] == 50 and gp["reverb"] == 60 and gp["chorus"] == 20
    assert gp["bend"] == 12 and gp["tvf_cutoff"] == -10 and gp["voice_reserve"] == 4

    format_ctrl.gsd_set_drum(gbuf, 1, 36, level=120, pan=70, reverb=30, chorus=5)
    gd = format_ctrl.gsd_get_drum(gbuf, 1, 36)
    assert gd["level"] == 120 and gd["pan"] == 70 and gd["reverb"] == 30 and gd["chorus"] == 5

    # DT1 checksum sanity
    for sx in (
        format_ctrl.gsd_dt1_for_system(gbuf, "rev_macro"),
        format_ctrl.gsd_dt1_for_part(gbuf, 1, "volume"),
        format_ctrl.gsd_dt1_for_part(gbuf, 9, "bend"),
        format_ctrl.gsd_dt1_for_drum(gbuf, 1, 36, "reverb"),
    ):
        assert sx is not None and _verify_roland_checksum(sx), f"bad GS DT1 checksum: {sx!r}"

    # CM6 Init template
    cbuf = format_ctrl.new_cm6_bytes()
    assert len(cbuf) == format_ctrl.CM6_SIZE
    assert format_ctrl.detect_cm6_kind(cbuf) == "CM6"
    assert format_rcp.convert_cm6_to_sysex(bytes(cbuf), "CM6")
    assert format_rcp.parse_cm6_part_params(bytes(cbuf), "CM6")
    assert format_ctrl.cm6_partial_reserve_total(cbuf) == 32

    format_ctrl.cm6_set_system(cbuf, comment="TEST CM6", rev_mode=2, rev_time=6, master_vol=90)
    csys = format_ctrl.cm6_get_system(cbuf)
    assert csys["comment"] == "TEST CM6" and csys["rev_mode"] == 2
    assert csys["rev_time"] == 6 and csys["master_vol"] == 90

    format_ctrl.cm6_set_part(cbuf, 0, grp=1, num=10, level=88, pan=3, bend=7, reverb_on=0, key_shift=-5)
    cp = format_ctrl.cm6_get_part(cbuf, 0)
    assert cp["grp"] == 1 and cp["num"] == 10 and cp["program"] == 74
    assert cp["level"] == 88 and cp["pan"] == 3 and cp["bend"] == 7
    assert cp["reverb_on"] == 0 and cp["key_shift"] == -5
    assert cbuf[0x97] == 74, "CM6 mirror byte 0x97 should track part 0 program"

    format_ctrl.cm6_set_timbre_name(cbuf, 3, "MyLeadX")
    assert format_ctrl.cm6_get_timbre_name(cbuf, 3) == "MyLeadX   "

    format_ctrl.cm6_set_rhythm(cbuf, 12, timbre=4, level=95, pan=9, reverb_on=0)
    cr = format_ctrl.cm6_get_rhythm(cbuf, 12)
    assert cr["timbre"] == 4 and cr["level"] == 95 and cr["pan"] == 9 and cr["reverb_on"] == 0

    format_ctrl.cm6_set_pcm_part(cbuf, 0, grp=1, num=5, level=82, pan=48, bend=6)
    pcm = format_ctrl.cm6_get_pcm_part(cbuf, 0)
    assert pcm["grp"] == 1 and pcm["num"] == 5 and pcm["level"] == 82
    assert pcm["pan"] == 48 and pcm["bend"] == 6

    for sx in (
        format_ctrl.cm6_dt1_for_system(cbuf),
        format_ctrl.cm6_dt1_for_part(cbuf, 0),
        format_ctrl.cm6_dt1_for_rhythm(cbuf, 12),
    ):
        assert _verify_roland_checksum(sx), f"bad MT-32 DT1 checksum: {sx!r}"

    print("[PASS] 2) Factory Init templates, accessors, and Roland DT1 checksums")


def test_3_song_sync_timeline_and_undo():
    song = format_rcp.load_file(os.path.join(CORPUS, "GRAD94.RCP"))
    undo = model.UndoStack()
    orig_prog = song.gsd_part_params[0]["program"]
    orig_vol = song.gsd_part_params[0]["volume"]

    undo.push(song, "edit GSD P1")
    format_ctrl.gsd_set_part(song.ctrl_raw["GSD"], 0, program=48, volume=73)
    format_ctrl.sync_ctrl_to_song(song)
    assert song.gsd_part_params[0]["program"] == 48
    assert song.gsd_part_params[0]["volume"] == 73

    exp = model.expand_song(song, include_muted=True)
    tl = mixer_mod.compile_midi_timeline(song, exp, sample_rate=44100, gm_translate=True)
    pcs = {(orig_ch, p[1]) for _f, _s, _t, _v, orig_ch, k, p in tl.events if k == "midi" and p[0] == 0xC0}
    cc7s = {(orig_ch, p[2]) for _f, _s, _t, _v, orig_ch, k, p in tl.events if k == "midi" and p[0] == 0xB0 and p[1] == 7}
    assert (0, 48) in pcs, f"expected CH1 program 48 in timeline, got {pcs}"
    assert (0, 73) in cc7s, f"expected CH1 CC7=73 in timeline, got {cc7s}"

    assert undo.undo(song) == "edit GSD P1"
    assert song.gsd_part_params[0]["program"] == orig_prog
    assert song.gsd_part_params[0]["volume"] == orig_vol

    assert undo.redo(song) == "edit GSD P1"
    assert song.gsd_part_params[0]["program"] == 48
    assert song.gsd_part_params[0]["volume"] == 73

    print("[PASS] 3) Song sync, mixer timeline propagation, and Undo/Redo")


def test_4_bake_to_track_and_g36_roundtrip():
    # GSD bake
    song = format_rcp.load_file(os.path.join(CORPUS, "GRAD94.RCP"))
    orig_st = [model.measure_ticks(t.measures[0]) for t in song.tracks if t.measures]
    pre_exp = model.expand_song(song, include_muted=True)
    pre_gs_count = sum(1 for _t, e in pre_exp.events if e[0] == "sysex" and e[1][:4] == b"\xF0\x41\x10\x42")
    undo = model.UndoStack()
    undo.push(song, "bake GSD")

    res = format_ctrl.bake_ctrl_to_song(song, "GSD", include_pc_cc=True, detach_ctrl=True)
    assert res["sysex_count"] >= 2, f"expected GS Reset + DT1 diffs, got {res}"
    assert res["sysex_count"] < 200, f"expected minimal diff DT1 bake, got {res['sysex_count']}"
    assert res["cc_pc_count"] > 0
    assert "GSD" not in song.ctrl_raw and "GSD" not in song.ctrl_names
    assert not song.gsd_part_params

    new_st = [model.measure_ticks(t.measures[0]) for t in song.tracks if t.measures]
    assert new_st == orig_st, "bake must keep measure ΣST invariant!"

    exp = model.expand_song(song, include_muted=True)
    gs_sysexs = [e[1] for _t, e in exp.events if e[0] == "sysex" and e[1][:4] == b"\xF0\x41\x10\x42"]
    assert len(gs_sysexs) == pre_gs_count + res["sysex_count"], (
        f"expected {pre_gs_count + res['sysex_count']} GS SysEx, got {len(gs_sysexs)}"
    )
    for sx in gs_sysexs:
        assert _verify_roland_checksum(sx), f"bad baked GS SysEx checksum: {sx.hex(' ')}"

    # .g36 export -> reload round-trip preserves baked SysEx cleanly
    with tempfile.TemporaryDirectory() as td:
        g36_path = os.path.join(td, "baked.g36")
        format_rcp_export.export_g36(song, g36_path)
        reloaded = format_rcp.load_file(g36_path)
        assert not reloaded.ctrl_names.get("GSD")
        re_exp = model.expand_song(reloaded, include_muted=True)
        re_gs = [e[1] for _t, e in re_exp.events if e[0] == "sysex" and e[1][:4] == b"\xF0\x41\x10\x42"]
        assert len(re_gs) == len(gs_sysexs), f"g36 round-trip SysEx count mismatch: {len(re_gs)} vs {len(gs_sysexs)}"

    # Undo restores original attached GSD
    undo.undo(song)
    assert "GSD" in song.ctrl_raw and "GSD" in song.ctrl_names and song.gsd_part_params

    # CM6 bake
    palm = format_rcp.load_file(os.path.join(CORPUS, "PALM-CM.RCP"))
    palm_orig_st = [model.measure_ticks(t.measures[0]) for t in palm.tracks if t.measures]
    p_pre_exp = model.expand_song(palm, include_muted=True)
    p_pre_mt = sum(1 for _t, e in p_pre_exp.events if e[0] == "sysex" and e[1][:4] == b"\xF0\x41\x10\x16")
    cres = format_ctrl.bake_ctrl_to_song(palm, "CM6", include_pc_cc=True, detach_ctrl=True)
    assert cres["sysex_count"] >= 2
    assert "CM6" not in palm.ctrl_raw and "CM6" not in palm.ctrl_names
    palm_new_st = [model.measure_ticks(t.measures[0]) for t in palm.tracks if t.measures]
    assert palm_new_st == palm_orig_st
    p_exp = model.expand_song(palm, include_muted=True)
    mt_sysexs = [e[1] for _t, e in p_exp.events if e[0] == "sysex" and e[1][:4] == b"\xF0\x41\x10\x16"]
    assert len(mt_sysexs) == p_pre_mt + cres["sysex_count"]
    for sx in mt_sysexs:
        assert _verify_roland_checksum(sx), f"bad baked MT-32 SysEx checksum: {sx.hex(' ')}"

    print(f"[PASS] 4) Bake-to-Track ({res['sysex_count']} GS SysEx + {res['cc_pc_count']} PC/CC, {cres['sysex_count']} MT-32 SysEx, ΣST invariant, G36 round-trip)")


def test_5_mcp_ctrl_file_op():
    ctrl = SessionController(player=player_mod.Player(model.new_song(), player_mod.NullBackend()))
    r = ctrl.ctrl_file_op(op="create", kind="GSD")
    assert r["ok"] and r["size"] == format_ctrl.GSD_SIZE

    r = ctrl.ctrl_file_op(op="set_system", kind="GSD", params={"rev_macro": 6, "master_vol": 105})
    assert r["ok"] and r["system"]["rev_macro"] == 6 and r["system"]["master_vol"] == 105

    r = ctrl.ctrl_file_op(op="set_part", kind="GSD", part=2, params={"program": 33, "volume": 88, "bend": 12})
    assert r["ok"] and r["part"]["program"] == 33 and r["part"]["volume"] == 88 and r["part"]["bend"] == 12

    r = ctrl.ctrl_file_op(op="set_drum", kind="GSD", drum_map=1, note=36, params={"level": 115})
    assert r["ok"] and r["drum"]["level"] == 115

    r = ctrl.ctrl_file_op(op="info", kind="GSD")
    assert r["ok"] and "GSD" in r["kinds"] and r["gsd_parts"][1]["program"] == 33

    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "test.gsd")
        rs = ctrl.ctrl_file_op(op="save", kind="GSD", path=p)
        assert rs["ok"] and os.path.isfile(p)
        r_load = ctrl.ctrl_file_op(op="load", kind="GSD", path=p)
        assert r_load["ok"] and r_load["size"] == format_ctrl.GSD_SIZE

    rb = ctrl.ctrl_file_op(op="bake", kind="GSD", detach_ctrl=True)
    assert rb["ok"] and rb["sysex_count"] >= 2
    assert "GSD" not in ctrl.song.ctrl_raw

    ru = ctrl.song_history(op="undo")
    assert ru["ok"] and "GSD" in ctrl.song.ctrl_raw

    # CM6 create + timbre name edit
    rc = ctrl.ctrl_file_op(op="create", kind="CM6")
    assert rc["ok"] and rc["size"] == format_ctrl.CM6_SIZE
    rn = ctrl.ctrl_file_op(op="set_timbre_name", kind="CM6", part=1, params={"name": "SynthPad1"})
    assert rn["ok"] and rn["name"] == "SynthPad1 "

    print("[PASS] 5) MCP SessionController ctrl_file_op suite")


def test_6_tui_pty_e2e():
    import pyte

    def _run_session(rcp_path: str, kind_key: bytes, tabs: list[bytes], test_bake: bool = False):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env["ESCDELAY"] = "25"
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "main.py"), rcp_path],
            stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True,
        )
        os.close(slave)
        screen = pyte.Screen(80, 25)
        stream = pyte.Stream(screen)

        def drain(sec=0.35):
            end = time.monotonic() + sec
            while time.monotonic() < end:
                rlist, _, _ = select.select([master], [], [], 0.05)
                if rlist:
                    try:
                        data = os.read(master, 8192)
                    except OSError:
                        break
                    if not data:
                        break
                    stream.feed(data.decode("utf-8", errors="replace"))

        def send(seq: bytes, wait=0.25):
            os.write(master, seq)
            drain(wait)

        def text() -> str:
            return "\n".join(screen.display)

        try:
            drain(0.9)
            # Open F8 -> tables -> 3 (GSD) or 4 (CM6)
            send(b"\x1b[19~", 0.3)
            send(kind_key, 0.4)
            snap = text()
            expected_hdr = "GSD [" if kind_key == b"3" else "CM6 ["
            assert expected_hdr in snap, f"expected {expected_hdr!r} in:\n{snap}"

            for t in tabs:
                send(t, 0.25)
                assert screen.display[0].strip(), f"empty header on tab {t!r}"

            # Back to tab 1, edit a parameter (+), Undo (u)
            send(b"1", 0.2)
            send(b"\x1b[C", 0.15)  # right
            send(b"+", 0.25)
            assert "*" in screen.display[0], f"expected dirty '*' after edit:\n{screen.display[0]}"
            send(b"u", 0.25)

            if kind_key == b"3":
                # Move to PRG column (col 2), open InstPicker with Enter, close with Esc
                send(b"\x1b[C", 0.15)
                send(b"\r", 0.35)
                assert "INSTRUMENT LIST" in text(), f"InstPicker did not open:\n{text()}"
                send(b"\x1b", 0.25)

            if test_bake:
                send(b"b", 0.3)
                assert "Bake" in text(), f"Bake confirm missing:\n{text()}"
                send(b"y", 0.4)
                assert "BAKED" in text(), f"Bake did not run:\n{text()}"
                send(b"u", 0.3)  # undo bake
                send(b"q", 0.3)
                if "Unsaved" in text():
                    send(b"y", 0.3)
            else:
                send(b"\x1b", 0.25)
                send(b"q", 0.3)
                if "Unsaved" in text():
                    send(b"y", 0.3)
            proc.wait(timeout=4.0)
            assert proc.returncode == 0, f"TUI exited with code {proc.returncode}"
        finally:
            try:
                os.close(master)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    _run_session(os.path.join(CORPUS, "GRAD94.RCP"), b"3", [b"2", b"3", b"4"], test_bake=True)
    _run_session(os.path.join(CORPUS, "PALM-CM.RCP"), b"4", [b"2", b"3", b"4", b"5"], test_bake=False)
    print("[PASS] 6) 80x25 TUI PTY E2E (GSD tabs 1-4 + InstPicker + Bake + Undo, CM6 tabs 1-5)")


def main() -> int:
    test_1_corpus_roundtrip_and_grad95()
    test_2_templates_and_accessors()
    test_3_song_sync_timeline_and_undo()
    test_4_bake_to_track_and_g36_roundtrip()
    test_5_mcp_ctrl_file_op()
    test_6_tui_pty_e2e()
    print("\nALL CTRL EDITOR CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())

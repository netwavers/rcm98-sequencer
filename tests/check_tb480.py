#!/usr/bin/env python3
"""Phase 1 (TB480 internal unification & G36 default save) checks:
  - Internal default time_base == 480 and is_g == True
  - Lossless TB48 -> TB480 upscale (RCP & G36) including SAME_MEAS/LOOP/st_shift
  - Non-divisor TB (72, 192, 960) SMF -> TB480 cumulative rounding with ΣST invariant
  - Extended track.st_shift (>127) G36 + sidecar preservation roundtrip
  - Legacy RCP export: lossless (10x ticks) vs lossy warning (non-10x ticks) vs >255 RcmError
  - Event-driven build_tempo_events fast path and graduation accuracy

Run: .venv/bin/python tests/check_tb480.py
"""

import glob
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import mido  # noqa: E402

from rcm98 import format_project, format_rcp, format_rcp_export, format_smf, model  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REF_DIR = os.path.join(HERE, "refs_corpus2")


def _tick_to_sec(tb, tempo_events, tick):
    sec = 0.0
    for i, (t0, upb) in enumerate(tempo_events):
        t1 = tempo_events[i + 1][0] if i + 1 < len(tempo_events) else None
        if t1 is None or tick <= t1:
            return sec + (tick - t0) * upb / 1e6 / tb
        sec += (t1 - t0) * upb / 1e6 / tb
    return sec


def check_defaults_and_upscale():
    song = model.new_song(title="TB480 DEF")
    assert song.time_base == 480 and song.source_time_base == 480
    assert song.is_g is True
    assert model.field_limit(song) == 0xFFFF
    assert model.nominal_measure_ticks(song) == 1920

    # Check TB48 RCP/G36 files upscale losslessly x10 (synthetic always + corpus when present)
    import tempfile
    import _fixtures  # noqa: E402

    rcp48 = sorted(glob.glob(os.path.join(REF_DIR, "*.RCP")))[:5]
    with tempfile.TemporaryDirectory() as td:
        syn48, _ = _fixtures.make_synthetic_gs_song(td, stem="SYN48", tb=48)
        targets = rcp48 if rcp48 else [syn48]
        for fp in targets:
            s_raw = format_rcp.load_file(os.fsencode(fp), normalize_tb=False)
            s_480 = format_rcp.load_file(os.fsencode(fp), normalize_tb=True)
            assert s_480.time_base == 480 and s_480.source_time_base == s_raw.time_base
            e_raw = model.expand_song(s_raw)
            e_480 = model.expand_song(s_480)
            factor = 480 // s_raw.time_base
            assert e_480.note_on_count == e_raw.note_on_count, os.path.basename(fp)
            assert e_480.total_ticks == e_raw.total_ticks * factor, os.path.basename(fp)
    label = f"{len(rcp48)} corpus files" if rcp48 else "synthetic TB48 fixture; corpus absent"
    print(f"[PASS] TB480 defaults & lossless upscale ({label})")


def check_non_divisor_smf(tmp):
    for tpb in (72, 192, 960):
        mid_path = os.path.join(tmp, f"tb_{tpb}.mid")
        mid = mido.MidiFile(type=1, ticks_per_beat=tpb)
        cond = mido.MidiTrack()
        mid.tracks.append(cond)
        cond.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
        cond.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))

        tr = mido.MidiTrack()
        mid.tracks.append(tr)
        step = tpb // 4  # 16th note
        for i in range(16):
            pitch = 60 + (i % 7)
            tr.append(mido.Message("note_on", channel=0, note=pitch, velocity=100, time=0))
            tr.append(mido.Message("note_off", channel=0, note=pitch, velocity=64, time=step))
        mid.save(mid_path)

        raw = format_smf.load_file(mid_path, normalize_tb=False)
        norm = format_smf.load_file(mid_path, normalize_tb=True)
        assert norm.time_base == 480 and norm.source_time_base == tpb
        e_raw = model.expand_song(raw)
        e_norm = model.expand_song(norm)
        assert e_norm.note_on_count == 16 == e_raw.note_on_count
        for m in norm.tracks[0].measures:
            assert model.measure_ticks(m) == 1920, (tpb, model.measure_ticks(m))
        sec_raw = _tick_to_sec(raw.time_base, e_raw.tempo_events, e_raw.total_ticks)
        sec_norm = _tick_to_sec(norm.time_base, e_norm.tempo_events, e_norm.total_ticks)
        assert abs(sec_norm - sec_raw) < 0.002, (tpb, sec_raw, sec_norm)
        if tpb != 480 and (480 % tpb != 0):
            # 16th = tpb/4 may still divide evenly for 192? 480/192 = 2.5 -> step 48 * 2.5 = 120 (exact)
            # So warnings only appear when actual rounding occurred.
            pass
    # Explicitly test rounding warning on odd tick position in TB72 (e.g. 1 tick)
    odd_path = os.path.join(tmp, "tb_72_odd.mid")
    mid = mido.MidiFile(type=1, ticks_per_beat=72)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.Message("note_on", channel=0, note=60, velocity=100, time=1))
    tr.append(mido.Message("note_off", channel=0, note=60, velocity=64, time=17))
    mid.save(odd_path)
    odd_song = format_smf.load_file(odd_path, normalize_tb=True)
    assert odd_song.time_base == 480
    assert any("cumulative rounding" in w for w in odd_song.warnings), odd_song.warnings
    assert model.measure_ticks(odd_song.tracks[0].measures[0]) == 1920
    print("[PASS] non-divisor SMF (72/192/960) -> TB480 cumulative rounding & ΣST invariant")


def check_struct_and_st_shift_ext(tmp):
    song = model.new_song(title="STRUCT TB48", time_base=48, tempo=120)
    song.is_g = False
    tr = song.tracks[0]
    tr.st_shift = 20  # * 10 = 200 > 127 (G36 signed i8 limit!)
    tr.measures = [
        [(60, 48, 44, 100), (64, 48, 44, 100), (67, 48, 44, 100), (72, 48, 44, 100)],
        [],
        [
            (model.LOOP_START, 0, 0, 0),
            (60, 48, 44, 100),
            (model.LOOP_END, 3, 0, 0),
        ],
    ]
    model.set_same_measure(tr, 1, 0)
    model.rebuild_extracted(tr)

    res = model.rescale_song_time_base(song, 480)
    assert res["scaled"] is True and res["lossy"] is False
    assert tr.st_shift == 200
    assert tr.measures[1] == [(model.SAME_MEAS, 0, 0)]
    assert tr.measures[2][2] == (model.LOOP_END, 3, 0, 0)
    exp = model.expand_song(song)
    assert exp.note_on_count == 11  # 4 + 4 + 3

    g36_path = os.path.join(tmp, "ext_shift.g36")
    g_res = format_rcp_export.export_g36(song, g36_path)
    assert g_res.get("warnings"), "expected st_shift overflow warning"
    assert g_res.get("sidecar") and os.path.isfile(g_res["sidecar"])

    reloaded = format_rcp.load_file(g36_path)
    assert reloaded.tracks[0].st_shift == 200, reloaded.tracks[0].st_shift
    re_exp = model.expand_song(reloaded)
    assert re_exp.note_on_count == 11
    print("[PASS] SAME_MEAS/LOOP preserved on upscale & st_shift>127 G36+sidecar roundtrip")


def check_legacy_rcp_export(tmp):
    # 1) Lossless 10x ticks -> no warnings
    s_clean = model.new_song(title="CLEAN RCP", time_base=480, tempo=120)
    s_clean.tracks[0].measures = [[(60, 480, 440, 100), (64, 480, 440, 100)]]
    model.rebuild_extracted(s_clean.tracks[0])
    rcp_clean = os.path.join(tmp, "clean.rcp")
    r_clean = format_rcp_export.export_rcp(s_clean, rcp_clean)
    assert r_clean.get("legacy") is True
    assert not r_clean.get("warnings"), r_clean.get("warnings")
    assert s_clean.time_base == 480  # original untouched

    # 2) Non-10x ST -> lossy warning, ΣST preserved, original untouched
    s_lossy = model.new_song(title="LOSSY RCP", time_base=480, tempo=120)
    s_lossy.tracks[0].measures = [[
        (60, 125, 110, 100),
        (62, 115, 105, 100),
        (64, 240, 200, 100),
    ]]
    model.rebuild_extracted(s_lossy.tracks[0])
    rcp_lossy = os.path.join(tmp, "lossy.rcp")
    r_lossy = format_rcp_export.export_rcp(s_lossy, rcp_lossy)
    assert r_lossy.get("warnings"), "expected lossy rounding warning"
    assert s_lossy.time_base == 480 and s_lossy.tracks[0].measures[0][0][1] == 125
    re = format_rcp.load_file(rcp_lossy)
    assert model.measure_ticks(re.tracks[0].measures[0]) == 480

    # 3) ST exceeding 255 after ÷10 -> RcmError
    s_big = model.new_song(title="BIG ST", time_base=480, tempo=120)
    s_big.tracks[0].measures = [[(60, 3000, 200, 100)]]
    model.rebuild_extracted(s_big.tracks[0])
    try:
        format_rcp_export.export_rcp(s_big, os.path.join(tmp, "big.rcp"))
        raise AssertionError("expected RcmError for ST > 255 in legacy RCP")
    except model.RcmError:
        pass
    print("[PASS] legacy RCP export (clean, lossy warning, >255 error)")


def check_tempo_map_perf_and_grad():
    song = model.new_song(title="PERF", time_base=480, tempo=120.0)
    t0 = time.perf_counter()
    ev = model.build_tempo_events(song, {}, 500_000)
    dt = time.perf_counter() - t0
    assert ev == [(0, 500000.0)]
    assert dt < 0.05, f"empty tempo_event_map should be O(1), took {dt:.3f}s"

    # Graduation test + interruption by subsequent tempo event
    tmap = {
        480: (model.TEMPO, 0, 96, 10),     # ramp 120 -> 180 over grad_st=160 (TB48)
        960: (model.TEMPO, 0, 64, 0),      # interrupt and snap back to 120
    }
    res = model.build_tempo_events(song, tmap, 4000)
    assert res[0] == (0, 500000.0)
    # Last point at tick 960 must be back at 120 BPM (500000 us/beat)
    assert dict(res)[960] == 500000.0
    assert all(t <= 960 for t, _u in res)
    assert len(res) >= 4
    print(f"[PASS] event-driven build_tempo_events (empty {dt*1000:.2f}ms, grad points={len(res)})")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        check_defaults_and_upscale()
        check_non_divisor_smf(tmp)
        check_struct_and_st_shift_ext(tmp)
        check_legacy_rcp_export(tmp)
        check_tempo_map_perf_and_grad()
    print("TB480 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

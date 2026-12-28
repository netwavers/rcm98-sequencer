#!/usr/bin/env python3
"""Tests for RCM98 full-control MCP server (Mode A: SessionController + stdio)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98.controller import SessionController  # noqa: E402


EXPECTED_TOOLS = {
    "song_new", "song_load", "song_save", "song_info", "song_config", "song_history",
    "track_config", "track_op",
    "measure_read", "measure_write_notes", "measure_op",
    "event_insert", "event_edit", "event_delete", "transform",
    "rhythm_matrix", "rcm_table",
    "player_transport", "player_config", "theory_analyze", "audio_track_op", "audio_render", "mixer_op",
    "ctrl_file_op",
}


def _must_ok(res, label=""):
    assert isinstance(res, dict), f"{label}: expected dict, got {type(res)}"
    assert res.get("ok") is True, f"{label} failed: {res}"
    return res


def test_controller_full_suite():
    ctrl = SessionController(audio_mode="null")

    # 1. song_new + song_info + song_config
    _must_ok(ctrl.song_new(title="MCP_SONG", tracks=18, tempo=128, key="F"), "song_new")
    info = _must_ok(ctrl.song_info(), "song_info")
    assert info["title"] == "MCP_SONG"
    assert info["tempo"] == 128
    assert info["key"] == "F"
    assert info["track_count"] == 18

    cfg = _must_ok(ctrl.song_config(title="MCP_V2", beat="4/4", play_bias=2), "song_config")
    assert cfg["title"] == "MCP_V2"
    assert cfg["play_bias"] == 2
    assert cfg["beat"] == "4/4"

    # Undo/redo
    _must_ok(ctrl.song_history("undo"), "undo song_config")
    assert ctrl.song_info()["title"] == "MCP_SONG"
    _must_ok(ctrl.song_history("redo"), "redo song_config")
    assert ctrl.song_info()["title"] == "MCP_V2"

    # 2. track_config
    tc = _must_ok(ctrl.track_config(track=1, midi_ch=1, memo="Piano", key_shift=0, st_plus=0, prg_override=4), "track_config")
    assert tc["midi_ch"] == 1
    assert tc["memo"] == "Piano"
    assert tc["prg_override"] == 4
    _must_ok(ctrl.track_config(track=1, muted=True, solo=True), "track_config mix")
    assert ctrl.song_info()["tracks"][0]["muted"] is True
    assert ctrl.song_info()["tracks"][0]["solo"] is True
    _must_ok(ctrl.track_config(track=1, muted=False, solo=False, prg_override=-1), "track_config clear")

    # 3. event_insert special controls + note + preserve_controls overwrite
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=-1, kind="PROGRAM", st=0, gt=1), "ins PROGRAM")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=0, kind="CONTROL", st=0, gt=7, val1=100), "ins CC7")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=1, kind="NOTE", pitch="C4", st=480, gt=400, vel=90), "ins C4")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=2, kind="CHORD", pitch="E4", gt=400, vel=85), "ins E4 chord")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=3, kind="REST", st=480), "ins rest")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=4, kind="LOOP_START"), "ins loop start")
    _must_ok(ctrl.event_insert(track=1, meas=1, after_idx=5, kind="LOOP_END", val1=2), "ins loop end")

    # measure_write_notes with preserve_controls=True keeps PROGRAM & CONTROL
    mw = _must_ok(
        ctrl.measure_write_notes(
            track=1,
            preserve_controls=True,
            measures=[
                {
                    "index": 1,
                    "notes": [
                        {"pitch": 60, "startBeat": 0, "durationBeats": 1, "velocity": 96},
                        {"pitch": 64, "startBeat": 1, "durationBeats": 1, "velocity": 92},
                        {"pitch": 67, "startBeat": 2, "durationBeats": 1, "velocity": 90},
                        {"pitch": 72, "startBeat": 3, "durationBeats": 1, "velocity": 100},
                    ],
                },
                {
                    "index": 2,
                    "notes": [
                        {"pitch": 65, "startBeat": 0, "durationBeats": 2, "velocity": 90},
                        {"pitch": 69, "startBeat": 2, "durationBeats": 2, "velocity": 92},
                    ],
                },
            ],
        ),
        "measure_write_notes",
    )
    assert mw["measures_written"] == 2 and mw["notes_written"] == 6

    ev_read = _must_ok(ctrl.measure_read(track=1, start_meas=1, end_meas=1, format="events"), "measure_read events")
    labels = [e["label"] for e in ev_read["measures"][0]["events"]]
    assert "PROGRAM" in labels and "CONTROL" in labels, f"controls lost: {labels}"

    # Compact & beats formats
    cm_read = _must_ok(ctrl.measure_read(track=1, start_meas=1, end_meas=2, format="compact"), "measure_read compact")
    assert len(cm_read["measures"]) == 2
    assert "C4" in cm_read["measures"][0]["compact"]
    bt_read = _must_ok(ctrl.measure_read(track=1, start_meas=1, end_meas=1, format="beats"), "measure_read beats")
    assert len(bt_read["measures"][0]["notes"]) == 4
    assert len(bt_read["measures"][0]["controls"]) >= 2

    # 4. event_edit & event_delete
    note_idx = next(e["event_idx"] for e in ev_read["measures"][0]["events"] if e["raw"][0] < 0x80)
    _must_ok(ctrl.event_edit(track=1, meas=1, event_idx=note_idx, field="note", value="D4"), "event_edit note")
    _must_ok(ctrl.event_edit(track=1, meas=1, event_idx=note_idx, field="vel", value=110), "event_edit vel")
    _must_ok(ctrl.event_delete(track=1, meas=1, start_idx=note_idx), "event_delete")
    _must_ok(ctrl.song_history("undo"), "undo event_delete")

    # 5. transform ops
    _must_ok(ctrl.transform(track=1, meas=1, op="transpose", value=2), "transform transpose")
    _must_ok(ctrl.transform(track=1, meas=1, op="vel_offset", value=-5), "transform vel_offset")
    _must_ok(ctrl.transform(track=1, meas=1, op="vel_ramp", value="50-110"), "transform vel_ramp")
    _must_ok(ctrl.transform(track=1, meas=1, op="gate_ratio", value=80), "transform gate_ratio")
    _must_ok(ctrl.transform(track=1, meas=1, op="quantize", value=12), "transform quantize")

    # 6. measure_op (insert, copy, paste, set_same, expand_same, clear, delete)
    _must_ok(ctrl.measure_op("insert_after", track=1, meas=2), "meas insert_after")
    _must_ok(ctrl.measure_op("copy", track=1, meas=1), "meas copy")
    _must_ok(ctrl.measure_op("paste", track=1, meas=3), "meas paste")
    _must_ok(ctrl.measure_op("set_same", track=1, meas=3, target_meas=1), "meas set_same")
    _must_ok(ctrl.measure_op("expand_same", track=1, meas=3), "meas expand_same")
    _must_ok(ctrl.measure_op("clear", track=1, meas=3), "meas clear")
    _must_ok(ctrl.measure_op("delete", track=1, meas=3), "meas delete")

    # 7. track_op (copy, paste, swap, merge, clear)
    _must_ok(ctrl.track_op("copy", track=1), "track copy")
    _must_ok(ctrl.track_op("paste", track=2), "track paste")
    _must_ok(ctrl.track_op("swap", track=2, target_track=3), "track swap")
    _must_ok(ctrl.track_op("merge", track=4, target_track=3), "track merge")
    _must_ok(ctrl.track_op("clear", track=4), "track clear")

    # 8. rhythm_matrix (track 10 drums)
    _must_ok(ctrl.track_config(track=10, midi_ch=10, memo="Drums"), "drum track config")
    _must_ok(
        ctrl.rhythm_matrix(
            "edit",
            track=10,
            meas=1,
            add_note=42,
            edits=[
                {"note": 36, "step": 0, "tier": 3},
                {"note": 38, "step": 4, "tier": 2},
                {"note": 42, "step": 2, "velocity": 75},
            ],
        ),
        "rhythm edit",
    )
    rm = _must_ok(ctrl.rhythm_matrix("read", track=10, meas=1), "rhythm read")
    assert rm["total_hits"] == 3, f"expected 3 drum hits, got {rm}"

    # 9. rcm_table
    _must_ok(ctrl.rcm_table("edit", "rhythm_assign", index=1, name="Kick", note=36, gate=1), "rhythm_assign edit")
    rt = _must_ok(ctrl.rcm_table("read", "rhythm_assign"), "rhythm_assign read")
    assert any(e["index"] == 1 and e["note"] == 36 for e in rt["entries"])
    _must_ok(ctrl.rcm_table("edit", "user_sysex", index=0, name="GMOn", hex_data="7E 7F 09 01 F7"), "user_sysex edit")
    st = _must_ok(ctrl.rcm_table("read", "user_sysex"), "user_sysex read")
    assert st["entries"][0]["hex"] == "7E 7F 09 01 F7"

    # 10. player_transport & player_config
    _must_ok(ctrl.player_config(loop_range="1-2", metronome=True, gm_translate=True, bend_override=12, list_ports=True), "player_config")
    ps = _must_ok(ctrl.player_transport("status"), "player status")
    assert ps["loop_range"] == [1, 2]
    assert ps["metronome"] is True
    assert ps["bend_override"] == 12
    _must_ok(ctrl.player_transport("play", from_meas=1), "player play")
    _must_ok(ctrl.player_transport("pause"), "player pause")
    _must_ok(ctrl.player_transport("resume"), "player resume")
    _must_ok(ctrl.player_transport("stop"), "player stop")
    _must_ok(ctrl.player_transport("audition_note", track=1, note=60, velocity=90, duration_ms=50), "audition")

    # 11. theory_analyze
    tk = _must_ok(ctrl.theory_analyze("detect_key"), "detect_key")
    assert tk["key"] is not None
    cl = _must_ok(ctrl.theory_analyze("controller_lane", track=1, meas=1, param="VEL", width=16), "controller_lane")
    assert cl["param"] == "VEL" and len(cl["points"]) == 16

    # 12. Resources
    s_sum = json.loads(ctrl.resource_song_summary())
    assert s_sum["ok"] is True
    s_cmp = json.loads(ctrl.resource_track_compact(1, 1, 2))
    assert s_cmp["ok"] is True
    s_pl = json.loads(ctrl.resource_player_status())
    assert s_pl["ok"] is True

    # 13. song_save overwrite protection + .mid/.rcp/.g36 roundtrip in tempdir
    with tempfile.TemporaryDirectory() as tmp:
        for ext in (".mid", ".rcp", ".g36"):
            out_path = os.path.join(tmp, f"mcp_roundtrip{ext}")
            _must_ok(ctrl.song_save(out_path), f"save {ext}")
            refused = ctrl.song_save(out_path, overwrite=False)
            assert refused.get("ok") is False, f"overwrite should be refused for {ext}"
            _must_ok(ctrl.song_save(out_path, overwrite=True), f"overwrite {ext}")
            _must_ok(ctrl.song_load(out_path), f"reload {ext}")

    # 14. Non-destructive read of a bundled corpus file
    corpus_dir = os.path.join(ROOT, "tests", "refs_corpus2")
    if os.path.isdir(corpus_dir):
        candidates = sorted(
            f for f in os.listdir(corpus_dir) if f.lower().endswith((".rcp", ".g36", ".r36"))
        )
        if candidates:
            sample = os.path.join(corpus_dir, candidates[0])
            _must_ok(ctrl.song_load(sample), f"load corpus {candidates[0]}")
            _must_ok(ctrl.theory_analyze("detect_key"), "corpus detect_key")

    ctrl.close()
    print("[PASS] SessionController full 21-tool + 3-resource suite")


async def _stdio_roundtrip():
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(
        command=os.path.join(ROOT, ".venv", "bin", "python"),
        args=[os.path.join(ROOT, "scripts", "rcm98_mcp.py"), "--audio", "null"],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            names = {t.name for t in tools_res.tools}
            assert names == EXPECTED_TOOLS, f"tool mismatch: missing={EXPECTED_TOOLS - names} extra={names - EXPECTED_TOOLS}"

            res_list = await session.list_resources()
            tpl_list = await session.list_resource_templates()
            uris = {str(r.uri) for r in res_list.resources}
            tpls = {str(t.uri_template) for t in tpl_list.resource_templates}
            assert "rcm98://song/summary" in uris, f"missing summary resource: {uris}"
            assert "rcm98://player/status" in uris, f"missing player resource: {uris}"
            assert any("compact" in t for t in tpls), f"missing compact template: {tpls}"

            def _parse_call(res):
                assert not res.is_error, f"MCP tool error: {res}"
                txt = res.content[0].text
                return json.loads(txt)

            r1 = _parse_call(await session.call_tool("song_new", {"title": "STDIO_TEST", "tempo": 140}))
            assert r1["ok"] is True and r1["info"]["title"] == "STDIO_TEST"

            r2 = _parse_call(await session.call_tool("measure_write_notes", {
                "track": 1,
                "measures": [{
                    "index": 1,
                    "notes": [
                        {"pitch": 60, "startBeat": 0, "durationBeats": 1, "velocity": 100},
                        {"pitch": 67, "startBeat": 2, "durationBeats": 1, "velocity": 95},
                    ],
                }],
            }))
            assert r2["ok"] is True and r2["notes_written"] == 2

            r3 = _parse_call(await session.call_tool("measure_read", {"track": 1, "start_meas": 1, "format": "compact"}))
            assert r3["ok"] is True and "C4" in r3["measures"][0]["compact"]

            r4 = _parse_call(await session.call_tool("song_history", {"op": "undo"}))
            assert r4["ok"] is True

            rr = await session.read_resource("rcm98://song/summary")
            summary = json.loads(rr.contents[0].text)
            assert summary["ok"] is True and summary["title"] == "STDIO_TEST"

    print("[PASS] MCP stdio protocol roundtrip (21 tools + 3 resources)")


def main():
    test_controller_full_suite()
    asyncio.run(_stdio_roundtrip())
    print("ALL CHECK_MCP TESTS PASSED")


if __name__ == "__main__":
    main()

"""RCP / R36 / G36 binary exporter (Phase 8).

Mirror of format_rcp.py: writes a Song's header, rhythm assign table,
user SysEx templates, and per-track measure/event streams (including
SameMeas, LoopStart/LoopEnd, and multi-record TrExcl/ExtCmd/Comment
events) to standard Come On Music RCP (4-byte events) or G36 (6-byte
events) files.
"""

from __future__ import annotations

import copy
import os
import struct

from . import format_project, model

RCP_HEADER_ID = b"RCM-PC98V2.0(C)COME ON MUSIC\r\n\x00\x00"
G36_HEADER_ID = b"COME ON MUSIC RECOMPOSER RCP3.0\x00"


def _pad(data: bytes, length: int, fill: bytes = b"\x00") -> bytes:
    b = bytes(data or b"")[:length]
    return b + fill * (length - len(b))


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(v)))


def _encode_event_4byte(ev: tuple) -> list:
    """Encode one internal event tuple into 1 or more 4-byte RCP records."""
    cmd = ev[0] & 0xFF
    if cmd == model.COMMENT:
        # Internal form: (0xF6, b0, b1, b2, ...)
        payload = bytes(b & 0xFF for b in ev[1:])
        if len(payload) < 2:
            payload = payload + b" " * (2 - len(payload))
        recs = [(model.COMMENT, 0, payload[0], payload[1])]
        for i in range(2, len(payload), 2):
            chunk = payload[i:i + 2]
            if len(chunk) < 2:
                chunk = chunk + b" "
            recs.append((model.SECOND_EVT, 0, chunk[0], chunk[1]))
        return recs
    if cmd in (model.TR_EXCL, model.EXT_CMD):
        st = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFF)
        gt = _clamp(ev[2] if len(ev) > 2 else 0, 0, 0xFF)
        vel = _clamp(ev[3] if len(ev) > 3 else 0, 0, 0xFF)
        recs = [(cmd, st, gt, vel)]
        extra = [b & 0xFF for b in ev[4:]]
        if cmd == model.TR_EXCL and (not extra or extra[-1] != 0xF7):
            extra.append(0xF7)
        for i in range(0, len(extra), 2):
            b0 = extra[i]
            b1 = extra[i + 1] if i + 1 < len(extra) else 0xF7
            recs.append((model.SECOND_EVT, 0, b0, b1))
        return recs
    if cmd == model.LOOP_START:
        return [(model.LOOP_START, 0, 0, 0)]
    if cmd == model.LOOP_END:
        cnt = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFF)
        return [(model.LOOP_END, cnt, 0, 0)]
    st = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFF)
    gt = _clamp(ev[2] if len(ev) > 2 else 0, 0, 0xFF)
    vel = _clamp(ev[3] if len(ev) > 3 else 0, 0, 0xFF)
    return [(cmd, st, gt, vel)]


def _encode_event_6byte(ev: tuple) -> list:
    """Encode one internal event tuple into 1 or more 6-byte G36 records."""
    cmd = ev[0] & 0xFF
    if cmd == model.COMMENT:
        # Internal G36 comment starts with 6 bytes (cmd, b1..b5), then 5B per 0xF7
        payload = [b & 0xFF for b in ev[1:]]
        while len(payload) < 5:
            payload.append(0x20)
        recs = [(cmd, payload[0], payload[1], payload[2], payload[3], payload[4])]
        for i in range(5, len(payload), 5):
            chunk = payload[i:i + 5]
            while len(chunk) < 5:
                chunk.append(0x20)
            recs.append((model.SECOND_EVT, chunk[0], chunk[1], chunk[2],
                         chunk[3], chunk[4]))
        return recs
    if cmd in (model.TR_EXCL, model.EXT_CMD):
        st = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFFFF)
        gt = _clamp(ev[2] if len(ev) > 2 else 0, 0, 0xFFFF)
        vel = _clamp(ev[3] if len(ev) > 3 else 0, 0, 0xFF)
        recs = [(cmd, vel, st & 0xFF, (st >> 8) & 0xFF,
                 gt & 0xFF, (gt >> 8) & 0xFF)]
        extra = [b & 0xFF for b in ev[4:]]
        if cmd == model.TR_EXCL and (not extra or extra[-1] != 0xF7):
            extra.append(0xF7)
        for i in range(0, len(extra), 5):
            chunk = extra[i:i + 5]
            while len(chunk) < 5:
                chunk.append(0xF7)
            recs.append((model.SECOND_EVT, chunk[0], chunk[1], chunk[2],
                         chunk[3], chunk[4]))
        return recs
    if cmd == model.LOOP_START:
        return [(model.LOOP_START, 0, 0, 0, 0, 0)]
    if cmd == model.LOOP_END:
        cnt = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFFFF)
        return [(model.LOOP_END, 0, cnt & 0xFF, (cnt >> 8) & 0xFF, 0, 0)]
    st = _clamp(ev[1] if len(ev) > 1 else 0, 0, 0xFFFF)
    gt = _clamp(ev[2] if len(ev) > 2 else 0, 0, 0xFFFF)
    vel = _clamp(ev[3] if len(ev) > 3 else 0, 0, 0xFF)
    return [(cmd, vel, st & 0xFF, (st >> 8) & 0xFF,
             gt & 0xFF, (gt >> 8) & 0xFF)]


def _encode_track_records(track: model.Track, event_len: int) -> list:
    """Encode track.measures into raw 4-byte or 6-byte records, resolving
    SAME_MEAS byte offsets accurately."""
    header_len = 44 if event_len == 4 else 46
    enc = _encode_event_4byte if event_len == 4 else _encode_event_6byte
    records = []
    meas_start_rec = []
    pending_same = []  # (record_index, target_measure_index)

    for measure in track.measures:
        meas_start_rec.append(len(records))
        if len(measure) == 1 and measure[0][0] == model.SAME_MEAS:
            target = measure[0][1]
            pending_same.append((len(records), target))
            records.append((model.SAME_MEAS,) + (0,) * (event_len - 1))
            continue
        for ev in measure:
            if ev[0] == model.SAME_MEAS:
                pending_same.append((len(records), ev[1]))
                records.append((model.SAME_MEAS,) + (0,) * (event_len - 1))
            elif ev[0] in (model.MEAS_END, model.TRACK_END):
                continue
            else:
                records.extend(enc(ev))
        records.append((model.MEAS_END,) + (0,) * (event_len - 1))

    records.append((model.TRACK_END,) + (0,) * (event_len - 1))

    # Patch SAME_MEAS records with exact byte/record offsets.
    for rec_idx, target in pending_same:
        t = _clamp(target, 0, max(0, len(meas_start_rec) - 1))
        t_rec = meas_start_rec[t]
        if event_len == 4:
            offset = header_len + 4 * t_rec
            b1 = t & 0xFF
            b2 = ((t >> 8) & 0x03) | (offset & 0xFC)
            b3 = (offset >> 8) & 0xFF
            records[rec_idx] = (model.SAME_MEAS, b1, b2, b3)
        else:
            val = t_rec + 48  # (val * 6 - 0xF2) - 46 == t_rec * 6
            records[rec_idx] = (
                model.SAME_MEAS, 0,
                t & 0xFF, (t >> 8) & 0xFF,
                val & 0xFF, (val >> 8) & 0xFF,
            )
    return records


def export_rcp(song: model.Song, dest_path) -> dict:
    """Export `song` as a legacy Come On Music RCP/R36 file (TB48, 4-byte events).

    Internally songs use TB480; a temporary copy is rescaled to TB48 before
    writing without mutating `song`. Any lossy tick rounding is reported in
    ``result["warnings"]``.
    """
    warnings: list[str] = []
    if song.time_base != 48:
        exp_song = copy.deepcopy(song)
        res = model.rescale_song_time_base(exp_song, 48, warn=False)
        if res["lossy"]:
            warnings.append(
                f"Legacy RCP export quantized {res['lossy_events']} tick value(s) "
                f"from TB{song.time_base} to TB48"
            )
    else:
        exp_song = song

    # Verify every event fits in RCP's 8-bit ST/GT fields after scaling.
    for ti, track in enumerate(exp_song.tracks):
        for mi, measure in enumerate(track.measures):
            for ev in measure:
                cmd = ev[0]
                if cmd in (model.SAME_MEAS, model.LOOP_START, model.LOOP_END,
                           model.MUSIC_KEY, model.COMMENT, model.MEAS_END,
                           model.TRACK_END):
                    continue
                if len(ev) > 1 and ev[1] > 0xFF:
                    raise model.RcmError(
                        f"Track {ti + 1} meas {mi + 1} ST ({ev[1]}) exceeds RCP 8-bit limit (255); save as .g36 instead"
                    )
                if cmd < 0x80 and len(ev) > 2 and ev[2] > 0xFF:
                    raise model.RcmError(
                        f"Track {ti + 1} meas {mi + 1} GT ({ev[2]}) exceeds RCP 8-bit limit (255); save as .g36 instead"
                    )
        if not (-128 <= int(track.st_shift) <= 127):
            warnings.append(
                f"Track {ti + 1} st_shift ({track.st_shift}) exceeds RCP signed 8-bit range (-128..127); saved in sidecar"
            )

    out = bytearray(0x0586)
    out[0x00:0x20] = _pad(RCP_HEADER_ID, 32)
    out[0x20:0x60] = _pad(exp_song.title, 64, b" ")
    for i in range(12):
        line = exp_song.memo_lines[i] if i < len(exp_song.memo_lines) else b""
        out[0x60 + 28 * i:0x60 + 28 * (i + 1)] = _pad(line, 28, b" ")
    tb = _clamp(exp_song.time_base, 1, 0xFFFF)
    out[0x01C0] = tb & 0xFF
    out[0x01C1] = _clamp(int(round(exp_song.tempo)), 1, 255)
    out[0x01C2] = _clamp(exp_song.beat_n, 1, 255)
    out[0x01C3] = _clamp(exp_song.beat_d, 1, 255)
    out[0x01C4] = exp_song.key & 0xFF
    out[0x01C5] = _clamp(exp_song.play_bias, -128, 127) & 0xFF
    out[0x01C6:0x01D6] = _pad(exp_song.ctrl_names.get("CM6", b""), 16)
    out[0x01D6:0x01E6] = _pad(exp_song.ctrl_names.get("GSD", b""), 16)
    n_tracks = len(exp_song.tracks)
    out[0x01E6] = 0 if (n_tracks == 18 and not exp_song.is_f) else _clamp(n_tracks, 1, 255)
    out[0x01E7] = (tb >> 8) & 0xFF

    for i in range(32):
        off = 0x0206 + 16 * i
        if i < len(exp_song.rhythm_assigns):
            a = exp_song.rhythm_assigns[i]
            out[off:off + 14] = _pad(a.get("name", b""), 14, b" ")
            out[off + 14] = a.get("note_no", 0) & 0x7F
            out[off + 15] = a.get("gate_time", 0) & 0xFF
        else:
            out[off:off + 14] = b" " * 14

    for i in range(8):
        off = 0x0406 + 48 * i
        if i < len(exp_song.user_sysex):
            memo, data = exp_song.user_sysex[i]
            out[off:off + 24] = _pad(memo, 24, b" ")
            out[off + 24:off + 48] = _pad(data, 24, b"\xF7")
        else:
            out[off:off + 24] = b" " * 24
            out[off + 24:off + 48] = b"\xF7" * 24

    total_events = 0
    for ti, track in enumerate(exp_song.tracks):
        recs = _encode_track_records(track, 4)
        size = 44 + 4 * len(recs)
        if size > 0xFFFF:
            raise model.RcmError(
                f"Track {ti + 1} exceeds RCP 64KB limit ({size} bytes); use .g36")
        hdr = bytearray(44)
        struct.pack_into("<H", hdr, 0, size)
        hdr[2] = ti & 0xFF
        hdr[3] = track.track_type & 0xFF
        hdr[4] = _clamp(track.midi_ch, -128, 127) & 0xFF
        hdr[5] = track.key_shift & 0xFF
        hdr[6] = _clamp(track.st_shift, -128, 127) & 0xFF
        hdr[7] = track.mode & 0xFF
        hdr[8:44] = _pad(track.memo, 36, b" ")
        out.extend(hdr)
        for rec in recs:
            out.extend(bytes(rec))
        total_events += len(recs)

    dest = os.fspath(dest_path)
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(out)
    result: dict = {
        "tracks": len(exp_song.tracks),
        "events": total_events,
        "path": dest,
        "legacy": True,
    }
    if warnings:
        result["warnings"] = warnings
    sc = format_project.save_sidecar(exp_song, dest)
    if sc:
        result["sidecar"] = sc
    return result


def export_g36(song: model.Song, dest_path) -> dict:
    """Export `song` as a Come On Music G36 file (6-byte events)."""
    warnings: list[str] = []
    out = bytearray(0x0C98)
    out[0x00:0x20] = _pad(G36_HEADER_ID, 32)
    out[0x20:0x60] = _pad(song.title, 64, b" ")
    for i in range(12):
        line = song.memo_lines[i] if i < len(song.memo_lines) else b""
        out[0xA0 + 30 * i:0xA0 + 30 * (i + 1)] = _pad(line, 30, b" ")
    struct.pack_into("<H", out, 0x0208, len(song.tracks))
    struct.pack_into("<H", out, 0x020A, _clamp(song.time_base, 1, 0xFFFF))
    struct.pack_into("<H", out, 0x020C, _clamp(int(round(song.tempo)), 1, 0xFFFF))
    out[0x020E] = _clamp(song.beat_n, 1, 255)
    out[0x020F] = _clamp(song.beat_d, 1, 255)
    out[0x0210] = song.key & 0xFF
    out[0x0211] = _clamp(song.play_bias, -128, 127) & 0xFF
    out[0x0298:0x02A8] = _pad(song.ctrl_names.get("CM6", b""), 16)
    out[0x02A8:0x02B8] = _pad(song.ctrl_names.get("GSD", b""), 16)
    out[0x02B8:0x02C8] = _pad(song.ctrl_names.get("GSD2", b""), 16)

    for i in range(128):
        off = 0x0318 + 16 * i
        if i < len(song.rhythm_assigns):
            a = song.rhythm_assigns[i]
            out[off:off + 14] = _pad(a.get("name", b""), 14, b" ")
            out[off + 14] = a.get("note_no", 0) & 0x7F
            out[off + 15] = a.get("gate_time", 0) & 0xFF
        else:
            out[off:off + 14] = b" " * 14

    for i in range(8):
        off = 0x0B18 + 48 * i
        if i < len(song.user_sysex):
            memo, data = song.user_sysex[i]
            out[off:off + 23] = _pad(memo, 23, b" ")
            out[off + 23:off + 48] = _pad(data, 25, b"\xF7")
        else:
            out[off:off + 23] = b" " * 23
            out[off + 23:off + 48] = b"\xF7" * 25

    total_events = 0
    for ti, track in enumerate(song.tracks):
        if not (-128 <= int(track.st_shift) <= 127):
            warnings.append(
                f"Track {ti + 1} st_shift ({track.st_shift}) exceeds G36 signed 8-bit range (-128..127); saved in sidecar"
            )
        recs = _encode_track_records(track, 6)
        size = 46 + 6 * len(recs)
        hdr = bytearray(46)
        struct.pack_into("<I", hdr, 0, size)
        hdr[4] = ti & 0xFF
        hdr[5] = track.track_type & 0xFF
        hdr[6] = _clamp(track.midi_ch, -128, 127) & 0xFF
        hdr[7] = track.key_shift & 0xFF
        hdr[8] = _clamp(track.st_shift, -128, 127) & 0xFF
        hdr[9] = track.mode & 0xFF
        hdr[10:46] = _pad(track.memo, 36, b" ")
        out.extend(hdr)
        for rec in recs:
            out.extend(bytes(rec))
        total_events += len(recs)

    dest = os.fspath(dest_path)
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, exist_ok=True)
    with open(dest, "wb") as fh:
        fh.write(out)
    result: dict = {"tracks": len(song.tracks), "events": total_events, "path": dest}
    if warnings:
        result["warnings"] = warnings
    sc = format_project.save_sidecar(song, dest)
    if sc:
        result["sidecar"] = sc
    return result

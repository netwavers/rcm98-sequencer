"""RCP / R36 / G36 parser (port of rcm2smf's parseRcp / parseG36).

Also handles the control files referenced from the header (.cm6 / .gsd):
they are looked up in the same directory as the song file, by the exact
name recorded in the header (with a case-insensitive fallback, because the
recovered files on disk use lower-case names).  A missing control file
produces a warning on the Song and loading continues (DESIGN.md §7).
"""

from __future__ import annotations

import os
import struct

from . import format_project, model
from .model import RcmError, Song, Track


def _raw_trim_nul(data: bytes) -> bytes:
    idx = data.find(b"\x00")
    return data if idx < 0 else data[:idx]


def _raw_trim(data: bytes) -> bytes:
    """Trim spaces from both ends (rcm2smf rawTrim with default bits)."""
    return data.strip(b" ")


def _u16le(buf, off):
    return struct.unpack_from("<H", buf, off)[0]


def _i8(buf, off):
    v = buf[off]
    return v - 256 if v >= 128 else v


# ---------------------------------------------------------------------------
# RCP (4-byte events)
# ---------------------------------------------------------------------------
def parse_rcp(buf: bytes):
    if len(buf) < 518 or not buf[0x00:0x20].startswith(
            b"RCM-PC98V2.0(C)COME ON MUSIC"):
        return None
    song = Song()
    song.is_g = False
    song.source_format = "rcp"
    song.title = bytes(buf[0x20:0x60])
    song.memo_lines = [bytes(buf[0x60 + 28 * i:0x60 + 28 * (i + 1)])
                       for i in range(12)]
    song.time_base = (buf[0x01E7] << 8) | buf[0x01C0]
    song.tempo = buf[0x01C1]
    song.beat_n = buf[0x01C2]
    song.beat_d = buf[0x01C3]
    song.key = buf[0x01C4]
    song.play_bias = _i8(buf, 0x01C5)
    song.ctrl_names["CM6"] = _raw_trim(_raw_trim_nul(bytes(buf[0x01C6:0x01D6])))
    song.ctrl_names["GSD"] = _raw_trim(_raw_trim_nul(bytes(buf[0x01D6:0x01E6])))

    track_num = buf[0x01E6]
    max_tracks = 18 if track_num == 0 else track_num
    song.is_f = track_num != 0

    song.rhythm_assigns = [
        {"name": bytes(buf[0x0206 + 16 * i:0x0206 + 16 * i + 14]),
         "note_no": buf[0x0206 + 16 * i + 14],
         "gate_time": buf[0x0206 + 16 * i + 15]}
        for i in range(32)
    ]
    song.user_sysex = [
        (bytes(buf[0x0406 + 48 * i:0x0406 + 48 * i + 24]),
         bytes(buf[0x0406 + 48 * i + 24:0x0406 + 48 * i + 48]))
        for i in range(8)
    ]

    header_len, event_len = 44, 4
    index = 0x0586
    for _ in range(max_tracks):
        if index + header_len >= len(buf):
            break
        if buf[index:index + 4].startswith(b"RCFW"):
            break
        size = _u16le(buf, index)
        if size < header_len or index + size > len(buf):
            song.warnings.append(f"Invalid track size: {size}")
            break
        track = Track()
        track.size_bytes = size
        track.track_no = buf[index + 2]
        track.track_type = buf[index + 3]
        track.midi_ch = _i8(buf, index + 4)
        track.key_shift = buf[index + 5]
        st_shift_s = _i8(buf, index + 6)
        st_shift_u = buf[index + 6]
        track.mode = buf[index + 7]
        track.memo = bytes(buf[index + 8:index + 44])

        raw = buf[index + header_len:index + size]
        events = [tuple(raw[i:i + event_len])
                  for i in range(0, len(raw) - (len(raw) % event_len), event_len)]
        # If the last event is not End of Track, rescan to the TrackEnd
        # event (the size field is unreliable for a few files, e.g. SUMMERT).
        if events and (events[-1][0] not in (0xFE, 0xFF)):
            rescanned = []
            raw_all = buf[index + header_len:]
            for i in range(0, len(raw_all) - 3, event_len):
                ev = tuple(raw_all[i:i + event_len])
                rescanned.append(ev)
                if ev[0] in (0xFE, 0xFF):
                    break
            actual_size = header_len + event_len * len(rescanned)
            if size != actual_size:
                song.warnings.append(
                    f"Track size information doesn't match the actual size: ({size} -> {actual_size})")
            size = actual_size
            track.size_bytes = size
            events = rescanned
        track.raw_events = events
        track._st_shift_s = st_shift_s  # resolved after all tracks are read
        track._st_shift_u = st_shift_u
        song.tracks.append(track)
        index += size

    # ST+ signedness: signed if F-series, or every track fits in -99..+99.
    is_signed = song.is_f or all(
        -99 <= t._st_shift_s <= 99 for t in song.tracks)
    for t in song.tracks:
        t.st_shift = t._st_shift_s if is_signed else t._st_shift_u
        del t._st_shift_s, t._st_shift_u
    return song


# ---------------------------------------------------------------------------
# G36 (6-byte events)
# ---------------------------------------------------------------------------
def parse_g36(buf: bytes):
    if len(buf) < 518 or not buf[0x00:0x20].startswith(
            b"COME ON MUSIC RECOMPOSER RCP3.0"):
        return None
    song = Song()
    song.is_g = True
    song.source_format = "g36"
    song.title = bytes(buf[0x20:0x60])
    song.memo_lines = [bytes(buf[0xA0 + 30 * i:0xA0 + 30 * (i + 1)])
                       for i in range(12)]
    max_tracks = _u16le(buf, 0x0208)
    song.time_base = _u16le(buf, 0x020A)
    song.tempo = _u16le(buf, 0x020C)
    song.beat_n = buf[0x020E]
    song.beat_d = buf[0x020F]
    song.key = buf[0x0210]
    song.play_bias = _i8(buf, 0x0211)
    song.ctrl_names["CM6"] = _raw_trim(_raw_trim_nul(bytes(buf[0x0298:0x02A8])))
    song.ctrl_names["GSD"] = _raw_trim(_raw_trim_nul(bytes(buf[0x02A8:0x02B8])))
    song.ctrl_names["GSD2"] = _raw_trim(_raw_trim_nul(bytes(buf[0x02B8:0x02C8])))
    song.rhythm_assigns = [
        {"name": bytes(buf[0x0318 + 16 * i:0x0318 + 16 * i + 14]),
         "note_no": buf[0x0318 + 16 * i + 14],
         "gate_time": buf[0x0318 + 16 * i + 15]}
        for i in range(128)
    ]
    song.user_sysex = [
        (bytes(buf[0x0B18 + 48 * i:0x0B18 + 48 * i + 23]),
         bytes(buf[0x0B18 + 48 * i + 23:0x0B18 + 48 * i + 48]))
        for i in range(8)
    ]

    header_len, event_len = 46, 6
    index = 0x0C98
    for _ in range(max_tracks):
        if index + header_len >= len(buf):
            break
        if buf[index:index + 4].startswith(b"RCFW"):
            break
        size = struct.unpack_from("<I", buf, index)[0]
        if size < header_len or index + size > len(buf):
            song.warnings.append(f"Invalid track size: {size}")
            break
        track = Track()
        track.size_bytes = size
        track.track_no = buf[index + 4]
        track.track_type = buf[index + 5]
        track.midi_ch = _i8(buf, index + 6)
        track.key_shift = buf[index + 7]
        track.st_shift = _i8(buf, index + 8)
        track.mode = buf[index + 9]
        track.memo = bytes(buf[index + 10:index + 46])
        raw = buf[index + header_len:index + size]
        track.raw_events = [tuple(raw[i:i + event_len])
                            for i in range(0, len(raw) - (len(raw) % event_len),
                                           event_len)]
        song.tracks.append(track)
        index += size
    return song


# ---------------------------------------------------------------------------
# Control files (CM6 / MTD / GSD -> SysEx), port of rcm_ctrl_converter.js
# ---------------------------------------------------------------------------
def _roland_sysex(payload, model_id, addr_h, addr_m, addr_l):
    body = bytes([addr_h, addr_m, addr_l]) + bytes(payload)
    return bytes([0xF0, 0x41, 0x10, model_id, 0x12]) + body + bytes(
        [model._roland_checksum(body), 0xF7])


_CM6_POS = {
    "MTD": {
        "la": {"SystemArea": 0x0080, "PatchTempArea": 0x00A0,
               "RhythmSetupTemp": 0x0130, "TimbreTempArea": 0x0230,
               "PatchMemory": 0x09E0, "TimbreMemory": 0x0FE0},
        "pcm": None, "total": 0x4FE0,
    },
    "CM6": {
        "la": {"SystemArea": 0x0080, "PatchTempArea": 0x00A0,
               "RhythmSetupTemp": 0x0130, "RhythmSetupTemp2": 0x0230,
               "TimbreTempArea": 0x0284, "PatchMemory": 0x0A34,
               "TimbreMemory": 0x0E34},
        "pcm": {"PatchTempArea": 0x4E34, "PatchMemory": 0x4EB2,
                "SystemArea": 0x5832},
        "total": 0x5843,
    },
}


def convert_cm6_to_sysex(buf: bytes, kind: str):
    """kind is 'CM6' or 'MTD'. Returns a list of SysEx bytes, or None."""
    pos = _CM6_POS[kind]
    if (not buf or len(buf) < pos["total"]
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x10:0x12].startswith(b"R ")):
        return None
    id_str = buf[0x12:0x1A]
    if not (id_str.startswith(b"MT-32") or id_str.startswith(b"CM-64")):
        return None
    la = pos["la"]
    sysexs = []

    def push(data, ah, am, al):
        sysexs.append(_roland_sysex(data, 0x16, ah, am, al))

    push(buf[la["SystemArea"]:la["SystemArea"] + 0x17], 0x10, 0x00, 0x00)
    for i in range(64):
        idx = la["TimbreMemory"] + i * 0x100
        push(buf[idx:idx + 0xF6], 0x08, i * 2, 0x00)
    push(buf[la["RhythmSetupTemp"]:la["RhythmSetupTemp"] + 0x4 * 64],
         0x03, 0x01, 0x10)
    if "RhythmSetupTemp2" in la:
        push(buf[la["RhythmSetupTemp2"]:la["RhythmSetupTemp2"] + 0x4 * 21],
             0x03, 0x03, 0x10)
    push(buf[la["PatchTempArea"]:la["PatchTempArea"] + 0x10 * 9],
         0x03, 0x00, 0x00)
    for i in range(8):
        addr = i * 0xF6
        idx = la["TimbreTempArea"] + addr
        push(buf[idx:idx + 0xF6], 0x04, addr >> 7, addr & 0x7F)
    for i in range(8):
        idx = la["PatchMemory"] + i * 0x8 * 16
        push(buf[idx:idx + 0x8 * 16], 0x05, i, 0x00)
    pcm = pos["pcm"]
    if pcm:
        push(buf[pcm["PatchTempArea"]:pcm["PatchTempArea"] + 0x15 * 6],
             0x50, 0x00, 0x00)
        for i in range(16):
            addr = i * 0x13 * 8
            idx = pcm["PatchMemory"] + addr
            push(buf[idx:idx + 0x13 * 8], 0x51, addr >> 7, addr & 0x7F)
        push(buf[pcm["SystemArea"]:pcm["SystemArea"] + 0x11], 0x52, 0x00, 0x00)
    return sysexs


def _nibblize(values):
    out = []
    for v in values:
        out.append((v >> 4) & 0x0F)
        out.append(v & 0x0F)
    return out


def convert_gsd_to_sysex(buf: bytes):
    """Port of rcm2smf convertGsdToSysEx. Returns list of SysEx or None."""
    if (not buf or len(buf) < 0x0A6A
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x0E:0x1C].startswith(b"GS CONTROL 1.0")):
        return None
    sysexs = []

    def gs(data, ah, am, al):
        return _roland_sysex(data, 0x42, ah, am, al)

    sysexs.append(gs(buf[0x20:0x24], 0x40, 0x00, 0x00))
    for i in range(3):
        sysexs.append(gs([buf[0x24 + i]], 0x40, 0x00, 0x04 + i))
    for i in range(7):
        sysexs.append(gs([buf[0x27 + i]], 0x40, 0x01, 0x30 + i))
    for i in range(8):
        sysexs.append(gs([buf[0x2E + i]], 0x40, 0x01, 0x38 + i))
    voice_idx = [0x04F9, 0x00AF, 0x0129, 0x01A3, 0x021D, 0x0297, 0x0311, 0x038B,
                 0x0405, 0x047F, 0x0573, 0x05ED, 0x0667, 0x06E1, 0x075B, 0x07D5]
    sysexs.append(gs([buf[e] for e in voice_idx], 0x40, 0x01, 0x10))

    def patch_sysexs(data):
        nibbles = []
        nibbles += _nibblize([data[0x00], data[0x01]])
        rx_offsets = [0x0A, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x12,
                      0x11, 0x10, 0x0F, 0x0E, 0x0D, 0x0C, 0x0B, 0x09]
        for i, offset in enumerate(rx_offsets):
            bit = data[offset] & 0x01
            if i % 4 == 0:
                nibbles.append(bit << 3)
            else:
                nibbles[-1] |= bit << (3 - (i % 4))
        nibbles += _nibblize([data[0x02]])
        nibbles.append(((data[0x13] & 0x01) << 3) | ((data[0x15] & 0x03) << 1)
                       | (0x01 if data[0x15] > 0 else 0x00))
        nibbles.append(data[0x14] & 0x03)
        nibbles += _nibblize([data[0x16]])
        nibbles += [data[0x17] & 0x0F, data[0x18] & 0x0F]
        for off in (0x19, 0x1C, 0x1A, 0x1B, 0x1D, 0x1E):
            nibbles += _nibblize([data[off]])
        nibbles += _nibblize(list(data[0x21:0x2B]))
        nibbles += [0, 0, 0, 0]
        nibbles += _nibblize(list(data[0x2B:0x37]))
        nibbles += _nibblize(list(data[0x1F:0x21]))
        for i in range(6):
            idx = 0x37 + i * 11
            middle = 0x40 if i in (2, 3) else 0x00
            nibbles += _nibblize(list(data[idx:idx + 3]) + [middle]
                                 + list(data[idx + 3:idx + 11]))
        return nibbles

    part_order = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 10, 11, 12, 13, 14, 15]
    for i in range(16):
        idx = 0x0036 + i * 0x7A
        data = buf[idx:idx + 0x7A]
        addr = 0x90 + 0xE0 * part_order[i]
        nibbles = patch_sysexs(data)
        for half in range(2):
            sysexs.append(gs(nibbles[half * 128:(half + 1) * 128],
                             0x48, (addr >> 7) + half, addr & 0x7F))

    for i in range(2):
        idx = 0x07D6 + i * 0x14C
        data = buf[idx:idx + 0x148]
        groups = [[0] * 128 for _ in range(4)]
        for j, c in enumerate(data):
            groups[j % 4][27 + j // 4] = c
        level, panpot, reverb, chorus = groups
        for values, base in ((level, 0x02), (panpot, 0x06),
                             (reverb, 0x08), (chorus, 0x0A)):
            sysexs.append(gs(_nibblize(values[:64]), 0x49, base + i * 0x10, 0x00))
            sysexs.append(gs(_nibblize(values[64:]), 0x49, base + 1 + i * 0x10, 0x00))
    return sysexs


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def parse_gsd_part_tones(buf: bytes):
    """Per-part tone numbers from a GSD file: {channel: tone}.

    Each 0x7A-byte part block holds the tone (program) number at
    offset 1; the blocks are stored in the part order used by
    convert_gsd_to_sysex, where part 0 is the rhythm part
    (channel 10).  Returns None for an invalid GSD buffer."""
    if (not buf or len(buf) < 0x0A6A
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x0E:0x1C].startswith(b"GS CONTROL 1.0")):
        return None
    part_order = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 10, 11, 12, 13, 14, 15]
    tones = {}
    for i in range(16):
        n = part_order[i]  # GS address part number: 0 is part 10 (CH10)
        ch = 9 if n == 0 else (n - 1 if n < 10 else n)
        tones[ch] = buf[0x0036 + i * 0x7A + 1]
    return tones


def parse_gsd_part_bends(buf: bytes):
    """Per-part pitch bend ranges from a GSD file: {channel: semis}.

    The BEND controller block is the second 11-byte block in each
    part patch (file offset 0x42 within the block); its first byte
    is the bend range stored as 64 + semitones (66 = +2 default,
    76 = +12).  Returns None for an invalid GSD buffer."""
    if (not buf or len(buf) < 0x0A6A
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x0E:0x1C].startswith(b"GS CONTROL 1.0")):
        return None
    part_order = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 10, 11, 12, 13, 14, 15]
    bends = {}
    for i in range(16):
        n = part_order[i]  # GS address part number: 0 is part 10 (CH10)
        ch = 9 if n == 0 else (n - 1 if n < 10 else n)
        bends[ch] = max(0, min(24, buf[0x0036 + i * 0x7A + 0x42] - 64))
    return bends


def parse_gsd_part_params(buf: bytes):
    """Full per-part parameters from a GSD file: {channel: dict}.

    FluidSynth ignores bulk .GSD SysEx dumps, so we extract the patch
    parameters directly from each 0x7A-byte part block:
      0x00 bank_msb, 0x01 program, 0x19 volume (CC7), 0x1C pan (CC10;
      0 means Random in GS and is normalized to 64), 0x21 chorus (CC93),
      0x22 reverb (CC91), 0x42 bend (64 + semitones).
    Returns None for an invalid GSD buffer."""
    if (not buf or len(buf) < 0x0A6A
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x0E:0x1C].startswith(b"GS CONTROL 1.0")):
        return None
    part_order = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 10, 11, 12, 13, 14, 15]
    params = {}
    for i in range(16):
        n = part_order[i]  # GS address part number: 0 is part 10 (CH10)
        ch = 9 if n == 0 else (n - 1 if n < 10 else n)
        off = 0x0036 + i * 0x7A
        raw_pan = buf[off + 0x1C] & 0x7F
        params[ch] = {
            "bank_msb": buf[off + 0x00] & 0x7F,
            "program": buf[off + 0x01] & 0x7F,
            "volume": buf[off + 0x19] & 0x7F,
            "pan": 64 if raw_pan == 0 else raw_pan,
            "chorus": buf[off + 0x21] & 0x7F,
            "reverb": buf[off + 0x22] & 0x7F,
            "bend": max(0, min(24, buf[off + 0x42] - 64)),
        }
    return params


def parse_cm6_part_params(buf: bytes, kind: str = "CM6"):
    """Per-part patch parameters from a CM6 or MTD file: {channel: dict}.

    Reads the 9 MIDI channel assignments from SystemArea (+0x0D..+0x15;
    values >= 16 mean OFF) and the corresponding 16-byte records from
    PatchTempArea: grp, num, program (grp*64+num for grp 0/1), bend,
    reverb_on, level (0..100), and pan (0..14, reversed vs GM).
    Returns None for an invalid buffer."""
    pos = _CM6_POS.get(kind)
    if (pos is None or not buf or len(buf) < pos["total"]
            or not buf[0x00:0x0D].startswith(b"COME ON MUSIC")
            or not buf[0x10:0x12].startswith(b"R ")):
        return None
    id_str = buf[0x12:0x1A]
    if not (id_str.startswith(b"MT-32") or id_str.startswith(b"CM-64")):
        return None
    la = pos["la"]
    sa = la["SystemArea"]
    pa = la["PatchTempArea"]
    params = {}
    for p in range(9):
        ch = buf[sa + 0x0D + p]
        if ch >= 16:
            continue
        rec = buf[pa + p * 16:pa + (p + 1) * 16]
        grp = int(rec[0])
        num = int(rec[1])
        prog = (grp * 64 + num) if grp in (0, 1) else None
        params[int(ch)] = {
            "grp": grp,
            "num": num,
            "program": prog,
            "bend": max(0, min(24, int(rec[4]))),
            "reverb_on": bool(rec[6] & 1),
            "level": int(rec[8]),
            "pan": int(rec[9]),
        }
    return params


def _find_control_file(song_dir: bytes, raw_name: bytes):
    """Find a control file in song_dir (bytes path) for a header name.

    Tries, in order: the exact header bytes, a CP932-decoded/UTF-8-encoded
    form, and a case-insensitive match.  Returns (path_bytes, how) or
    (None, None).
    """
    try:
        entries = os.listdir(song_dir)
    except OSError:
        return None, None
    if raw_name in entries:
        return os.path.join(song_dir, raw_name), "exact"
    try:
        utf8_name = raw_name.decode("cp932").encode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        utf8_name = None
    if utf8_name and utf8_name in entries:
        return os.path.join(song_dir, utf8_name), "cp932->utf8"
    lowered = raw_name.lower()
    for entry in entries:
        if entry.lower() == lowered:
            return os.path.join(song_dir, entry), "case-insensitive"
    return None, None


def _load_control_files(song: Song, song_path: bytes):
    song_dir = os.path.dirname(song_path)
    for kind in ("CM6", "GSD", "GSD2"):
        raw_name = song.ctrl_names.get(kind)
        if not raw_name:
            continue
        path, how = _find_control_file(song_dir, raw_name)
        disp = raw_name.decode("cp932", errors="replace")
        if path is None:
            song.warnings.append(
                f"Control file not found: {disp} (continuing without it)")
            continue
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            song.warnings.append(f"Control file unreadable: {disp}: {exc}")
            continue
        cm6_kind = None
        if kind == "CM6":
            sysexs = convert_cm6_to_sysex(data, "CM6")
            if sysexs is not None:
                cm6_kind = "CM6"
            else:
                sysexs = convert_cm6_to_sysex(data, "MTD")
                if sysexs is not None:
                    cm6_kind = "MTD"
        else:
            sysexs = convert_gsd_to_sysex(data)
        if sysexs is None:
            song.warnings.append(
                f"Control file is not a valid {kind} file: {disp} (ignored)")
            continue
        song.ctrl_sysex[kind] = sysexs
        song.ctrl_raw[kind] = bytearray(data)
        song.ctrl_paths[kind] = os.fsdecode(path)
        song.ctrl_dirty[kind] = False
        if kind == "CM6" and cm6_kind is not None:
            cparams = parse_cm6_part_params(data, cm6_kind)
            if cparams:
                song.cm6_part_params = cparams
        if kind in ("GSD", "GSD2"):
            if not song.gsd_part_tones:
                tones = parse_gsd_part_tones(data)
                if tones:
                    song.gsd_part_tones = tones
            if not song.gsd_part_bends:
                bends = parse_gsd_part_bends(data)
                if bends:
                    song.gsd_part_bends = bends
            if not song.gsd_part_params:
                gparams = parse_gsd_part_params(data)
                if gparams:
                    song.gsd_part_params = gparams
        if how != "exact":
            song.warnings.append(
                f"Control file {disp} matched by {how} lookup: "
                f"{os.path.basename(path).decode('utf-8', errors='replace')}")


def load_file(path, *, normalize_tb: bool = True) -> Song:
    """Load an RCP/R36/G36 file.  `path` may be str or bytes."""
    path_b = os.fsencode(path)
    with open(path_b, "rb") as fh:
        buf = fh.read()
    song = parse_rcp(buf) or parse_g36(buf)
    if song is None:
        raise RcmError("Not a Recomposer file (RCP/R36/G36 header not found)")
    song.source_path = os.fsdecode(path_b)
    song.source_time_base = int(song.time_base)
    song.tempo = float(song.tempo)
    event_len = 6 if song.is_g else 4
    try:
        for track in song.tracks:
            track.extracted_events = model.extract_events(
                track.raw_events, song.time_base, event_len, song.warnings)
            track.measures = model.split_measures(track.extracted_events)
    except RcmError as exc:
        exc.warnings = list(song.warnings)
        raise
    _load_control_files(song, path_b)
    format_project.load_sidecar(song, song.source_path)
    if normalize_tb and song.time_base != model.INTERNAL_TIME_BASE:
        model.rescale_song_time_base(song, model.INTERNAL_TIME_BASE)
    if song.time_base > 48:
        song.is_g = True
    format_project.apply_pending_st_shift_ext(song)
    return song

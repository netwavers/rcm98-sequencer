"""Non-destructive GSD / CM6 / MTD control-file editor, DT1 SysEx & Bake-to-Track.

Keeps raw file bytes in ``song.ctrl_raw[kind]`` (``bytearray``) so untouched
reserved bytes and complex LA Timbre partials survive round-trip save 100%
byte-for-byte.  Every mutation calls :func:`sync_ctrl_to_song` to regenerate
``ctrl_sysex``, ``gsd_part_*``, and ``cm6_part_params`` so playback, offline
rendering, and track-screen PRG / BEND displays update immediately.

Also provides :func:`bake_ctrl_to_song` ("SysEx展開") to convert the active
control file into minimal-diff individual Roland DT1 SysEx (``TR_EXCL``) plus
initial per-channel PC/CC/RPN events embedded in the song itself, detaching
the external ``.gsd`` / ``.cm6`` reference for single-file ``.g36`` / ``.mid``
portability.
"""

from __future__ import annotations

import os
from typing import Any

from . import format_rcp, model, mt32gm
from .instnames import MT32_NAMES

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
GSD_SIZE = 0x0A71       # 2673 bytes (full GS Control 1.0)
GSD_MIN_SIZE = 0x0A6A   # 2666 bytes (end of Drum Map 2; rescues 2670B GRAD95.GSD)
GSD_PART_BASE = 0x0036
GSD_PART_SIZE = 0x7A
GSD_DRUM_BASE = (0x07D6, 0x0922)
GSD_DRUM_LEN = 0x148    # 82 notes (27..108) * 4 bytes

CM6_SIZE = 0x5849       # 22601 bytes (CM-64 = LA + PCM)
MTD_SIZE = 0x4FE0       # 20448 bytes (MT-32 = LA only)

# File part index i (0..15) -> GS SysEx address part nibble (0 = CH10 rhythm)
GSD_PART_ORDER = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 10, 11, 12, 13, 14, 15]

GSD_REVERB_MACROS = [
    "Room 1", "Room 2", "Room 3", "Hall 1",
    "Hall 2", "Plate", "Delay", "Pan Delay",
]
GSD_CHORUS_MACROS = [
    "Chorus 1", "Chorus 2", "Chorus 3", "Chorus 4",
    "FB Chorus", "Flanger", "Short Dly", "ShortDlyFB",
]
GSD_RHYTHM_MODES = ["OFF", "MAP1", "MAP2"]
GSD_ASSIGN_MODES = ["SINGLE", "LIMITED", "MULTI"]

CM6_REVERB_MODES = ["Room", "Hall", "Plate", "Tap Delay"]
CM6_TIMBRE_GROUPS = ["A", "B", "MEM", "RHY"]

_GS_RESET = bytes([0xF0, 0x41, 0x10, 0x42, 0x12, 0x40, 0x00, 0x7F, 0x00, 0x41, 0xF7])

_SC55_FACTORY_DRUM_MAP = bytes.fromhex(
    "4f317f7f6b317f7f57363f3f5b363f3f73403f3f7f36000067403f3f67403f3f"
    "7f4020207f4020207f407f7f7f407f7f63367f7f7f407f7f7f227f7f7b541f1f"
    "7f2e7f7f575420207f3a7f7f77541f1f7f467f7f7f527f7f7f547f7f7f5e7f7f"
    "782c7f7f6f2c7f7f632c7f7f774a3f3f53367f7f73543f3f7f2c7f7f691d7f7f"
    "782c7f7f7f635f5f7f635f5f63277f7f6b277f7f7b2c5f5f63547f7f63547f7f"
    "631d6464631d64645f1d3f3f69183f3f4f637f7f53637f7f6b5e3f3f6f5e3f3f"
    "6e545f5f6b635f5f6b635f5f532c7f7f572c7f7f5f185f5f5f2c7f7f7b5e3f3f"
    "77637f7f7b687f7f7b225f5f7f2c5f5f7f2c5f5f7f4000007f4000007f400000"
    "7f4000007f4000007f4000007f4000007f4000007f4000007f4000007f400000"
    "7f4000007f4000007f4000007f4000007f4000007f4000007f4000007f400000"
    "7f4000007f400000"
)


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(val)))


def gsd_part_to_ch(part_idx: int) -> int:
    """File part index 0..15 -> 0-based MIDI channel (part_idx 9 -> ch 9 / CH10)."""
    return _clamp(part_idx, 0, 15)


def ch_to_gsd_part(ch: int) -> int:
    """0-based MIDI channel 0..15 -> file part index."""
    return _clamp(ch, 0, 15)


def _gs_dt1(addr_h: int, addr_m: int, addr_l: int, data) -> bytes:
    body = bytes([addr_h & 0x7F, addr_m & 0x7F, addr_l & 0x7F]) + bytes(
        b & 0x7F for b in data
    )
    return bytes([0xF0, 0x41, 0x10, 0x42, 0x12]) + body + bytes(
        [model._roland_checksum(body), 0xF7]
    )


def _mt32_dt1(addr_h: int, addr_m: int, addr_l: int, data) -> bytes:
    body = bytes([addr_h & 0x7F, addr_m & 0x7F, addr_l & 0x7F]) + bytes(
        b & 0x7F for b in data
    )
    return bytes([0xF0, 0x41, 0x10, 0x16, 0x12]) + body + bytes(
        [model._roland_checksum(body), 0xF7]
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def is_valid_gsd(buf) -> bool:
    return (
        bool(buf)
        and len(buf) >= GSD_MIN_SIZE
        and bytes(buf[0x00:0x0D]).startswith(b"COME ON MUSIC")
        and bytes(buf[0x0E:0x1C]).startswith(b"GS CONTROL 1.0")
    )


def detect_cm6_kind(buf) -> str | None:
    if (
        not buf
        or not bytes(buf[0x00:0x0D]).startswith(b"COME ON MUSIC")
        or not bytes(buf[0x10:0x12]).startswith(b"R ")
    ):
        return None
    id_str = bytes(buf[0x12:0x1A])
    if not (id_str.startswith(b"MT-32") or id_str.startswith(b"CM-64")):
        return None
    if len(buf) >= format_rcp._CM6_POS["CM6"]["total"]:
        return "CM6"
    if len(buf) >= format_rcp._CM6_POS["MTD"]["total"]:
        return "MTD"
    return None


def _resolve_cm6_kind(buf, kind: str | None = None) -> str:
    if kind in ("CM6", "MTD"):
        return kind
    detected = detect_cm6_kind(buf)
    if detected is None:
        raise model.RcmError("Invalid CM6/MTD control file buffer")
    return detected


# ---------------------------------------------------------------------------
# Factory Init templates
# ---------------------------------------------------------------------------
def new_gsd_bytes() -> bytearray:
    """Return a valid 2673-byte (0x0A71) SC-55 Init GSD buffer."""
    buf = bytearray(GSD_SIZE)
    hdr = b"COME ON MUSIC\x00GS CONTROL 1.0\x00\x00\x00\x00"
    buf[0x00:0x20] = hdr
    # Master Tune (440.0 Hz = 0x0400 nibbles)
    buf[0x20:0x24] = bytes([0, 4, 0, 0])
    # Master Vol=127, Key=0 (64), Pan=C (64)
    buf[0x24:0x27] = bytes([127, 64, 64])
    # Reverb: Hall 2 (macro=4, char=4, pre_lpf=0, level=64, time=64, delay_fb=0, send_cho=0)
    buf[0x27:0x2E] = bytes([4, 4, 0, 64, 64, 0, 0])
    # Chorus: Chorus 3 (macro=2, pre_lpf=0, level=64, fb=8, delay=80, rate=3, depth=19, send_rev=0)
    buf[0x2E:0x36] = bytes([2, 0, 64, 8, 80, 3, 19, 0])

    default_rsv = [2, 2, 2, 2, 2, 2, 2, 2, 2, 6, 0, 0, 0, 0, 0, 0]
    mod_block = bytes([0x40, 0x40, 0x40, 0x00, 0x0A, 0x00, 0x00, 0x40, 0x00, 0x00, 0x00])
    bend_block = bytes([0x42, 0x40, 0x40, 0x40, 0x00, 0x00, 0x00, 0x40, 0x00, 0x00, 0x00])
    ctrl_block = bytes([0x40, 0x40, 0x40, 0x40, 0x00, 0x00, 0x00, 0x40, 0x00, 0x00, 0x00])

    for i in range(16):
        off = GSD_PART_BASE + i * GSD_PART_SIZE
        buf[off + 0x00] = 0          # bank_msb
        buf[off + 0x01] = 0          # program
        buf[off + 0x02] = i          # rx_ch
        for j in range(0x03, 0x13):
            buf[off + j] = 1         # rx switches ON
        buf[off + 0x13] = 1          # mono_poly (1=POLY)
        buf[off + 0x14] = 0 if i == 9 else 1  # assign_mode
        buf[off + 0x15] = 1 if i == 9 else 0  # rhythm_mode (MAP1 on CH10)
        buf[off + 0x16] = 64         # key_shift (0)
        buf[off + 0x17] = 0x08       # fine tune MSB nibble
        buf[off + 0x18] = 0x00       # fine tune LSB nibble
        buf[off + 0x19] = 100        # volume
        buf[off + 0x1A] = 64         # vel_depth
        buf[off + 0x1B] = 64         # vel_offset
        buf[off + 0x1C] = 64         # pan (C)
        buf[off + 0x1D] = 0          # key_low
        buf[off + 0x1E] = 127        # key_high
        buf[off + 0x1F] = 0x10       # cc1
        buf[off + 0x20] = 0x11       # cc2
        buf[off + 0x21] = 0          # chorus
        buf[off + 0x22] = 40         # reverb
        for j in range(0x23, 0x37):
            buf[off + j] = 64        # Tone Modify (8B) + Scale Tuning (12B)
        buf[off + 0x37:off + 0x42] = mod_block
        buf[off + 0x42:off + 0x4D] = bend_block
        for b_idx in range(4):
            b_off = off + 0x4D + b_idx * 11
            buf[b_off:b_off + 11] = ctrl_block
        buf[off + 0x79] = default_rsv[i]

    # Drum Map 1 & 2 (SC-55 factory default, 82 notes x 4B: lvl, pan, rev, cho)
    for base in GSD_DRUM_BASE:
        buf[base:base + GSD_DRUM_LEN] = _SC55_FACTORY_DRUM_MAP

    # Trailing header/footer marker
    buf[0x0A6A:0x0A71] = bytes([0, 0, 0, 0, 0, 32, 64])
    return buf


def new_cm6_bytes() -> bytearray:
    """Return a valid 22601-byte (0x5849) CM-64 Init CM6 buffer."""
    buf = bytearray(CM6_SIZE)
    buf[0x00:0x20] = b"COME ON MUSIC\x00\x00\x00R CM-64   \x03\x00J\x00\x05\x03"
    buf[0x20:0x40] = bytes([
        0x03, 0x0A, 0x06, 0x04, 0x03, 0x00, 0x00, 0x00,
        0x06, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
        0x08, 0x09, 0x64, 0x01, 0x04, 0x07, 0x00, 0x30,
        0x08, 0x01, 0x1F, 0x07, 0x01, 0x0E, 0x08, 0x00,
    ])
    buf[0x40:0x80] = b" " * 64

    # LA SystemArea (0x80..0x96, 23 bytes)
    la_sa = 0x0080
    buf[la_sa + 0] = 64  # master tune (440.0 Hz)
    buf[la_sa + 1] = 0   # rev mode (Room)
    buf[la_sa + 2] = 5   # rev time
    buf[la_sa + 3] = 3   # rev level
    buf[la_sa + 4:la_sa + 13] = bytes([3, 4, 3, 4, 3, 3, 3, 3, 6])  # sum=32
    buf[la_sa + 13:la_sa + 22] = bytes([1, 2, 3, 4, 5, 6, 7, 8, 9])  # CH 2..10
    buf[la_sa + 22] = 100  # master vol

    # Mirror initial patches for 9 LA parts (0x97..0x9F)
    init_progs = [68, 48, 95, 78, 41, 3, 110, 122, 0]
    buf[0x97:0xA0] = bytes(init_progs)

    # LA PatchTemp (0xA0..0x12F, 9 x 16B)
    la_pa = 0x00A0
    for p, prog in enumerate(init_progs):
        off = la_pa + p * 16
        buf[off:off + 16] = bytes([
            prog // 64, prog % 64, 24, 50, 12, 0, 1, 0,
            100, 7, 0, 127, 0, 0, 0, 0,
        ])

    # LA RhythmSetupTemp (0x130, 64 x 4B) + Temp2 (0x230, 21 x 4B)
    for k in range(64):
        off = 0x0130 + k * 4
        buf[off:off + 4] = bytes([127, 100, 7, 1])
    for k in range(21):
        off = 0x0230 + k * 4
        buf[off:off + 4] = bytes([127, 100, 7, 1])

    # LA TimbreTemp (0x284, 8 x 246B)
    for p in range(8):
        off = 0x0284 + p * 0xF6
        nm = MT32_NAMES[init_progs[p]].encode("ascii", errors="replace")[:10].ljust(10, b" ")
        buf[off:off + 10] = nm

    # LA PatchMemory (0xA34, 128 x 8B)
    for i in range(128):
        off = 0x0A34 + i * 8
        buf[off:off + 8] = bytes([i // 64, i % 64, 24, 50, 12, 0, 1, 0])

    # LA TimbreMemory (0xE34, 64 x 256B)
    for i in range(64):
        off = 0x0E34 + i * 0x100
        nm = f"USER - {128 + i:<3}".encode("ascii")[:10].ljust(10, b" ")
        buf[off:off + 10] = nm

    # PCM PatchTemp (0x4E34, 6 x 21B)
    for p in range(6):
        off = 0x4E34 + p * 21
        buf[off:off + 21] = bytes([
            0, 0, 12, 50, 12, 0, 127, 0, 1, 15, 64, 64, 50, 0, 0, 0, 2, 4, 12, 64, 100,
        ])

    # PCM PatchMemory (0x4EB2, 128 x 19B)
    for i in range(128):
        off = 0x4EB2 + i * 19
        buf[off:off + 19] = bytes([
            0, i & 0x7F, 12, 50, 12, 0, 127, 0, 1, 15, 64, 64, 50, 0, 0, 0, 2, 4, 12,
        ])

    # PCM SystemArea (0x5832, 17B)
    buf[0x5832:0x5843] = bytes([
        64, 0, 5, 3, 5, 5, 5, 5, 5, 6, 10, 11, 12, 13, 14, 15, 100,
    ])
    # PCM initial programs mirror (0x5843..0x5848)
    buf[0x5843:0x5849] = bytes([0, 0, 0, 0, 0, 0])
    return buf


# ---------------------------------------------------------------------------
# GSD Accessors
# ---------------------------------------------------------------------------
_GSD_SYS_OFFSETS = {
    "master_vol": (0x24, 0, 127),
    "master_key": (0x25, 40, 88),      # 64 = 0 semis
    "master_pan": (0x26, 1, 127),      # 64 = C
    "rev_macro": (0x27, 0, 7),
    "rev_char": (0x28, 0, 7),
    "rev_pre_lpf": (0x29, 0, 7),
    "rev_level": (0x2A, 0, 127),
    "rev_time": (0x2B, 0, 127),
    "rev_delay_fb": (0x2C, 0, 127),
    "rev_send_cho": (0x2D, 0, 127),
    "cho_macro": (0x2E, 0, 7),
    "cho_pre_lpf": (0x2F, 0, 7),
    "cho_level": (0x30, 0, 127),
    "cho_fb": (0x31, 0, 127),
    "cho_delay": (0x32, 0, 127),
    "cho_rate": (0x33, 0, 127),
    "cho_depth": (0x34, 0, 127),
    "cho_send_rev": (0x35, 0, 127),
}

_GSD_PART_FIELDS = {
    "bank_msb": (0x00, 0, 127),
    "program": (0x01, 0, 127),
    "rx_ch": (0x02, 0, 16),            # 16 = OFF
    "mono_poly": (0x13, 0, 1),         # 0=MONO, 1=POLY
    "assign_mode": (0x14, 0, 2),
    "rhythm_mode": (0x15, 0, 2),       # 0=OFF, 1=MAP1, 2=MAP2
    "key_shift": (0x16, 40, 88),       # 64 = 0 semis
    "volume": (0x19, 0, 127),
    "vel_depth": (0x1A, 0, 127),
    "vel_offset": (0x1B, 0, 127),
    "pan": (0x1C, 0, 127),             # 0=RND, 64=C
    "key_low": (0x1D, 0, 127),
    "key_high": (0x1E, 0, 127),
    "cc1": (0x1F, 0, 127),
    "cc2": (0x20, 0, 127),
    "chorus": (0x21, 0, 127),
    "reverb": (0x22, 0, 127),
    "vib_rate": (0x23, 14, 114),       # 64 = 0
    "vib_depth": (0x24, 14, 114),
    "tvf_cutoff": (0x25, 14, 114),
    "tvf_res": (0x26, 14, 114),
    "env_attack": (0x27, 14, 114),
    "env_decay": (0x28, 14, 114),
    "env_release": (0x29, 14, 114),
    "vib_delay": (0x2A, 14, 114),
    "voice_reserve": (0x79, 0, 24),
}


def gsd_get_system(buf) -> dict[str, Any]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    out: dict[str, Any] = {
        "master_tune": [int(buf[0x20 + i]) & 0x0F for i in range(4)],
    }
    for key, (off, _lo, _hi) in _GSD_SYS_OFFSETS.items():
        val = int(buf[off]) & 0x7F
        if key == "master_key":
            val = val - 64
        out[key] = val
    return out


def gsd_set_system(buf: bytearray, **kwargs) -> list[str]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    changed: list[str] = []
    for key, raw in kwargs.items():
        if key == "master_tune":
            vals = list(raw)
            if len(vals) == 4:
                for i, v in enumerate(vals):
                    buf[0x20 + i] = _clamp(v, 0, 15)
                changed.append(key)
            continue
        spec = _GSD_SYS_OFFSETS.get(key)
        if spec is None:
            continue
        off, lo, hi = spec
        v = int(raw)
        if key == "master_key":
            v = v + 64
        v = _clamp(v, lo, hi)
        if buf[off] != v:
            buf[off] = v
            changed.append(key)
    return changed


def gsd_get_part(buf, part_idx: int) -> dict[str, Any]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    pi = _clamp(part_idx, 0, 15)
    off = GSD_PART_BASE + pi * GSD_PART_SIZE
    out: dict[str, Any] = {
        "part": pi + 1,
        "ch": gsd_part_to_ch(pi),
        "gs_part": GSD_PART_ORDER[pi],
    }
    for key, (poff, _lo, _hi) in _GSD_PART_FIELDS.items():
        val = int(buf[off + poff]) & 0x7F
        if key in ("key_shift", "vib_rate", "vib_depth", "tvf_cutoff",
                   "tvf_res", "env_attack", "env_decay", "env_release", "vib_delay"):
            val = val - 64
        out[key] = val
    out["bend"] = _clamp(int(buf[off + 0x42]) - 64, 0, 24)
    return out


def gsd_set_part(buf: bytearray, part_idx: int, **kwargs) -> list[str]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    pi = _clamp(part_idx, 0, 15)
    off = GSD_PART_BASE + pi * GSD_PART_SIZE
    changed: list[str] = []
    for key, raw in kwargs.items():
        if key == "bend":
            v = _clamp(raw, 0, 24) + 64
            if buf[off + 0x42] != v:
                buf[off + 0x42] = v
                changed.append(key)
            continue
        spec = _GSD_PART_FIELDS.get(key)
        if spec is None:
            continue
        poff, lo, hi = spec
        v = int(raw)
        if key in ("key_shift", "vib_rate", "vib_depth", "tvf_cutoff",
                   "tvf_res", "env_attack", "env_decay", "env_release", "vib_delay"):
            v = v + 64
        v = _clamp(v, lo, hi)
        if buf[off + poff] != v:
            buf[off + poff] = v
            changed.append(key)
    return changed


def gsd_voice_reserve_total(buf) -> int:
    if not is_valid_gsd(buf):
        return 0
    return sum(int(buf[GSD_PART_BASE + i * GSD_PART_SIZE + 0x79]) & 0x7F for i in range(16))


def gsd_get_drum(buf, map_idx: int, note: int) -> dict[str, int]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    mi = _clamp(map_idx, 0, 1)
    nn = _clamp(note, 27, 108)
    doff = GSD_DRUM_BASE[mi] + (nn - 27) * 4
    return {
        "map": mi + 1,
        "note": nn,
        "level": int(buf[doff + 0]) & 0x7F,
        "pan": int(buf[doff + 1]) & 0x7F,
        "reverb": int(buf[doff + 2]) & 0x7F,
        "chorus": int(buf[doff + 3]) & 0x7F,
    }


def gsd_set_drum(buf: bytearray, map_idx: int, note: int, **kwargs) -> list[str]:
    if not is_valid_gsd(buf):
        raise model.RcmError("Invalid GSD buffer")
    mi = _clamp(map_idx, 0, 1)
    nn = _clamp(note, 27, 108)
    doff = GSD_DRUM_BASE[mi] + (nn - 27) * 4
    fmap = {"level": 0, "pan": 1, "reverb": 2, "chorus": 3}
    changed: list[str] = []
    for key, raw in kwargs.items():
        idx = fmap.get(key)
        if idx is None:
            continue
        v = _clamp(raw, 0, 127)
        if buf[doff + idx] != v:
            buf[doff + idx] = v
            changed.append(key)
    return changed


# ---------------------------------------------------------------------------
# CM6 / MTD Accessors
# ---------------------------------------------------------------------------
def cm6_get_timbre_name(buf, mem_idx: int, kind: str | None = None) -> str:
    k = _resolve_cm6_kind(buf, kind)
    pos = format_rcp._CM6_POS[k]["la"]
    mi = _clamp(mem_idx, 0, 63)
    off = pos["TimbreMemory"] + mi * 0x100
    return bytes(buf[off:off + 10]).decode("ascii", errors="replace")


def cm6_set_timbre_name(buf: bytearray, mem_idx: int, name: str, kind: str | None = None) -> str:
    k = _resolve_cm6_kind(buf, kind)
    pos = format_rcp._CM6_POS[k]["la"]
    mi = _clamp(mem_idx, 0, 63)
    off = pos["TimbreMemory"] + mi * 0x100
    enc = (name or "").encode("ascii", errors="replace")[:10].ljust(10, b" ")
    buf[off:off + 10] = enc
    return enc.decode("ascii", errors="replace")


def cm6_get_system(buf, kind: str | None = None) -> dict[str, Any]:
    k = _resolve_cm6_kind(buf, kind)
    sa = format_rcp._CM6_POS[k]["la"]["SystemArea"]
    comment = bytes(buf[0x40:0x80]).decode("cp932", errors="replace").rstrip(" \x00")
    return {
        "kind": k,
        "comment": comment,
        "master_tune": int(buf[sa + 0]) & 0x7F,
        "rev_mode": int(buf[sa + 1]) & 0x03,
        "rev_time": int(buf[sa + 2]) & 0x07,
        "rev_level": int(buf[sa + 3]) & 0x07,
        "partial_reserve": [int(buf[sa + 4 + i]) & 0x7F for i in range(9)],
        "midi_ch": [int(buf[sa + 13 + i]) & 0x7F for i in range(9)],
        "master_vol": int(buf[sa + 22]) & 0x7F,
    }


def cm6_set_system(buf: bytearray, kind: str | None = None, **kwargs) -> list[str]:
    k = _resolve_cm6_kind(buf, kind)
    sa = format_rcp._CM6_POS[k]["la"]["SystemArea"]
    changed: list[str] = []
    if "comment" in kwargs:
        raw = str(kwargs["comment"] or "").encode("cp932", errors="replace")[:64].ljust(64, b" ")
        if bytes(buf[0x40:0x80]) != raw:
            buf[0x40:0x80] = raw
            changed.append("comment")
    specs = {
        "master_tune": (0, 0, 127),
        "rev_mode": (1, 0, 3),
        "rev_time": (2, 0, 7),
        "rev_level": (3, 0, 7),
        "master_vol": (22, 0, 100),
    }
    for key, (off, lo, hi) in specs.items():
        if key in kwargs:
            v = _clamp(kwargs[key], lo, hi)
            if buf[sa + off] != v:
                buf[sa + off] = v
                changed.append(key)
    if "partial_reserve" in kwargs:
        vals = list(kwargs["partial_reserve"])
        for i in range(min(9, len(vals))):
            v = _clamp(vals[i], 0, 32)
            if buf[sa + 4 + i] != v:
                buf[sa + 4 + i] = v
                if "partial_reserve" not in changed:
                    changed.append("partial_reserve")
    if "midi_ch" in kwargs:
        vals = list(kwargs["midi_ch"])
        for i in range(min(9, len(vals))):
            v = _clamp(vals[i], 0, 16)
            if buf[sa + 13 + i] != v:
                buf[sa + 13 + i] = v
                if "midi_ch" not in changed:
                    changed.append("midi_ch")
    return changed


def cm6_partial_reserve_total(buf, kind: str | None = None) -> int:
    try:
        k = _resolve_cm6_kind(buf, kind)
    except model.RcmError:
        return 0
    sa = format_rcp._CM6_POS[k]["la"]["SystemArea"]
    return sum(int(buf[sa + 4 + i]) & 0x7F for i in range(9))


def cm6_resolve_timbre_name(buf, grp: int, num: int, kind: str | None = None) -> str:
    g = int(grp) & 0x03
    n = int(num) & 0x3F
    if g in (0, 1):
        idx = g * 64 + n
        if 0 <= idx < len(MT32_NAMES):
            return MT32_NAMES[idx]
    if g == 2:
        try:
            return cm6_get_timbre_name(buf, n, kind=kind)
        except model.RcmError:
            return f"USER {128 + n}"
    if g == 3:
        return f"RHY {n}"
    return f"G{g}:{n}"


def cm6_get_part(buf, part_idx: int, kind: str | None = None) -> dict[str, Any]:
    k = _resolve_cm6_kind(buf, kind)
    la = format_rcp._CM6_POS[k]["la"]
    sa = la["SystemArea"]
    pa = la["PatchTempArea"]
    pi = _clamp(part_idx, 0, 8)
    off = pa + pi * 16
    grp = int(buf[off + 0]) & 0x03
    num = int(buf[off + 1]) & 0x3F
    prog = (grp * 64 + num) if grp in (0, 1) else None
    gm_prog = mt32gm.map_program(9 if pi == 8 else pi, prog) if prog is not None else None
    return {
        "part": pi + 1,
        "label": "RHY" if pi == 8 else f"P{pi + 1}",
        "midi_ch": int(buf[sa + 13 + pi]) & 0x7F,
        "partial_reserve": int(buf[sa + 4 + pi]) & 0x7F,
        "grp": grp,
        "num": num,
        "program": prog,
        "gm_program": gm_prog,
        "timbre_name": "Rhythm Part" if pi == 8 else cm6_resolve_timbre_name(buf, grp, num, k),
        "key_shift": int(buf[off + 2]) - 24,  # 24 = 0 semis
        "fine_tune": int(buf[off + 3]) - 50,  # 50 = 0
        "bend": _clamp(int(buf[off + 4]), 0, 24),
        "assign_mode": int(buf[off + 5]) & 0x03,
        "reverb_on": 1 if (buf[off + 6] & 1) else 0,
        "level": int(buf[off + 8]) & 0x7F,
        "pan": int(buf[off + 9]) & 0x0F,
    }


def cm6_set_part(buf: bytearray, part_idx: int, kind: str | None = None, **kwargs) -> list[str]:
    k = _resolve_cm6_kind(buf, kind)
    la = format_rcp._CM6_POS[k]["la"]
    sa = la["SystemArea"]
    pa = la["PatchTempArea"]
    pi = _clamp(part_idx, 0, 8)
    off = pa + pi * 16
    changed: list[str] = []

    if "midi_ch" in kwargs:
        v = _clamp(kwargs["midi_ch"], 0, 16)
        if buf[sa + 13 + pi] != v:
            buf[sa + 13 + pi] = v
            changed.append("midi_ch")
    if "partial_reserve" in kwargs:
        v = _clamp(kwargs["partial_reserve"], 0, 32)
        if buf[sa + 4 + pi] != v:
            buf[sa + 4 + pi] = v
            changed.append("partial_reserve")

    specs = {
        "grp": (0, 0, 3),
        "num": (1, 0, 63),
        "key_shift": (2, 0, 48),
        "fine_tune": (3, 0, 100),
        "bend": (4, 0, 24),
        "assign_mode": (5, 0, 3),
        "reverb_on": (6, 0, 1),
        "level": (8, 0, 100),
        "pan": (9, 0, 14),
    }
    for key, (poff, lo, hi) in specs.items():
        if key not in kwargs:
            continue
        v = int(kwargs[key])
        if key == "key_shift":
            v = v + 24
        elif key == "fine_tune":
            v = v + 50
        v = _clamp(v, lo, hi)
        if buf[off + poff] != v:
            buf[off + poff] = v
            changed.append(key)

    # Keep CM6 mirror initial program byte (0x97 + pi) synced for grp 0/1.
    if k == "CM6" and ("grp" in changed or "num" in changed):
        grp = int(buf[off + 0]) & 0x03
        num = int(buf[off + 1]) & 0x3F
        if grp in (0, 1):
            buf[0x97 + pi] = (grp * 64 + num) & 0x7F
    return changed


def cm6_rhythm_count(buf, kind: str | None = None) -> int:
    k = _resolve_cm6_kind(buf, kind)
    return 85 if k == "CM6" else 64


def cm6_get_rhythm(buf, key_idx: int, kind: str | None = None) -> dict[str, int]:
    k = _resolve_cm6_kind(buf, kind)
    la = format_rcp._CM6_POS[k]["la"]
    max_n = 85 if k == "CM6" else 64
    ki = _clamp(key_idx, 0, max_n - 1)
    if ki < 64:
        off = la["RhythmSetupTemp"] + ki * 4
    else:
        off = la["RhythmSetupTemp2"] + (ki - 64) * 4
    return {
        "key_idx": ki,
        "note": 24 + ki,
        "timbre": int(buf[off + 0]) & 0x7F,
        "level": int(buf[off + 1]) & 0x7F,
        "pan": int(buf[off + 2]) & 0x0F,
        "reverb_on": 1 if (buf[off + 3] & 1) else 0,
    }


def cm6_set_rhythm(buf: bytearray, key_idx: int, kind: str | None = None, **kwargs) -> list[str]:
    k = _resolve_cm6_kind(buf, kind)
    la = format_rcp._CM6_POS[k]["la"]
    max_n = 85 if k == "CM6" else 64
    ki = _clamp(key_idx, 0, max_n - 1)
    if ki < 64:
        off = la["RhythmSetupTemp"] + ki * 4
    else:
        off = la["RhythmSetupTemp2"] + (ki - 64) * 4
    specs = {
        "timbre": (0, 0, 127),
        "level": (1, 0, 100),
        "pan": (2, 0, 14),
        "reverb_on": (3, 0, 1),
    }
    changed: list[str] = []
    for key, (roff, lo, hi) in specs.items():
        if key not in kwargs:
            continue
        v = _clamp(kwargs[key], lo, hi)
        if buf[off + roff] != v:
            buf[off + roff] = v
            changed.append(key)
    return changed


def cm6_get_pcm_system(buf) -> dict[str, Any] | None:
    if detect_cm6_kind(buf) != "CM6":
        return None
    ps = format_rcp._CM6_POS["CM6"]["pcm"]["SystemArea"]
    return {
        "master_tune": int(buf[ps + 0]) & 0x7F,
        "rev_mode": int(buf[ps + 1]) & 0x03,
        "rev_time": int(buf[ps + 2]) & 0x07,
        "rev_level": int(buf[ps + 3]) & 0x07,
        "partial_reserve": [int(buf[ps + 4 + i]) & 0x7F for i in range(6)],
        "midi_ch": [int(buf[ps + 10 + i]) & 0x7F for i in range(6)],
        "master_vol": int(buf[ps + 16]) & 0x7F,
    }


def cm6_get_pcm_part(buf, part_idx: int) -> dict[str, Any] | None:
    if detect_cm6_kind(buf) != "CM6":
        return None
    pcm = format_rcp._CM6_POS["CM6"]["pcm"]
    pi = _clamp(part_idx, 0, 5)
    off = pcm["PatchTempArea"] + pi * 21
    ps = pcm["SystemArea"]
    return {
        "part": pi + 1,
        "midi_ch": int(buf[ps + 10 + pi]) & 0x7F,
        "partial_reserve": int(buf[ps + 4 + pi]) & 0x7F,
        "grp": int(buf[off + 0]) & 0x01,
        "num": int(buf[off + 1]) & 0x7F,
        "key_shift": int(buf[off + 2]) - 12,
        "fine_tune": int(buf[off + 3]) - 50,
        "bend": _clamp(int(buf[off + 4]), 0, 24),
        "reverb_on": 1 if (buf[off + 8] & 1) else 0,
        "pan": int(buf[off + 19]) & 0x7F,
        "level": int(buf[off + 20]) & 0x7F,
    }


def cm6_set_pcm_part(buf: bytearray, part_idx: int, **kwargs) -> list[str]:
    if detect_cm6_kind(buf) != "CM6":
        raise model.RcmError("CM6 PCM section not available in MTD")
    pcm = format_rcp._CM6_POS["CM6"]["pcm"]
    pi = _clamp(part_idx, 0, 5)
    off = pcm["PatchTempArea"] + pi * 21
    ps = pcm["SystemArea"]
    changed: list[str] = []
    if "midi_ch" in kwargs:
        v = _clamp(kwargs["midi_ch"], 0, 16)
        if buf[ps + 10 + pi] != v:
            buf[ps + 10 + pi] = v
            changed.append("midi_ch")
    if "partial_reserve" in kwargs:
        v = _clamp(kwargs["partial_reserve"], 0, 32)
        if buf[ps + 4 + pi] != v:
            buf[ps + 4 + pi] = v
            changed.append("partial_reserve")
    specs = {
        "grp": (0, 0, 1),
        "num": (1, 0, 127),
        "key_shift": (2, 0, 24),
        "fine_tune": (3, 0, 100),
        "bend": (4, 0, 24),
        "reverb_on": (8, 0, 1),
        "pan": (19, 0, 127),
        "level": (20, 0, 100),
    }
    for key, (poff, lo, hi) in specs.items():
        if key not in kwargs:
            continue
        v = int(kwargs[key])
        if key == "key_shift":
            v = v + 12
        elif key == "fine_tune":
            v = v + 50
        v = _clamp(v, lo, hi)
        if buf[off + poff] != v:
            buf[off + poff] = v
            changed.append(key)
    return changed


# ---------------------------------------------------------------------------
# Individual Roland DT1 SysEx generators (live hardware & Bake-to-Track)
# ---------------------------------------------------------------------------
_GSD_SYS_DT1_ADDR = {
    "master_vol": (0x40, 0x00, 0x04, 0x24),
    "master_key": (0x40, 0x00, 0x05, 0x25),
    "master_pan": (0x40, 0x00, 0x06, 0x26),
    "rev_macro": (0x40, 0x01, 0x30, 0x27),
    "rev_char": (0x40, 0x01, 0x31, 0x28),
    "rev_pre_lpf": (0x40, 0x01, 0x32, 0x29),
    "rev_level": (0x40, 0x01, 0x33, 0x2A),
    "rev_time": (0x40, 0x01, 0x34, 0x2B),
    "rev_delay_fb": (0x40, 0x01, 0x35, 0x2C),
    "rev_send_cho": (0x40, 0x01, 0x36, 0x2D),
    "cho_macro": (0x40, 0x01, 0x38, 0x2E),
    "cho_pre_lpf": (0x40, 0x01, 0x39, 0x2F),
    "cho_level": (0x40, 0x01, 0x3A, 0x30),
    "cho_fb": (0x40, 0x01, 0x3B, 0x31),
    "cho_delay": (0x40, 0x01, 0x3C, 0x32),
    "cho_rate": (0x40, 0x01, 0x3D, 0x33),
    "cho_depth": (0x40, 0x01, 0x3E, 0x34),
    "cho_send_rev": (0x40, 0x01, 0x3F, 0x35),
}

_GSD_PART_DT1_ADDR = {
    "bank_msb": (0x10, 0x00, 0x00),
    "program": (0x10, 0x01, 0x01),
    "rx_ch": (0x10, 0x02, 0x02),
    "mono_poly": (0x10, 0x13, 0x13),
    "assign_mode": (0x10, 0x14, 0x14),
    "rhythm_mode": (0x10, 0x15, 0x15),
    "key_shift": (0x10, 0x16, 0x16),
    "volume": (0x10, 0x19, 0x19),
    "vel_depth": (0x10, 0x1A, 0x1A),
    "vel_offset": (0x10, 0x1B, 0x1B),
    "pan": (0x10, 0x1C, 0x1C),
    "key_low": (0x10, 0x1D, 0x1D),
    "key_high": (0x10, 0x1E, 0x1E),
    "cc1": (0x10, 0x1F, 0x1F),
    "cc2": (0x10, 0x20, 0x20),
    "chorus": (0x10, 0x21, 0x21),
    "reverb": (0x10, 0x22, 0x22),
    "vib_rate": (0x10, 0x30, 0x23),
    "vib_depth": (0x10, 0x31, 0x24),
    "tvf_cutoff": (0x10, 0x32, 0x25),
    "tvf_res": (0x10, 0x33, 0x26),
    "env_attack": (0x10, 0x34, 0x27),
    "env_decay": (0x10, 0x35, 0x28),
    "env_release": (0x10, 0x36, 0x29),
    "vib_delay": (0x10, 0x37, 0x2A),
    "bend": (0x20, 0x10, 0x42),
}


def gsd_dt1_for_system(buf, field: str) -> bytes | None:
    if not is_valid_gsd(buf):
        return None
    if field == "master_tune":
        return _gs_dt1(0x40, 0x00, 0x00, buf[0x20:0x24])
    spec = _GSD_SYS_DT1_ADDR.get(field)
    if spec is None:
        return None
    ah, am, al, off = spec
    return _gs_dt1(ah, am, al, [buf[off]])


def gsd_dt1_for_voice_reserve(buf) -> bytes | None:
    if not is_valid_gsd(buf):
        return None
    vals = [buf[GSD_PART_BASE + GSD_PART_ORDER.index(p) * GSD_PART_SIZE + 0x79] & 0x7F
            for p in range(16)]
    return _gs_dt1(0x40, 0x01, 0x10, vals)


def gsd_dt1_for_part(buf, part_idx: int, field: str) -> bytes | None:
    if not is_valid_gsd(buf):
        return None
    pi = _clamp(part_idx, 0, 15)
    if field == "voice_reserve":
        return gsd_dt1_for_voice_reserve(buf)
    spec = _GSD_PART_DT1_ADDR.get(field)
    if spec is None:
        return None
    am_base, al, poff = spec
    gs_p = GSD_PART_ORDER[pi]
    off = GSD_PART_BASE + pi * GSD_PART_SIZE + poff
    return _gs_dt1(0x40, am_base + gs_p, al, [buf[off]])


def gsd_dt1_for_drum(buf, map_idx: int, note: int, field: str) -> bytes | None:
    if not is_valid_gsd(buf):
        return None
    mi = _clamp(map_idx, 0, 1)
    nn = _clamp(note, 27, 108)
    fmap = {"level": (0x02, 0), "pan": (0x06, 1), "reverb": (0x08, 2), "chorus": (0x0A, 3)}
    spec = fmap.get(field)
    if spec is None:
        return None
    am_base, fidx = spec
    doff = GSD_DRUM_BASE[mi] + (nn - 27) * 4 + fidx
    return _gs_dt1(0x41, (mi << 4) | am_base, nn, [buf[doff]])


def cm6_dt1_for_system(buf, kind: str | None = None) -> bytes:
    k = _resolve_cm6_kind(buf, kind)
    sa = format_rcp._CM6_POS[k]["la"]["SystemArea"]
    return _mt32_dt1(0x10, 0x00, 0x00, buf[sa:sa + 0x17])


def cm6_dt1_for_part(buf, part_idx: int, kind: str | None = None) -> bytes:
    k = _resolve_cm6_kind(buf, kind)
    pa = format_rcp._CM6_POS[k]["la"]["PatchTempArea"]
    pi = _clamp(part_idx, 0, 8)
    off = pa + pi * 16
    return _mt32_dt1(0x03, 0x00, pi * 16, buf[off:off + 16])


def cm6_dt1_for_rhythm(buf, key_idx: int, kind: str | None = None) -> bytes:
    k = _resolve_cm6_kind(buf, kind)
    la = format_rcp._CM6_POS[k]["la"]
    max_n = 85 if k == "CM6" else 64
    ki = _clamp(key_idx, 0, max_n - 1)
    if ki < 64:
        off = la["RhythmSetupTemp"] + ki * 4
        addr = 0x10 + ki * 4
        return _mt32_dt1(0x03, 0x01 + (addr >> 7), addr & 0x7F, buf[off:off + 4])
    off = la["RhythmSetupTemp2"] + (ki - 64) * 4
    addr = 0x10 + (ki - 64) * 4
    return _mt32_dt1(0x03, 0x03 + (addr >> 7), addr & 0x7F, buf[off:off + 4])


# ---------------------------------------------------------------------------
# Song sync, Load, Save
# ---------------------------------------------------------------------------
def sync_ctrl_to_song(song: model.Song) -> None:
    """Recompute derived Song control fields from ``song.ctrl_raw``."""
    for kind in ("CM6", "GSD", "GSD2"):
        raw = song.ctrl_raw.get(kind)
        if raw is None:
            if not song.ctrl_names.get(kind):
                song.ctrl_sysex.pop(kind, None)
            continue
        data = bytes(raw)
        if kind == "CM6":
            ck = detect_cm6_kind(data)
            if ck is not None:
                sx = format_rcp.convert_cm6_to_sysex(data, ck)
                if sx is not None:
                    song.ctrl_sysex["CM6"] = sx
                cp = format_rcp.parse_cm6_part_params(data, ck)
                song.cm6_part_params = cp or {}
        else:
            sx = format_rcp.convert_gsd_to_sysex(data)
            if sx is not None:
                song.ctrl_sysex[kind] = sx

    # Recompute GSD derived dicts from GSD (preferred) or GSD2.
    g_raw = song.ctrl_raw.get("GSD") or song.ctrl_raw.get("GSD2")
    if g_raw is not None:
        g_data = bytes(g_raw)
        song.gsd_part_tones = format_rcp.parse_gsd_part_tones(g_data) or {}
        song.gsd_part_bends = format_rcp.parse_gsd_part_bends(g_data) or {}
        song.gsd_part_params = format_rcp.parse_gsd_part_params(g_data) or {}
    elif not song.ctrl_sysex.get("GSD") and not song.ctrl_sysex.get("GSD2"):
        song.gsd_part_tones = {}
        song.gsd_part_bends = {}
        song.gsd_part_params = {}

    if "CM6" not in song.ctrl_raw and not song.ctrl_sysex.get("CM6"):
        song.cm6_part_params = {}


def _make_ctrl_filename(song: model.Song, ext: str) -> bytes:
    src = song.source_path or ""
    stem = os.path.splitext(os.path.basename(src))[0] if src else (song.title_text() or "UNTITLED")
    stem = "".join(ch for ch in stem if ch.isalnum() or ch in ("_", "-")) or "UNTITLED"
    max_stem = max(1, 16 - len(ext))
    raw_stem = stem.encode("cp932", errors="replace")[:max_stem]
    return raw_stem + ext.encode("ascii")


def ensure_ctrl_buffer(song: model.Song, kind: str) -> bytearray:
    """Return existing raw buffer for ``kind`` or initialize a factory template."""
    k = kind.upper()
    if k not in ("GSD", "GSD2", "CM6"):
        raise model.RcmError(f"Unsupported control file kind: {kind!r}")
    if k in song.ctrl_raw and song.ctrl_raw[k]:
        return song.ctrl_raw[k]
    buf = new_cm6_bytes() if k == "CM6" else new_gsd_bytes()
    song.ctrl_raw[k] = buf
    if not song.ctrl_names.get(k):
        ext = ".CM6" if k == "CM6" else ".GSD"
        song.ctrl_names[k] = _make_ctrl_filename(song, ext)
    song.ctrl_dirty[k] = True
    sync_ctrl_to_song(song)
    return buf


def load_ctrl_file(song: model.Song, path: str, kind: str | None = None) -> dict[str, Any]:
    """Load a .GSD / .CM6 / .MTD file into ``song`` and synchronize."""
    full = os.path.abspath(os.path.expanduser(str(path)))
    with open(full, "rb") as fh:
        data = fh.read()
    detected_kind: str | None = None
    if is_valid_gsd(data):
        detected_kind = "GSD2" if (kind and kind.upper() == "GSD2") else "GSD"
    else:
        ck = detect_cm6_kind(data)
        if ck is not None:
            detected_kind = "CM6"
    if detected_kind is None:
        raise model.RcmError(f"Not a valid GSD/CM6/MTD file: {os.path.basename(full)}")
    if kind is not None and kind.upper() in ("GSD", "GSD2", "CM6"):
        uk = kind.upper()
        if (uk == "CM6") != (detected_kind == "CM6"):
            raise model.RcmError(f"Expected {uk} file, got {detected_kind}: {os.path.basename(full)}")
        detected_kind = uk
    song.ctrl_raw[detected_kind] = bytearray(data)
    song.ctrl_paths[detected_kind] = full
    song.ctrl_names[detected_kind] = os.path.basename(full).encode("cp932", errors="replace")
    song.ctrl_dirty[detected_kind] = False
    sync_ctrl_to_song(song)
    warnings: list[str] = []
    if len(song.ctrl_names[detected_kind]) > 16:
        warnings.append(
            f"Control filename '{os.path.basename(full)}' exceeds 16-byte RCP header limit"
        )
    return {
        "kind": detected_kind,
        "path": full,
        "size": len(data),
        "warnings": warnings,
    }


def save_ctrl_file(song: model.Song, kind: str, path: str | None = None) -> dict[str, Any]:
    """Save ``song.ctrl_raw[kind]`` to disk without altering untouched bytes."""
    k = kind.upper()
    raw = song.ctrl_raw.get(k)
    if raw is None:
        raise model.RcmError(f"No {k} control data loaded")
    dest = path or song.ctrl_paths.get(k)
    if not dest:
        if song.source_path:
            base_dir = os.path.dirname(os.path.abspath(song.source_path))
            name = song.ctrl_names.get(k, _make_ctrl_filename(song, ".CM6" if k == "CM6" else ".GSD"))
            dest = os.path.join(base_dir, name.decode("cp932", errors="replace"))
        else:
            raise model.RcmError(f"No save path specified for {k}")
    full = os.path.abspath(os.path.expanduser(str(dest)))
    os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
    data = bytes(raw)
    with open(full, "wb") as fh:
        fh.write(data)
    song.ctrl_paths[k] = full
    song.ctrl_names[k] = os.path.basename(full).encode("cp932", errors="replace")
    song.ctrl_dirty[k] = False
    warnings: list[str] = []
    if len(song.ctrl_names[k]) > 16:
        warnings.append(
            f"Control filename '{os.path.basename(full)}' exceeds 16-byte RCP header limit"
        )
    return {
        "kind": k,
        "path": full,
        "size": len(data),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Bake-to-Track ("SysEx展開"): minimal DT1 SysEx + initial PC/CC/RPN
# ---------------------------------------------------------------------------
def _sysex_to_tr_excl(sx: bytes) -> tuple:
    """Convert framed SysEx (F0 ... F7) into internal TR_EXCL tuple (st=0)."""
    b = bytes(sx)
    if b[:1] == b"\xF0":
        b = b[1:]
    if b[-1:] == b"\xF7":
        b = b[:-1]
    return (model.TR_EXCL, 0, 0, 0) + tuple(int(x) & 0x7F for x in b)


def _find_target_track_for_sysex(song: model.Song, track_idx: int | None) -> int:
    if not song.tracks:
        nt = model.Track(track_no=0, midi_ch=0, measures=[[]])
        model.rebuild_extracted(nt)
        song.tracks.append(nt)
        return 0
    if track_idx is not None and 0 <= track_idx < len(song.tracks):
        if song.tracks[track_idx].midi_ch >= 0:
            return track_idx
    for ti, t in enumerate(song.tracks):
        if t.midi_ch >= 0:
            return ti
    # Fallback: expand_song ignores TR_EXCL on tracks with midi_ch < 0.
    song.tracks[0].midi_ch = 0
    return 0


def _find_track_for_ch(song: model.Song, ch: int, fallback: int) -> int:
    for ti, t in enumerate(song.tracks):
        if t.midi_ch == ch:
            return ti
    return fallback


def bake_ctrl_to_song(
    song: model.Song,
    kind: str,
    *,
    track_idx: int | None = None,
    include_pc_cc: bool = True,
    detach_ctrl: bool = True,
) -> dict[str, Any]:
    """Expand the control file into minimal DT1 SysEx + PC/CC/RPN track events.

    All inserted events use ``st=0`` so every measure's total step time (ΣST)
    remains invariant.
    """
    k = kind.upper()
    raw = song.ctrl_raw.get(k)
    if raw is None:
        raise model.RcmError(f"No {k} control data loaded")

    sys_tidx = _find_target_track_for_sysex(song, track_idx)
    active_chs = {t.midi_ch for t in song.tracks if 0 <= t.midi_ch < 16}

    sysexs: list[bytes] = []
    per_track_cc: dict[int, list[tuple]] = {}

    if k in ("GSD", "GSD2"):
        ref = new_gsd_bytes()
        cur_sys = gsd_get_system(raw)
        ref_sys = gsd_get_system(ref)
        sysexs.append(_GS_RESET)
        for field in ("master_tune", *list(_GSD_SYS_OFFSETS.keys())):
            if cur_sys.get(field) != ref_sys.get(field):
                sx = gsd_dt1_for_system(raw, field)
                if sx is not None:
                    sysexs.append(sx)

        # Voice reserve table (single 16-byte message if any differs)
        rsv_cur = [raw[GSD_PART_BASE + i * GSD_PART_SIZE + 0x79] & 0x7F for i in range(16)]
        rsv_ref = [ref[GSD_PART_BASE + i * GSD_PART_SIZE + 0x79] & 0x7F for i in range(16)]
        if rsv_cur != rsv_ref:
            sx = gsd_dt1_for_voice_reserve(raw)
            if sx is not None:
                sysexs.append(sx)

        # 16 GS Parts
        for pi in range(16):
            ch = gsd_part_to_ch(pi)
            cp = gsd_get_part(raw, pi)
            rp = gsd_get_part(ref, pi)
            for field in _GSD_PART_DT1_ADDR:
                if cp.get(field) != rp.get(field):
                    sx = gsd_dt1_for_part(raw, pi, field)
                    if sx is not None:
                        sysexs.append(sx)
            if include_pc_cc:
                diff_basic = any(
                    cp[f] != rp[f]
                    for f in ("bank_msb", "program", "volume", "pan", "chorus", "reverb", "bend")
                )
                if diff_basic or ch in active_chs:
                    t_idx = _find_track_for_ch(song, ch, sys_tidx)
                    if song.tracks[t_idx].midi_ch == ch:
                        evs = per_track_cc.setdefault(t_idx, [])
                        if ch != mt32gm.DRUM_CHANNEL:
                            evs.append((model.CONTROL, 0, 0, cp["bank_msb"] & 0x7F))
                            evs.append((model.CONTROL, 0, 32, 0))
                        evs.append((model.PROGRAM, 0, cp["program"] & 0x7F, 0))
                        evs.append((model.CONTROL, 0, 7, cp["volume"] & 0x7F))
                        pan_val = 64 if cp["pan"] == 0 else (cp["pan"] & 0x7F)
                        evs.append((model.CONTROL, 0, 10, pan_val))
                        evs.append((model.CONTROL, 0, 91, cp["reverb"] & 0x7F))
                        evs.append((model.CONTROL, 0, 93, cp["chorus"] & 0x7F))
                        if ch != mt32gm.DRUM_CHANNEL and cp["bend"] != 2:
                            evs.append((model.CONTROL, 0, 101, 0))
                            evs.append((model.CONTROL, 0, 100, 0))
                            evs.append((model.CONTROL, 0, 6, cp["bend"] & 0x7F))
                            evs.append((model.CONTROL, 0, 38, 0))
                            evs.append((model.CONTROL, 0, 101, 127))
                            evs.append((model.CONTROL, 0, 100, 127))

        # Drum maps (emit only entries differing from Init)
        for mi in range(2):
            for nn in range(27, 109):
                cd = gsd_get_drum(raw, mi, nn)
                rd = gsd_get_drum(ref, mi, nn)
                for field in ("level", "pan", "reverb", "chorus"):
                    if cd[field] != rd[field]:
                        sx = gsd_dt1_for_drum(raw, mi, nn, field)
                        if sx is not None:
                            sysexs.append(sx)

    else:  # CM6 / MTD
        ck = _resolve_cm6_kind(raw)
        ref = new_cm6_bytes()
        la = format_rcp._CM6_POS[ck]["la"]
        sa = la["SystemArea"]
        # LA SystemArea (always emit 23B for MT-32 channel/reverb/reserve setup)
        sysexs.append(cm6_dt1_for_system(raw, ck))

        # Changed LA PatchTemp records (9 parts)
        for pi in range(9):
            cp = cm6_get_part(raw, pi, ck)
            rp = cm6_get_part(ref, pi, "CM6")
            if any(
                cp[f] != rp[f]
                for f in ("grp", "num", "key_shift", "fine_tune", "bend",
                          "assign_mode", "reverb_on", "level", "pan")
            ):
                sysexs.append(cm6_dt1_for_part(raw, pi, ck))
            ch = cp["midi_ch"]
            if include_pc_cc and 0 <= ch < 16 and cp["program"] is not None:
                if ch in active_chs:
                    t_idx = _find_track_for_ch(song, ch, sys_tidx)
                    if song.tracks[t_idx].midi_ch == ch:
                        evs = per_track_cc.setdefault(t_idx, [])
                        evs.append((model.PROGRAM, 0, cp["program"] & 0x7F, 0))
                        vol = min(127, int(round(cp["level"] * 1.27)))
                        pan_mt = _clamp(cp["pan"], 0, 14)
                        pan_gm = _clamp(int(round((14 - pan_mt) * 127 / 14)), 0, 127)
                        evs.append((model.CONTROL, 0, 7, vol))
                        evs.append((model.CONTROL, 0, 10, pan_gm))
                        evs.append((model.CONTROL, 0, 91, 64 if cp["reverb_on"] else 0))

        # Changed LA RhythmSetup entries
        n_rhy = cm6_rhythm_count(raw, ck)
        for ki in range(n_rhy):
            cr = cm6_get_rhythm(raw, ki, ck)
            rr = cm6_get_rhythm(ref, ki, "CM6")
            if any(cr[f] != rr[f] for f in ("timbre", "level", "pan", "reverb_on")):
                sysexs.append(cm6_dt1_for_rhythm(raw, ki, ck))

        # Only modified TimbreMemory slots (skip untouched "USER - 1xx" defaults)
        tm_off = la["TimbreMemory"]
        ref_tm_off = format_rcp._CM6_POS["CM6"]["la"]["TimbreMemory"]
        for i in range(64):
            cur_slot = bytes(raw[tm_off + i * 0x100:tm_off + i * 0x100 + 0xF6])
            ref_slot = bytes(ref[ref_tm_off + i * 0x100:ref_tm_off + i * 0x100 + 0xF6])
            if cur_slot != ref_slot:
                sysexs.append(_mt32_dt1(0x08, i * 2, 0x00, cur_slot))

    # Prepend SysEx events to sys_tidx measure 0 (st=0 preserves ΣST)
    sys_track = song.tracks[sys_tidx]
    if not sys_track.measures:
        sys_track.measures.append([])
    tr_excl_events = [_sysex_to_tr_excl(sx) for sx in sysexs]
    sys_track.measures[0] = tr_excl_events + list(sys_track.measures[0])
    model.rebuild_extracted(sys_track)

    # Prepend per-channel PC/CC events (st=0 preserves ΣST)
    cc_pc_count = 0
    for t_idx, evs in per_track_cc.items():
        if not evs:
            continue
        tr = song.tracks[t_idx]
        if not tr.measures:
            tr.measures.append([])
        if t_idx == sys_tidx:
            # Keep SysEx before PC/CC/RPN so GS Reset never wipes them.
            pos = len(tr_excl_events)
            tr.measures[0] = (
                list(tr.measures[0][:pos]) + list(evs) + list(tr.measures[0][pos:])
            )
        else:
            tr.measures[0] = list(evs) + list(tr.measures[0])
        model.rebuild_extracted(tr)
        cc_pc_count += len(evs)

    if detach_ctrl:
        song.ctrl_raw.pop(k, None)
        song.ctrl_names.pop(k, None)
        song.ctrl_paths.pop(k, None)
        song.ctrl_dirty.pop(k, None)
        song.ctrl_sysex.pop(k, None)
        sync_ctrl_to_song(song)

    return {
        "kind": k,
        "track": sys_tidx + 1,
        "sysex_count": len(tr_excl_events),
        "cc_pc_count": cc_pc_count,
        "detached": bool(detach_ctrl),
    }

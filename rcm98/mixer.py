"""Shared Audio-Return Mixer DSP Engine and MIDI Timeline Compiler.

Provides identical DSP processing and event scheduling for both realtime
playback (``AudioEngine`` / ``Player``) and offline rendering (``render.py``):

- 3-band RBJ Audio EQ Cookbook biquads (DF2T, float64 state):
    LOW  : Low-Shelf  100 Hz,  S = 1/sqrt(2) (-12..+12 dB)
    MID  : Peaking    1000 Hz, Q = 1.0       (-12..+12 dB)
    HIGH : High-Shelf 8000 Hz, S = 1/sqrt(2) (-12..+12 dB)
  Exact bit-transparent bypass when |gain_db| < 1e-4.
  Accelerated via lazily-compiled C helper ``_mixer_dsp.c`` with an
  identical pure-Python fallback.
- Gain / Pan mixing matching ``audio_engine.py`` pan law with optional
  per-block linear gain ramp (anti-click in realtime).
- Thread-safe post-fader MIDI / Audio / Master peak metering with decay,
  plus estimated MIDI peak fallback when ``audio_return == "none"``.
- ``compile_midi_timeline``: unified frame-indexed MIDI event list with
  MT-32/GS translation, bend range RPN fan-out, and per-track virtual
  channel mapping (``vch = tidx``, metronome at ``vch = n_tracks``).
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import model, mt32gm

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None  # type: ignore

LOW_FREQ = 200.0
LOW_SLOPE = 0.7071067811865476  # 1/sqrt(2)
MID_FREQ = 1000.0
MID_Q = 0.7071067811865476      # musical console-strip width
HIGH_FREQ = 4000.0
HIGH_SLOPE = 0.7071067811865476  # 1/sqrt(2)

EQ_BYPASS_DB = 1e-4
METER_FLOOR_DB = -60.0
METER_DECAY_DB_PER_SEC = 26.0

_DSP_C_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_mixer_dsp.c")
_CACHE_DIR = os.path.expanduser("~/.cache/rcm98")
_C_LIB: Any = None
_C_LOAD_TRIED = False
_C_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Scalar DSP helpers
# ---------------------------------------------------------------------------
def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def db_to_lin(db: float) -> float:
    return float(10.0 ** (clamp(db, -60.0, 24.0) / 20.0))


def lin_to_db(lin: float) -> float:
    v = float(lin)
    if v <= 1e-6:
        return METER_FLOOR_DB
    return float(20.0 * math.log10(v))


def pan_lr(pan: float) -> tuple[float, float]:
    """Match audio_engine.py pan law so existing AudioTrack behavior is exact."""
    p = clamp(pan, -1.0, 1.0)
    return (min(1.0, 1.0 - p), min(1.0, 1.0 + p))


def cc7_to_db(cc7: int | None) -> float | None:
    """GM/GS standard CC7 -> dB (40 * log10(cc7 / 127)) for informational display."""
    if cc7 is None:
        return None
    v = max(0, min(127, int(cc7)))
    if v == 0:
        return METER_FLOOR_DB
    return round(40.0 * math.log10(v / 127.0), 2)


def parse_pan(value: float | int | str) -> float:
    """Parse pan from float (-1..+1), integer percent (-100..+100), or 'L25'/'R50'/'C'."""
    if isinstance(value, (int, float)):
        v = float(value)
        if abs(v) > 1.0:
            v = v / 100.0
        return clamp(v, -1.0, 1.0)
    s = str(value).strip().upper()
    if not s or s == "C" or s == "CENTER":
        return 0.0
    if s.startswith("L") and len(s) > 1:
        num = float(s[1:])
        return clamp(-abs(num) / (100.0 if abs(num) > 1.0 else 1.0), -1.0, 1.0)
    if s.startswith("R") and len(s) > 1:
        num = float(s[1:])
        return clamp(abs(num) / (100.0 if abs(num) > 1.0 else 1.0), -1.0, 1.0)
    v = float(s)
    if abs(v) > 1.0:
        v = v / 100.0
    return clamp(v, -1.0, 1.0)


def fmt_pan(pan: float) -> str:
    if abs(pan) < 0.02:
        return "C"
    pct = int(round(abs(pan) * 100))
    return f"L{pct}" if pan < 0 else f"R{pct}"


# ---------------------------------------------------------------------------
# RBJ Audio EQ Cookbook coefficients (float64)
# ---------------------------------------------------------------------------
def calc_low_shelf(
    sr: float,
    freq: float = LOW_FREQ,
    gain_db: float = 0.0,
    slope: float = LOW_SLOPE,
) -> tuple[float, float, float, float, float]:
    sr = max(8000.0, float(sr))
    freq = clamp(freq, 10.0, sr * 0.45)
    a = 10.0 ** (float(gain_db) / 40.0)
    w0 = 2.0 * math.pi * freq / sr
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    alpha = (sin_w / 2.0) * math.sqrt((a + 1.0 / a) * (1.0 / slope - 1.0) + 2.0)
    two_sqrt_a_alpha = 2.0 * math.sqrt(a) * alpha

    b0 = a * ((a + 1.0) - (a - 1.0) * cos_w + two_sqrt_a_alpha)
    b1 = 2.0 * a * ((a - 1.0) - (a + 1.0) * cos_w)
    b2 = a * ((a + 1.0) - (a - 1.0) * cos_w - two_sqrt_a_alpha)
    a0 = (a + 1.0) + (a - 1.0) * cos_w + two_sqrt_a_alpha
    a1 = -2.0 * ((a - 1.0) + (a + 1.0) * cos_w)
    a2 = (a + 1.0) + (a - 1.0) * cos_w - two_sqrt_a_alpha
    inv = 1.0 / a0
    return (b0 * inv, b1 * inv, b2 * inv, a1 * inv, a2 * inv)


def calc_peaking(
    sr: float,
    freq: float = MID_FREQ,
    gain_db: float = 0.0,
    q: float = MID_Q,
) -> tuple[float, float, float, float, float]:
    sr = max(8000.0, float(sr))
    freq = clamp(freq, 10.0, sr * 0.45)
    a = 10.0 ** (float(gain_db) / 40.0)
    w0 = 2.0 * math.pi * freq / sr
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    alpha = sin_w / (2.0 * max(0.05, float(q)))

    b0 = 1.0 + alpha * a
    b1 = -2.0 * cos_w
    b2 = 1.0 - alpha * a
    a0 = 1.0 + alpha / a
    a1 = -2.0 * cos_w
    a2 = 1.0 - alpha / a
    inv = 1.0 / a0
    return (b0 * inv, b1 * inv, b2 * inv, a1 * inv, a2 * inv)


def calc_high_shelf(
    sr: float,
    freq: float = HIGH_FREQ,
    gain_db: float = 0.0,
    slope: float = HIGH_SLOPE,
) -> tuple[float, float, float, float, float]:
    sr = max(8000.0, float(sr))
    freq = clamp(freq, 10.0, sr * 0.45)
    a = 10.0 ** (float(gain_db) / 40.0)
    w0 = 2.0 * math.pi * freq / sr
    cos_w = math.cos(w0)
    sin_w = math.sin(w0)
    alpha = (sin_w / 2.0) * math.sqrt((a + 1.0 / a) * (1.0 / slope - 1.0) + 2.0)
    two_sqrt_a_alpha = 2.0 * math.sqrt(a) * alpha

    b0 = a * ((a + 1.0) + (a - 1.0) * cos_w + two_sqrt_a_alpha)
    b1 = -2.0 * a * ((a - 1.0) + (a + 1.0) * cos_w)
    b2 = a * ((a + 1.0) + (a - 1.0) * cos_w - two_sqrt_a_alpha)
    a0 = (a + 1.0) - (a - 1.0) * cos_w + two_sqrt_a_alpha
    a1 = 2.0 * ((a - 1.0) - (a + 1.0) * cos_w)
    a2 = (a + 1.0) - (a - 1.0) * cos_w - two_sqrt_a_alpha
    inv = 1.0 / a0
    return (b0 * inv, b1 * inv, b2 * inv, a1 * inv, a2 * inv)


# ---------------------------------------------------------------------------
# DF2T biquad kernel (C helper + identical Python fallback)
# ---------------------------------------------------------------------------
def _load_c_dsp():
    global _C_LIB, _C_LOAD_TRIED
    with _C_LOCK:
        if _C_LOAD_TRIED:
            return _C_LIB
        _C_LOAD_TRIED = True
        if not os.path.isfile(_DSP_C_PATH):
            return None
        try:
            with open(_DSP_C_PATH, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()[:12]
            os.makedirs(_CACHE_DIR, exist_ok=True)
            so_path = os.path.join(_CACHE_DIR, f"mixer_dsp_{digest}.so")
            if not os.path.isfile(so_path):
                gcc = shutil.which("gcc") or shutil.which("cc")
                if not gcc:
                    return None
                tmp_so = f"{so_path}.{os.getpid()}.tmp"
                cmd = [gcc, "-O3", "-shared", "-fPIC", _DSP_C_PATH, "-lm", "-o", tmp_so]
                proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if proc.returncode != 0 or not os.path.isfile(tmp_so):
                    try:
                        if os.path.exists(tmp_so):
                            os.unlink(tmp_so)
                    except OSError:
                        pass
                    return None
                os.replace(tmp_so, so_path)
            lib = ctypes.CDLL(so_path)
            fn = lib.biquad_df2t_stereo_f32
            fn.argtypes = [
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_int,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.POINTER(ctypes.c_double),
            ]
            fn.restype = None
            _C_LIB = lib
            return _C_LIB
        except Exception:
            _C_LIB = None
            return None


def c_dsp_available() -> bool:
    return _load_c_dsp() is not None


def _flush_denormal(v: float) -> float:
    if not math.isfinite(v) or abs(v) < 1e-30:
        return 0.0
    return v


def biquad_df2t_stereo_py(
    buf,
    b0: float,
    b1: float,
    b2: float,
    a1: float,
    a2: float,
    state,
) -> None:
    """Reference float64-state DF2T stereo biquad filter (in-place on (N, 2) float32)."""
    n = int(buf.shape[0])
    z1_l = float(state[0])
    z2_l = float(state[1])
    z1_r = float(state[2])
    z2_r = float(state[3])
    for i in range(n):
        xl = float(buf[i, 0])
        yl = b0 * xl + z1_l
        z1_l = b1 * xl - a1 * yl + z2_l
        z2_l = b2 * xl - a2 * yl
        buf[i, 0] = yl

        xr = float(buf[i, 1])
        yr = b0 * xr + z1_r
        z1_r = b1 * xr - a1 * yr + z2_r
        z2_r = b2 * xr - a2 * yr
        buf[i, 1] = yr
    state[0] = _flush_denormal(z1_l)
    state[1] = _flush_denormal(z2_l)
    state[2] = _flush_denormal(z1_r)
    state[3] = _flush_denormal(z2_r)


def biquad_df2t_stereo(
    buf,
    coeffs: tuple[float, float, float, float, float],
    state,
    *,
    force_python: bool = False,
) -> None:
    if np is None or buf.shape[0] <= 0:
        return
    b0, b1, b2, a1, a2 = coeffs
    if not force_python:
        lib = _load_c_dsp()
        if lib is not None and buf.flags.c_contiguous and buf.dtype == np.float32:
            lib.biquad_df2t_stereo_f32(
                buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                int(buf.shape[0]),
                float(b0),
                float(b1),
                float(b2),
                float(a1),
                float(a2),
                state.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            )
            return
    biquad_df2t_stereo_py(buf, b0, b1, b2, a1, a2, state)


class Biquad3BandState:
    """Per-strip 3-band EQ state with coefficient caching and zero-CPU bypass."""

    def __init__(self) -> None:
        self._state = np.zeros((3, 4), dtype=np.float64) if np is not None else None
        self._cache_key: tuple[float, float, float, int] | None = None
        self._coeffs: list[tuple[float, float, float, float, float] | None] = [None, None, None]

    def reset(self) -> None:
        if self._state is not None:
            self._state.fill(0.0)

    def _ensure_coeffs(self, low_db: float, mid_db: float, high_db: float, sr: int) -> None:
        key = (round(low_db, 5), round(mid_db, 5), round(high_db, 5), int(sr))
        if self._cache_key == key:
            return
        self._cache_key = key
        self._coeffs[0] = (
            None if abs(low_db) < EQ_BYPASS_DB else calc_low_shelf(sr, LOW_FREQ, low_db, LOW_SLOPE)
        )
        self._coeffs[1] = (
            None if abs(mid_db) < EQ_BYPASS_DB else calc_peaking(sr, MID_FREQ, mid_db, MID_Q)
        )
        self._coeffs[2] = (
            None if abs(high_db) < EQ_BYPASS_DB else calc_high_shelf(sr, HIGH_FREQ, high_db, HIGH_SLOPE)
        )

    def process_inplace(
        self,
        buf,
        eq: model.Eq3Band | None,
        sr: int,
        *,
        force_python: bool = False,
    ) -> None:
        if np is None or eq is None or buf is None or buf.shape[0] <= 0:
            return
        low_db = clamp(float(eq.low_db), -12.0, 12.0)
        mid_db = clamp(float(eq.mid_db), -12.0, 12.0)
        high_db = clamp(float(eq.high_db), -12.0, 12.0)
        if abs(low_db) < EQ_BYPASS_DB and abs(mid_db) < EQ_BYPASS_DB and abs(high_db) < EQ_BYPASS_DB:
            self.reset()
            return
        self._ensure_coeffs(low_db, mid_db, high_db, sr)
        for bi in range(3):
            c = self._coeffs[bi]
            if c is None:
                self._state[bi].fill(0.0)
                continue
            biquad_df2t_stereo(buf, c, self._state[bi], force_python=force_python)


# ---------------------------------------------------------------------------
# Unified MixerEngine
# ---------------------------------------------------------------------------
class MixerEngine:
    """Mixes per-track MIDI + Audio Track PCM through EQ, gain/pan, and master bus."""

    def __init__(self, sample_rate: int = 44100) -> None:
        self.sample_rate = int(sample_rate)
        self._lock = threading.RLock()
        self._midi_eq: dict[int, Biquad3BandState] = {}
        self._audio_eq: dict[int, Biquad3BandState] = {}
        self._master_eq = Biquad3BandState()
        self._midi_gains: dict[int, tuple[float, float]] = {}
        self._audio_gains: dict[int, tuple[float, float]] = {}
        self._master_gain: float = 1.0
        # Raw instantaneous peak (linear) updated on each mix_block
        self._midi_peak_lin: dict[int, float] = {}
        self._audio_peak_lin: dict[int, float] = {}
        self._master_peak_lin: tuple[float, float] = (0.0, 0.0)
        # Displayed peak (dB) with smooth decay between UI polls
        self._midi_disp_db: dict[int, float] = {}
        self._audio_disp_db: dict[int, float] = {}
        self._master_disp_db: tuple[float, float] = (METER_FLOOR_DB, METER_FLOOR_DB)
        # Estimated MIDI fallback meters (when audio_return == "none")
        self._est_midi_db: dict[int, float] = {}
        self._last_meter_poll = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            for st in self._midi_eq.values():
                st.reset()
            for st in self._audio_eq.values():
                st.reset()
            self._master_eq.reset()
            self._midi_gains.clear()
            self._audio_gains.clear()
            self._master_gain = 1.0
            self._midi_peak_lin.clear()
            self._audio_peak_lin.clear()
            self._master_peak_lin = (0.0, 0.0)

    def reset_meters(self) -> None:
        with self._lock:
            self._midi_peak_lin.clear()
            self._audio_peak_lin.clear()
            self._master_peak_lin = (0.0, 0.0)
            self._midi_disp_db.clear()
            self._audio_disp_db.clear()
            self._master_disp_db = (METER_FLOOR_DB, METER_FLOOR_DB)
            self._est_midi_db.clear()
            self._last_meter_poll = time.monotonic()

    def seed_gains(self, song: model.Song) -> None:
        """Initialize ramped gain history to current targets for click-free start."""
        with self._lock:
            self._midi_gains = {
                ti: self._target_midi_lr(song, ti) for ti in range(len(song.tracks))
            }
            self._audio_gains = {
                ai: self._target_audio_lr(song, ai) for ai in range(len(song.audio_tracks))
            }
            mm = getattr(song, "master_mix", None)
            self._master_gain = db_to_lin(float(mm.gain_db)) if mm is not None else 1.0

    @staticmethod
    def _target_midi_lr(
        song: model.Song,
        tidx: int,
        only_track_idx: int | None = None,
        only_audio_idx: int | None = None,
    ) -> tuple[float, float]:
        if only_audio_idx is not None:
            return (0.0, 0.0)
        if only_track_idx is not None:
            audible = (tidx == only_track_idx)
        else:
            audible = model.track_audible(song, tidx)
        if not audible or not (0 <= tidx < len(song.tracks)):
            return (0.0, 0.0)
        tm = getattr(song.tracks[tidx], "mix", None)
        if tm is None:
            return (1.0, 1.0)
        g = db_to_lin(float(tm.gain_db))
        pl, pr = pan_lr(float(tm.pan))
        return (g * pl, g * pr)

    @staticmethod
    def _target_audio_lr(
        song: model.Song,
        aidx: int,
        only_track_idx: int | None = None,
        only_audio_idx: int | None = None,
    ) -> tuple[float, float]:
        if only_track_idx is not None:
            return (0.0, 0.0)
        if only_audio_idx is not None:
            audible = (aidx == only_audio_idx)
        else:
            audible = model.audio_track_audible(song, aidx)
        if not audible or not (0 <= aidx < len(song.audio_tracks)):
            return (0.0, 0.0)
        at = song.audio_tracks[aidx]
        g = db_to_lin(float(at.gain_db))
        pl, pr = pan_lr(float(at.pan))
        return (g * pl, g * pr)

    def _get_midi_eq(self, tidx: int) -> Biquad3BandState:
        st = self._midi_eq.get(tidx)
        if st is None:
            st = Biquad3BandState()
            self._midi_eq[tidx] = st
        return st

    def _get_audio_eq(self, aidx: int) -> Biquad3BandState:
        st = self._audio_eq.get(aidx)
        if st is None:
            st = Biquad3BandState()
            self._audio_eq[aidx] = st
        return st

    def update_estimated_midi_meter(self, tidx: int, vel: int, cc7: int | None = None) -> None:
        """Estimate MIDI track level from note velocity * CC7 (fallback mode)."""
        if tidx is None or tidx < 0:
            return
        v = max(0, min(127, int(vel))) / 127.0
        c = (max(0, min(127, int(cc7))) / 127.0) if cc7 is not None else 1.0
        lin = v * c
        db = lin_to_db(lin) if lin > 1e-6 else METER_FLOOR_DB
        with self._lock:
            prev = self._est_midi_db.get(tidx, METER_FLOOR_DB)
            self._est_midi_db[tidx] = max(prev, db)

    def get_meters(self, *, measured_midi: bool = True) -> dict[str, Any]:
        """Return decayed peak dB snapshot for MIDI tracks, Audio tracks, and Master."""
        now = time.monotonic()
        with self._lock:
            dt = max(0.0, min(0.5, now - self._last_meter_poll))
            self._last_meter_poll = now
            decay = dt * METER_DECAY_DB_PER_SEC

            midi_out: dict[int, float] = {}
            if measured_midi:
                keys = set(self._midi_disp_db.keys()) | set(self._midi_peak_lin.keys())
                for k in keys:
                    inst_db = lin_to_db(self._midi_peak_lin.get(k, 0.0))
                    prev_db = self._midi_disp_db.get(k, METER_FLOOR_DB)
                    val = max(inst_db, prev_db - decay)
                    self._midi_disp_db[k] = val
                    midi_out[k] = round(val, 1)
                    self._midi_peak_lin[k] = 0.0
            else:
                for k in list(self._est_midi_db.keys()):
                    val = max(METER_FLOOR_DB, self._est_midi_db[k] - decay)
                    self._est_midi_db[k] = val
                    midi_out[k] = round(val, 1)

            audio_out: dict[int, float] = {}
            akeys = set(self._audio_disp_db.keys()) | set(self._audio_peak_lin.keys())
            for k in akeys:
                inst_db = lin_to_db(self._audio_peak_lin.get(k, 0.0))
                prev_db = self._audio_disp_db.get(k, METER_FLOOR_DB)
                val = max(inst_db, prev_db - decay)
                self._audio_disp_db[k] = val
                audio_out[k] = round(val, 1)
                self._audio_peak_lin[k] = 0.0

            ml, mr = self._master_peak_lin
            pl_prev, pr_prev = self._master_disp_db
            ml_db = max(lin_to_db(ml), pl_prev - decay)
            mr_db = max(lin_to_db(mr), pr_prev - decay)
            self._master_disp_db = (ml_db, mr_db)
            self._master_peak_lin = (0.0, 0.0)

            return {
                "measured": bool(measured_midi),
                "midi": midi_out,
                "audio": audio_out,
                "master": (round(ml_db, 1), round(mr_db, 1)),
            }

    def mix_block(
        self,
        song: model.Song,
        frames: int,
        midi_bufs: dict[int, Any] | None = None,
        audio_bufs: dict[int, Any] | None = None,
        *,
        apply_smoothing: bool = True,
        only_track_idx: int | None = None,
        only_audio_idx: int | None = None,
        apply_master: bool = True,
        metronome_buf: Any = None,
    ):
        if np is None:
            return None
        out = np.zeros((frames, 2), dtype=np.float32)
        if frames <= 0:
            return out

        m_bufs = midi_bufs or {}
        a_bufs = audio_bufs or {}
        sr = self.sample_rate

        with self._lock:
            # --- MIDI tracks ---
            for ti in range(len(song.tracks)):
                tgt = self._target_midi_lr(song, ti, only_track_idx, only_audio_idx)
                prev = self._midi_gains.get(ti, tgt)
                self._midi_gains[ti] = tgt
                src = m_bufs.get(ti)
                if src is None or (prev == (0.0, 0.0) and tgt == (0.0, 0.0)):
                    self._get_midi_eq(ti).reset()
                    if ti in self._midi_peak_lin:
                        self._midi_peak_lin[ti] = 0.0
                    continue
                buf = np.ascontiguousarray(src[:frames], dtype=np.float32).copy()
                tm = getattr(song.tracks[ti], "mix", None)
                if tm is not None:
                    self._get_midi_eq(ti).process_inplace(buf, tm.eq, sr)
                prev_l, prev_r = prev
                tgt_l, tgt_r = tgt
                if apply_smoothing and (prev_l != tgt_l or prev_r != tgt_r):
                    l_ramp = np.linspace(prev_l, tgt_l, frames, dtype=np.float32)
                    r_ramp = np.linspace(prev_r, tgt_r, frames, dtype=np.float32)
                    buf[:, 0] *= l_ramp
                    buf[:, 1] *= r_ramp
                else:
                    if tgt_l != 1.0:
                        buf[:, 0] *= tgt_l
                    if tgt_r != 1.0:
                        buf[:, 1] *= tgt_r
                pk = float(np.max(np.abs(buf)))
                if pk > self._midi_peak_lin.get(ti, 0.0):
                    self._midi_peak_lin[ti] = pk
                out += buf

            # --- Audio tracks ---
            for ai in range(len(song.audio_tracks)):
                tgt = self._target_audio_lr(song, ai, only_track_idx, only_audio_idx)
                prev = self._audio_gains.get(ai, tgt)
                self._audio_gains[ai] = tgt
                src = a_bufs.get(ai)
                if src is None or (prev == (0.0, 0.0) and tgt == (0.0, 0.0)):
                    self._get_audio_eq(ai).reset()
                    if ai in self._audio_peak_lin:
                        self._audio_peak_lin[ai] = 0.0
                    continue
                buf = np.ascontiguousarray(src[:frames], dtype=np.float32).copy()
                at = song.audio_tracks[ai]
                self._get_audio_eq(ai).process_inplace(buf, getattr(at, "eq", None), sr)
                prev_l, prev_r = prev
                tgt_l, tgt_r = tgt
                if apply_smoothing and (prev_l != tgt_l or prev_r != tgt_r):
                    l_ramp = np.linspace(prev_l, tgt_l, frames, dtype=np.float32)
                    r_ramp = np.linspace(prev_r, tgt_r, frames, dtype=np.float32)
                    buf[:, 0] *= l_ramp
                    buf[:, 1] *= r_ramp
                else:
                    if tgt_l != 1.0:
                        buf[:, 0] *= tgt_l
                    if tgt_r != 1.0:
                        buf[:, 1] *= tgt_r
                pk = float(np.max(np.abs(buf)))
                if pk > self._audio_peak_lin.get(ai, 0.0):
                    self._audio_peak_lin[ai] = pk
                out += buf

            # --- Metronome (post-track, pre-master clip) ---
            if metronome_buf is not None:
                out += metronome_buf[:frames]

            # --- Master bus ---
            if apply_master:
                mm = getattr(song, "master_mix", None)
                if mm is not None:
                    self._master_eq.process_inplace(out, mm.eq, sr)
                    tgt_mg = db_to_lin(float(mm.gain_db))
                else:
                    self._master_eq.reset()
                    tgt_mg = 1.0
                prev_mg = self._master_gain
                self._master_gain = tgt_mg
                if apply_smoothing and prev_mg != tgt_mg:
                    ramp = np.linspace(prev_mg, tgt_mg, frames, dtype=np.float32)
                    out *= ramp[:, None]
                elif tgt_mg != 1.0:
                    out *= tgt_mg
            else:
                self._master_eq.reset()

            pk_l = float(np.max(np.abs(out[:, 0])))
            pk_r = float(np.max(np.abs(out[:, 1])))
            cur_l, cur_r = self._master_peak_lin
            if pk_l > cur_l or pk_r > cur_r:
                self._master_peak_lin = (max(cur_l, pk_l), max(cur_r, pk_r))

        np.clip(out, -1.0, 1.0, out=out)
        return out


# ---------------------------------------------------------------------------
# Shared MIDI timeline compiler (RT AudioEngine & offline render.py)
# ---------------------------------------------------------------------------
@dataclass
class CompiledMidiTimeline:
    events: list[tuple[int, int, int, int, int, str, Any]] = field(default_factory=list)
    # tuple: (frame, seq, tidx, vch, orig_ch, kind, payload)
    # kind: "midi" | "sysex" | "chan_type"
    # tidx: -1 for global/metronome, else 0..n_tracks-1
    drum_map: list[bool] = field(default_factory=list)  # len = n_tracks + 1
    n_tracks: int = 0
    total_frames: int = 0
    time_shift: int = 0
    init_bends: dict[int, int] = field(default_factory=dict)
    song_kind: str = "plain"
    sample_rate: int = 44100


def _tempo_tick_to_seconds(time_base: int, tempo_events: list, tick: float) -> float:
    tb = max(1, int(time_base))
    points = tempo_events or [(0, 500000.0)]
    seconds = 0.0
    for i, (t0, upb) in enumerate(points):
        t1 = points[i + 1][0] if i + 1 < len(points) else None
        if t1 is None or tick <= t1:
            seconds += (tick - t0) * upb / 1e6 / tb
            return seconds
        seconds += (t1 - t0) * upb / 1e6 / tb
    return seconds


def _tail_ticks(song: model.Song, tempo_events: list, tail_sec: float) -> int:
    if tail_sec <= 0.0:
        return 0
    upb = tempo_events[-1][1] if tempo_events else 500000.0
    if upb <= 0:
        upb = 500000.0
    return max(0, int(round(tail_sec * 1e6 * song.time_base / upb)))


def _effective_init_bends(
    song: model.Song,
    exp: model.Expanded,
    song_kind: str,
    bend_override: int | None,
) -> dict[int, int]:
    """Mirror render._effective_init_bends & Player._effective_init_bends."""
    if bend_override is not None:
        val = max(1, min(24, int(bend_override)))
        return {ch: val for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
    if song_kind == "mt32" or song.ctrl_names.get("CM6"):
        bend = mt32gm.song_bend_range(song)
        return {ch: bend for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
    if song_kind == "gs":
        bends = {
            ch: v for ch, v in song.gsd_part_bends.items()
            if ch != mt32gm.DRUM_CHANNEL
        }
        for ch, v in mt32gm.extract_gs_sysex_bends(exp).items():
            if ch != mt32gm.DRUM_CHANNEL:
                bends[ch] = v
        return bends
    if getattr(song, "source_format", "") in ("rcp", "g36"):
        bends = {ch: 12 for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
        for ch, v in mt32gm.extract_gs_sysex_bends(exp).items():
            if ch != mt32gm.DRUM_CHANNEL:
                bends[ch] = v
        return bends
    return {}


def _ev_to_raw_bytes(ev: tuple) -> tuple[int, bytes] | None:
    """Convert expanded event tuple to (orig_ch, raw_midi_bytes_with_ch0)."""
    kind = ev[0]
    if kind == "note_on":
        _k, ch, note, vel = ev
        return ch, bytes([0x90, note & 0x7F, vel & 0x7F])
    if kind == "note_off":
        _k, ch, note = ev
        return ch, bytes([0x80, note & 0x7F, 64])
    if kind == "control":
        _k, ch, ctrl, val = ev
        return ch, bytes([0xB0, ctrl & 0x7F, val & 0x7F])
    if kind == "program":
        _k, ch, prog = ev
        return ch, bytes([0xC0, prog & 0x7F])
    if kind == "pitch":
        _k, ch, value = ev
        v = max(0, min(16383, int(value)))
        return ch, bytes([0xE0, v & 0x7F, (v >> 7) & 0x7F])
    if kind == "after_ch":
        _k, ch, val = ev
        return ch, bytes([0xD0, val & 0x7F])
    if kind == "after_key":
        _k, ch, note, val = ev
        return ch, bytes([0xA0, note & 0x7F, val & 0x7F])
    return None


def _rpn_bend_bytes(semis: int) -> list[bytes]:
    s = max(0, min(24, int(semis)))
    return [
        bytes([0xB0, 101, 0]),
        bytes([0xB0, 100, 0]),
        bytes([0xB0, 6, s]),
        bytes([0xB0, 38, 0]),
        bytes([0xB0, 101, 127]),
        bytes([0xB0, 100, 127]),
    ]


def compile_midi_timeline(
    song: model.Song,
    exp: model.Expanded,
    *,
    sample_rate: int = 44100,
    gm_translate: bool = True,
    program_overrides: dict[int, int] | None = None,
    bend_override: int | None = None,
    only_track_idx: int | None = None,
    tail_sec: float = 0.0,
    metronome: bool = False,
) -> CompiledMidiTimeline:
    """Compile an Expanded song into a frame-accurate per-track virtual-channel timeline.

    Each MIDI track ``tidx`` maps 1:1 to virtual channel ``vch = tidx``.
    An extra drum-typed virtual channel ``vch = len(song.tracks)`` is reserved
    for the metronome click.
    """
    sr = int(sample_rate)
    overrides = dict(program_overrides or {})
    song_kind = mt32gm.song_kind(song)
    init_bends = _effective_init_bends(song, exp, song_kind, bend_override)
    n_tracks = len(song.tracks)
    metro_vch = n_tracks

    skip_setup = bool(gm_translate and exp.start_time > 0)
    time_shift = exp.start_time if skip_setup else 0

    def _tick_to_frame(tick: int) -> int:
        t_shifted = max(0, int(tick) - time_shift)
        sec = _tempo_tick_to_seconds(song.time_base, exp.tempo_events, t_shifted)
        return max(0, int(round(sec * sr)))

    # Initial drum map per track virtual channel (plus metronome = drum).
    drum_map = [
        (t.ch_no == mt32gm.DRUM_CHANNEL) for t in song.tracks
    ] + [True]

    # Track -> initial MIDI channel mapping for GSD tones and bend ranges.
    track_ch_map: dict[int, int] = {
        ti: t.ch_no for ti, t in enumerate(song.tracks)
    }
    # If a track's initial midi_ch is OFF but it emits events on a channel, record it.
    first_event_ch: dict[int, int] = {}
    for (_tick, ev), tidx in zip(exp.events, exp.event_tracks):
        if tidx is not None and 0 <= tidx < n_tracks and tidx not in first_event_ch:
            if len(ev) >= 2 and ev[0] in ("note_on", "program", "control"):
                first_event_ch[tidx] = int(ev[1])
                if track_ch_map.get(tidx, -1) < 0:
                    track_ch_map[tidx] = int(ev[1])
                    drum_map[tidx] = (int(ev[1]) == mt32gm.DRUM_CHANNEL)

    items: list[tuple[int, int, int, int, int, str, Any]] = []
    seq = 0

    def _emit(frame: int, tidx: int, vch: int, orig_ch: int, kind: str, payload: Any) -> None:
        nonlocal seq
        items.append((frame, seq, tidx, vch, orig_ch, kind, payload))
        seq += 1

    def _emit_init_bends_all(frame: int) -> None:
        for ti in range(n_tracks):
            if only_track_idx is not None and ti != only_track_idx:
                continue
            if drum_map[ti]:
                continue
            ch = track_ch_map.get(ti, -1)
            if ch in init_bends:
                for rb in _rpn_bend_bytes(init_bends[ch]):
                    _emit(frame, ti, ti, ch, "midi", rb)

    def _emit_ctrl_part_setup(frame: int) -> None:
        gsd_params = getattr(song, "gsd_part_params", None) or {}
        gsd_tones = getattr(song, "gsd_part_tones", None) or {}
        cm6_params = getattr(song, "cm6_part_params", None) or {}
        if song_kind != "mt32" and (gsd_params or gsd_tones):
            for ti in range(n_tracks):
                if only_track_idx is not None and ti != only_track_idx:
                    continue
                ch = track_ch_map.get(ti, -1)
                is_d = drum_map[ti]
                tm = getattr(song.tracks[ti], "mix", None)
                if ch in gsd_params:
                    p = gsd_params[ch]
                    if not gm_translate and not is_d:
                        _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 0, int(p["bank_msb"]) & 0x7F]))
                        _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 32, 0]))
                    prog = int(p["program"]) & 0x7F
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    if not is_d or prog > 0 or ch in overrides:
                        _emit(frame, ti, ti, ch, "midi", bytes([0xC0, prog]))
                    _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 7, int(p["volume"]) & 0x7F]))
                    _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 10, int(p["pan"]) & 0x7F]))
                    if tm is None or tm.reverb_send is None:
                        _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 91, int(p["reverb"]) & 0x7F]))
                    if tm is None or tm.chorus_send is None:
                        _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 93, int(p["chorus"]) & 0x7F]))
                elif ch in gsd_tones:
                    prog = int(gsd_tones[ch]) & 0x7F
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    if not is_d or prog > 0 or ch in overrides:
                        _emit(frame, ti, ti, ch, "midi", bytes([0xC0, prog]))
        elif gm_translate and song_kind == "mt32" and cm6_params:
            for ti in range(n_tracks):
                if only_track_idx is not None and ti != only_track_idx:
                    continue
                ch = track_ch_map.get(ti, -1)
                if ch not in cm6_params:
                    continue
                is_d = drum_map[ti]
                tm = getattr(song.tracks[ti], "mix", None)
                p = cm6_params[ch]
                if not is_d and p.get("program") is not None:
                    prog = mt32gm.map_program(ch, int(p["program"]))
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    _emit(frame, ti, ti, ch, "midi", bytes([0xC0, prog & 0x7F]))
                elif ch in overrides:
                    _emit(frame, ti, ti, ch, "midi", bytes([0xC0, int(overrides[ch]) & 0x7F]))
                cc7 = max(0, min(127, round(int(p["level"]) * 127 / 100)))
                cc10 = max(0, min(127, round((14 - int(p["pan"])) * 127 / 14)))
                _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 7, cc7]))
                _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 10, cc10]))
                if tm is None or tm.reverb_send is None:
                    _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 91, 64 if p.get("reverb_on") else 0]))

    def _emit_mixer_sends_all(frame: int) -> None:
        for ti, t in enumerate(song.tracks):
            if only_track_idx is not None and ti != only_track_idx:
                continue
            tm = getattr(t, "mix", None)
            if tm is None:
                continue
            ch = track_ch_map.get(ti, -1)
            if tm.reverb_send is not None:
                _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 91, tm.reverb_send & 0x7F]))
            if tm.chorus_send is not None:
                _emit(frame, ti, ti, ch, "midi", bytes([0xB0, 93, tm.chorus_send & 0x7F]))

    # Track active drum state per virtual channel for mid-song channel changes.
    cur_drum = list(drum_map)

    def _emit_gs_bend_fanout(frame: int, bch: int, bsemis: int) -> None:
        if bch == mt32gm.DRUM_CHANNEL:
            return
        val = bend_override if bend_override is not None else bsemis
        for ti in range(n_tracks):
            if only_track_idx is not None and ti != only_track_idx:
                continue
            if track_ch_map.get(ti, -1) == bch and not cur_drum[ti]:
                for rb in _rpn_bend_bytes(val):
                    _emit(frame, ti, ti, bch, "midi", rb)

    # Initial setup at frame 0 (matching render.build_render_smf & Player._run).
    has_mt32_sx = any(mt32gm.is_mt32_sysex(sx) for _t, sx in exp.sysex_events)
    if gm_translate and has_mt32_sx:
        _emit(0, -1, 0, -1, "sysex", bytes(mt32gm.GM_RESET))
        _emit_init_bends_all(0)
    elif gm_translate and song_kind == "gs":
        _emit(0, -1, 0, -1, "sysex", bytes(mt32gm.GM_RESET))
        _emit_init_bends_all(0)
    elif init_bends:
        _emit_init_bends_all(0)

    # Materialize GSD/CM6 part parameters before mixer send overrides.
    _emit_ctrl_part_setup(0)

    # Apply initial mixer reverb/chorus send overrides at frame 0.
    _emit_mixer_sends_all(0)

    # Global SysEx events
    for tick, sx in exp.sysex_events:
        frame = _tick_to_frame(tick)
        if gm_translate and mt32gm.is_mt32_sysex(sx):
            continue
        gs_bend = mt32gm.parse_gs_bend_sysex(sx)
        if gs_bend is not None:
            bch, bsemis = gs_bend
            _emit_gs_bend_fanout(frame, bch, bsemis)
            if gm_translate:
                continue
        if gm_translate and song_kind == "gs" and mt32gm.is_gs_sysex(sx):
            continue
        _emit(frame, -1, 0, -1, "sysex", bytes(sx))
        if mt32gm.is_synth_reset_sysex(sx):
            if init_bends:
                _emit_init_bends_all(frame)
            if frame == 0:
                _emit_ctrl_part_setup(frame)
            _emit_mixer_sends_all(frame)

    # Musical track events
    for (tick, ev), tidx in zip(exp.events, exp.event_tracks):
        if tidx is None or tidx < 0 or tidx >= n_tracks:
            if only_track_idx is not None:
                continue
            continue
        if only_track_idx is not None and tidx != only_track_idx:
            continue
        frame = _tick_to_frame(tick)
        kind = ev[0]
        if kind == "sysex":
            sx = ev[1]
            if gm_translate and mt32gm.is_mt32_sysex(sx):
                continue
            gs_bend = mt32gm.parse_gs_bend_sysex(sx)
            if gs_bend is not None:
                bch, bsemis = gs_bend
                _emit_gs_bend_fanout(frame, bch, bsemis)
                if gm_translate:
                    continue
            if gm_translate and song_kind == "gs" and mt32gm.is_gs_sysex(sx):
                continue
            _emit(frame, tidx, tidx, track_ch_map.get(tidx, -1), "sysex", bytes(sx))
            if mt32gm.is_synth_reset_sysex(sx):
                if init_bends:
                    _emit_init_bends_all(frame)
                if frame == 0:
                    _emit_ctrl_part_setup(frame)
                _emit_mixer_sends_all(frame)
            continue

        if kind == "control":
            _k, ch, ctrl, val = ev
            if gm_translate and song_kind == "mt32":
                val = mt32gm.map_control(ch, ctrl, val)
            elif gm_translate and song_kind == "gs" and ctrl in (0, 32):
                continue
            # If user set an explicit mixer reverb/chorus send, keep it overriding song CC91/CC93.
            tm = getattr(song.tracks[tidx], "mix", None)
            if tm is not None:
                if ctrl == 91 and tm.reverb_send is not None:
                    val = tm.reverb_send
                elif ctrl == 93 and tm.chorus_send is not None:
                    val = tm.chorus_send
            _emit(frame, tidx, tidx, ch, "midi", bytes([0xB0, ctrl & 0x7F, val & 0x7F]))
            continue

        if kind == "program":
            _k, ch, prog = ev
            is_d = (ch == mt32gm.DRUM_CHANNEL)
            if is_d != cur_drum[tidx]:
                cur_drum[tidx] = is_d
                _emit(frame, tidx, tidx, ch, "chan_type", bytes([0xFF, 0x01, 1 if is_d else 0]))
            if gm_translate and song_kind == "mt32":
                prog = mt32gm.map_program(ch, prog)
            if ch in overrides:
                prog = int(overrides[ch]) & 0x7F
            _emit(frame, tidx, tidx, ch, "midi", bytes([0xC0, prog & 0x7F]))
            continue

        conv = _ev_to_raw_bytes(ev)
        if conv is None:
            continue
        orig_ch, raw = conv
        if kind == "note_on":
            is_d = (orig_ch == mt32gm.DRUM_CHANNEL)
            if is_d != cur_drum[tidx]:
                cur_drum[tidx] = is_d
                _emit(frame, tidx, tidx, orig_ch, "chan_type", bytes([0xFF, 0x01, 1 if is_d else 0]))
        _emit(frame, tidx, tidx, orig_ch, "midi", raw)

    # Optional metronome click track on dedicated drum virtual channel `metro_vch`.
    end_tick = max(0, int(exp.total_ticks) - time_shift) + _tail_ticks(song, exp.tempo_events, tail_sec)
    if metronome and only_track_idx is None:
        beat_ticks = max(1, song.time_base * 4 // max(1, song.beat_d))
        beat_n = max(1, song.beat_n)
        dur = max(1, beat_ticks // 4)
        base = exp.start_time
        idx = 0
        raw_end = exp.total_ticks
        while True:
            t = base + idx * beat_ticks
            if t >= raw_end:
                break
            accent = (idx % beat_n) == 0
            note = 76 if accent else 77
            vel = 100 if accent else 70
            _emit(_tick_to_frame(t), -1, metro_vch, mt32gm.DRUM_CHANNEL, "midi", bytes([0x90, note, vel]))
            _emit(_tick_to_frame(min(raw_end, t + dur)), -1, metro_vch, mt32gm.DRUM_CHANNEL, "midi", bytes([0x80, note, 64]))
            idx += 1

    items.sort(key=lambda it: (it[0], it[1]))
    total_sec = _tempo_tick_to_seconds(song.time_base, exp.tempo_events, end_tick)
    total_frames = max(0, int(round(total_sec * sr)))

    return CompiledMidiTimeline(
        events=items,
        drum_map=drum_map,
        n_tracks=n_tracks,
        total_frames=total_frames,
        time_shift=time_shift,
        init_bends=init_bends,
        song_kind=song_kind,
        sample_rate=sr,
    )

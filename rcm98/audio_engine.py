"""Real-time Audio Track playback engine and PCM/peak cache (Phase A2).

Decodes arbitrary audio files (WAV/MP3/FLAC/OGG/M4A/AIFF) via ``ffmpeg`` to
44.1 kHz stereo float32 PCM (in-memory numpy array, or ``np.memmap`` backed by
a temporary file for large assets > 32 MB), and mixes all Audio Tracks in real
time inside a ``sounddevice.OutputStream`` callback.

Supports:
  - sample-accurate timeline placement synced with the Song tempo map
  - global ``audio_offset_ms`` + per-clip ``offset_ms`` (negative trims head)
  - ``audio_latency_ms`` playback latency compensation
  - live MUTE / SOLO (cross-domain with MIDI tracks), gain (dB), and pan with
    per-block linear gain ramping to avoid click artifacts
  - trim in/out, fade in/out, deterministic ``render_block()`` for testing
  - cached 10 ms min/max peak envelopes for TUI waveform rendering (Phase A3)
"""

from __future__ import annotations

import atexit
import bisect
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from . import format_project, mixer as mixer_mod, model, mt32gm

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None  # type: ignore

# sounddevice calls Pa_Initialize() at import time, which fails in stripped
# environments (e.g. MCP stdio subprocesses without XDG_RUNTIME_DIR / Pulse).
# Lazy-load it only when real audio output is actually requested.
_sd_mod: Any = None
_sd_tried = False


def _get_sd():
    global _sd_mod, _sd_tried
    if not _sd_tried:
        _sd_tried = True
        try:
            import sounddevice as sd_mod  # type: ignore
            _sd_mod = sd_mod
        except Exception:
            _sd_mod = None
    return _sd_mod


SAMPLE_RATE = 44100
CHANNELS = 2
BLOCK_SIZE = 512
MEMMAP_THRESHOLD_BYTES = 32 * 1024 * 1024  # 32 MiB


def is_available(*, check_output: bool = True) -> bool:
    """Return True if numpy + ffmpeg (and optionally sounddevice) are usable."""
    if np is None or shutil.which("ffmpeg") is None:
        return False
    if check_output:
        return _get_sd() is not None
    return True


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _db_to_lin(db: float) -> float:
    return float(10.0 ** (_clamp(db, -60.0, 24.0) / 20.0))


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


def _clip_start_tick(song: model.Song, exp: model.Expanded, clip: model.AudioClip) -> int:
    nominal = model.nominal_measure_ticks(song)
    offsets = exp.measure_offsets or [0]
    sm = max(0, int(clip.start_meas))
    if sm < len(offsets):
        base = offsets[sm]
    else:
        base = offsets[-1] + (sm - (len(offsets) - 1)) * nominal
    return int(exp.start_time + base + max(0, int(clip.start_tick)))


def _meas_to_sec_timeline(song: model.Song, exp: model.Expanded, meas: int, time_shift: int = 0) -> float:
    nominal = model.nominal_measure_ticks(song)
    offsets = exp.measure_offsets or [0]
    m = max(0, int(meas))
    if m < len(offsets):
        base = offsets[m]
    else:
        base = offsets[-1] + (m - (len(offsets) - 1)) * nominal
    tick = int(exp.start_time + base)
    return _tempo_tick_to_seconds(song.time_base, exp.tempo_events, max(0, tick - time_shift))


@dataclass
class CachedAudio:
    path: str
    data: Any  # np.ndarray shape (N, 2), float32
    sample_rate: int
    duration_sec: float
    temp_path: str | None = None
    peaks: Any = None  # np.ndarray shape (M, 2) min/max
    peaks_bucket_ms: float = 0.0


@dataclass
class PreparedGainRegion:
    start_frame: int
    end_frame: int | None
    gain_lin: float
    ramp_frames: int


@dataclass
class PreparedClip:
    track_idx: int
    audio: CachedAudio
    timeline_start_frame: int
    source_start_frame: int
    length_frames: int
    fade_in_frames: int
    fade_out_frames: int
    clip_gain_lin: float


class AudioCache:
    """Thread-safe ffmpeg-to-float32 PCM cache with memmap fallback."""

    def __init__(self, sample_rate: int = SAMPLE_RATE):
        self.sample_rate = int(sample_rate)
        self._lock = threading.RLock()
        self._items: dict[tuple[str, int, int], CachedAudio] = {}
        self._by_path: dict[str, tuple[str, int, int]] = {}
        self._temp_files: set[str] = set()
        atexit.register(self.close)

    def get(self, path: str) -> CachedAudio | None:
        if np is None:
            return None
        full = os.path.abspath(os.path.expanduser(str(path or "")))
        if not full or not os.path.isfile(full):
            return None
        try:
            st = os.stat(full)
        except OSError:
            return None
        key = (full, int(st.st_mtime_ns), int(st.st_size))
        with self._lock:
            cached = self._items.get(key)
            if cached is not None:
                return cached

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        cmd = [
            ffmpeg,
            "-v", "error",
            "-i", full,
            "-f", "f32le",
            "-acodec", "pcm_f32le",
            "-ar", str(self.sample_rate),
            "-ac", str(CHANNELS),
            "pipe:1",
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            return None
        if proc.returncode != 0 or not proc.stdout:
            return None

        raw = proc.stdout
        frame_bytes = 4 * CHANNELS
        usable = (len(raw) // frame_bytes) * frame_bytes
        if usable <= 0:
            return None
        if usable != len(raw):
            raw = raw[:usable]

        temp_path: str | None = None
        if usable > MEMMAP_THRESHOLD_BYTES:
            tf = tempfile.NamedTemporaryFile(prefix="rcm98_pcm_", suffix=".f32", delete=False)
            try:
                tf.write(raw)
                tf.flush()
                temp_path = tf.name
            finally:
                tf.close()
            arr = np.memmap(temp_path, dtype=np.float32, mode="r").reshape(-1, CHANNELS)
        else:
            arr = np.frombuffer(raw, dtype=np.float32).copy().reshape(-1, CHANNELS)

        nframes = int(arr.shape[0])
        entry = CachedAudio(
            path=full,
            data=arr,
            sample_rate=self.sample_rate,
            duration_sec=nframes / float(self.sample_rate),
            temp_path=temp_path,
        )
        with self._lock:
            old_key = self._by_path.get(full)
            if old_key is not None and old_key != key:
                old = self._items.pop(old_key, None)
                if old is not None and old.temp_path:
                    self._remove_temp(old.temp_path)
            self._items[key] = entry
            self._by_path[full] = key
            if temp_path:
                self._temp_files.add(temp_path)
        return entry

    def get_peaks(self, path: str, bucket_ms: float = 10.0):
        """Return cached (M, 2) float32 min/max envelope for waveform display."""
        if np is None:
            return None
        entry = self.get(path)
        if entry is None:
            return None
        bms = max(1.0, float(bucket_ms))
        with self._lock:
            if entry.peaks is not None and abs(entry.peaks_bucket_ms - bms) < 1e-6:
                return entry.peaks
        bucket = max(1, int(round(entry.sample_rate * bms / 1000.0)))
        n = int(entry.data.shape[0])
        if n == 0:
            peaks = np.zeros((0, 2), dtype=np.float32)
        else:
            # Collapse stereo to mono while preserving peak magnitude sign.
            mono = 0.5 * (entry.data[:, 0] + entry.data[:, 1])
            n_buckets = (n + bucket - 1) // bucket
            pad = n_buckets * bucket - n
            if pad > 0:
                mono = np.pad(mono, (0, pad), mode="constant")
            blocks = mono.reshape(n_buckets, bucket)
            peaks = np.stack([blocks.min(axis=1), blocks.max(axis=1)], axis=1).astype(np.float32)
        with self._lock:
            entry.peaks = peaks
            entry.peaks_bucket_ms = bms
        return peaks

    def _remove_temp(self, path: str) -> None:
        self._temp_files.discard(path)
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

    def clear(self) -> None:
        with self._lock:
            for tp in list(self._temp_files):
                self._remove_temp(tp)
            self._items.clear()
            self._by_path.clear()

    def close(self) -> None:
        self.clear()


class AudioEngine:
    """Real-time mixer synchronized to RCM98's Player transport."""

    def __init__(
        self,
        song: model.Song,
        *,
        null_output: bool = False,
        sample_rate: int = SAMPLE_RATE,
        block_size: int = BLOCK_SIZE,
        cache: AudioCache | None = None,
    ):
        self.song = song
        self.null_output = bool(null_output)
        self.sample_rate = int(sample_rate)
        self.block_size = int(block_size)
        self.cache = cache if cache is not None else AudioCache(sample_rate=self.sample_rate)
        self._lock = threading.RLock()
        self.mixer = mixer_mod.MixerEngine(sample_rate=self.sample_rate)
        self._prepared: list[PreparedClip] = []
        self._track_auto: dict[int, list[PreparedGainRegion]] = {}
        self._dirty = True
        self._last_exp_id: int | None = None
        self._last_time_shift: int = 0
        self._frame_pos = 0
        self._played_frames = 0
        self._playing = False
        self._stream: Any = None
        self._track_gains: dict[int, tuple[float, float]] = {}
        self._audition_buf: Any = None
        self._audition_pos = 0
        self._audition_stream: Any = None
        self._plugin_latency_ms: float = 0.0
        # Unified audio-return MIDI path (Method B)
        self._midi_backend: Any = None
        self._midi_timeline: mixer_mod.CompiledMidiTimeline | None = None
        self._midi_event_frames: list[int] = []
        self._midi_cursor = 0
        self._midi_last_frame = -1
        self._midi_sounding: dict[int, set[int]] = {}
        self._midi_sent_send: dict[int, tuple[int | None, int | None]] = {}
        self._song_cc91: dict[int, int] = {}
        self._song_cc93: dict[int, int] = {}
        self._end_frame: int | None = None
        self._loop_bounds_frames: tuple[int, int] | None = None
        self._on_finished: Callable[[], None] | None = None
        self._on_loop: Callable[[int], None] | None = None
        self._ring: deque[tuple[int, Any]] = deque()
        self._ring_cond = threading.Condition()
        self._producer_thread: threading.Thread | None = None
        self._producer_stop = False
        self._produce_frame = 0
        self._produce_gen = 0
        self.last_error = ""

    # -- song / lifecycle ---------------------------------------------------
    def mark_dirty(self) -> None:
        with self._lock:
            self._dirty = True

    def set_song(self, song: model.Song) -> None:
        self.stop()
        with self._lock:
            self.song = song
            self._prepared = []
            self._track_auto = {}
            self._dirty = True
            self._track_gains.clear()
            self._midi_timeline = None
            self._midi_event_frames = []
            self._midi_cursor = 0
            self._midi_last_frame = -1
            self._midi_sounding.clear()
            self._midi_sent_send.clear()
            self._song_cc91.clear()
            self._song_cc93.clear()
            self.mixer.reset()
            self.mixer.reset_meters()

    def set_null_output(self, flag: bool) -> None:
        with self._lock:
            self.null_output = bool(flag)

    def set_plugin_latency_ms(self, latency_ms: float) -> None:
        """Set synth-plugin reported latency (ms) added to manual audio_latency_ms."""
        with self._lock:
            self._plugin_latency_ms = float(latency_ms)

    def attach_midi_backend(self, backend: Any | None) -> None:
        with self._lock:
            self._midi_backend = backend
            if backend is None:
                self._midi_timeline = None
                self._midi_event_frames = []

    def set_midi_timeline(
        self,
        timeline: mixer_mod.CompiledMidiTimeline | None,
        *,
        end_frame: int | None = None,
        loop_bounds_frames: tuple[int, int] | None = None,
        on_finished: Callable[[], None] | None = None,
        on_loop: Callable[[int], None] | None = None,
    ) -> None:
        with self._lock:
            self._midi_timeline = timeline
            self._midi_event_frames = [ev[0] for ev in timeline.events] if timeline else []
            self._midi_cursor = 0
            self._midi_last_frame = -1
            self._midi_sounding.clear()
            self._midi_sent_send.clear()
            self._song_cc91.clear()
            self._song_cc93.clear()
            song_kind = mt32gm.song_kind(self.song)
            gsd_p = (getattr(self.song, "gsd_part_params", None) or {}) if song_kind != "mt32" else {}
            cm6_p = (getattr(self.song, "cm6_part_params", None) or {}) if song_kind == "mt32" else {}
            for ti, tr in enumerate(self.song.tracks):
                cc = model.extract_track_initial_cc(tr)
                ch = tr.ch_no
                rv = cc["cc91"]
                cv = cc["cc93"]
                if rv is None and ch in gsd_p:
                    rv = gsd_p[ch].get("reverb")
                elif rv is None and ch in cm6_p:
                    rv = 64 if cm6_p[ch].get("reverb_on") else 0
                if cv is None and ch in gsd_p:
                    cv = gsd_p[ch].get("chorus")
                if rv is not None:
                    self._song_cc91[ti] = int(rv)
                if cv is not None:
                    self._song_cc93[ti] = int(cv)
            self._end_frame = end_frame
            self._loop_bounds_frames = loop_bounds_frames
            self._on_finished = on_finished
            self._on_loop = on_loop

    def set_loop_bounds_frames(self, bounds: tuple[int, int] | None) -> None:
        with self._lock:
            self._loop_bounds_frames = bounds

    def has_midi_return(self) -> bool:
        with self._lock:
            return (
                self._midi_backend is not None
                and hasattr(self._midi_backend, "send_events_and_render")
            )

    def current_sec(self) -> float:
        with self._lock:
            return max(0.0, self._played_frames / float(max(1, self.sample_rate)))

    def get_meters(self) -> dict[str, Any]:
        return self.mixer.get_meters(measured_midi=self.has_midi_return())

    def update_estimated_midi_meter(self, tidx: int, vel: int, cc7: int | None = None) -> None:
        self.mixer.update_estimated_midi_meter(tidx, vel, cc7)

    def sync_mute_solo_midi(self) -> None:
        """Enqueue note_off for newly silenced MIDI tracks during audio-return playback."""
        with self._lock:
            backend = self._midi_backend
            if backend is None or not hasattr(backend, "enqueue_live_event"):
                return
            for ti, notes in list(self._midi_sounding.items()):
                if not model.track_audible(self.song, ti):
                    for note in list(notes):
                        backend.enqueue_live_event(ti, bytes([0x80, note & 0x7F, 64]))
                    notes.clear()

    def _latency_frames(self) -> int:
        with self._lock:
            plugin_ms = self._plugin_latency_ms
        lat_ms = plugin_ms + float(getattr(self.song, "audio_latency_ms", 0.0))
        return int(round(lat_ms * self.sample_rate / 1000.0))

    # -- clip preparation ---------------------------------------------------
    def prepare(self, expanded: model.Expanded, time_shift: int = 0) -> list[PreparedClip]:
        """Decode and resolve all AudioClips against `expanded` tempo map.

        Includes muted/unsoloed tracks intentionally so live MUTE/SOLO toggles
        during playback respond immediately without re-decoding.
        """
        song = self.song
        sr = self.sample_rate
        global_off_ms = float(getattr(song, "audio_offset_ms", 0.0))
        prepared: list[PreparedClip] = []
        track_auto: dict[int, list[PreparedGainRegion]] = {}

        for ai, at in enumerate(song.audio_tracks):
            regs: list[PreparedGainRegion] = []
            for r in getattr(at, "gain_automation", None) or []:
                t0 = _meas_to_sec_timeline(song, expanded, r.start_meas, time_shift)
                sf = max(0, int(round(t0 * sr)))
                if r.end_meas is None:
                    ef = None
                else:
                    t1 = _meas_to_sec_timeline(song, expanded, r.end_meas, time_shift)
                    ef = max(sf, int(round(t1 * sr)))
                    if ef <= sf:
                        continue
                regs.append(
                    PreparedGainRegion(
                        start_frame=sf,
                        end_frame=ef,
                        gain_lin=_db_to_lin(float(r.gain_db)),
                        ramp_frames=max(0, int(round(max(0.0, float(r.ramp_sec)) * sr))),
                    )
                )
            if regs:
                track_auto[ai] = regs
            for clip in at.clips:
                resolved = format_project.resolve_audio_path(clip.path, song.source_path)
                audio = self.cache.get(resolved)
                if audio is None:
                    continue
                total_src = int(audio.data.shape[0])
                if total_src <= 0:
                    continue
                start_tick = _clip_start_tick(song, expanded, clip)
                tick_sec = _tempo_tick_to_seconds(
                    song.time_base, expanded.tempo_events, max(0, start_tick - time_shift)
                )
                raw_sec = tick_sec + (global_off_ms + float(clip.offset_ms)) / 1000.0
                trim_in = max(0.0, float(clip.trim_in_sec))
                if raw_sec < 0.0:
                    eff_trim_in = trim_in + (-raw_sec)
                    timeline_start_frame = 0
                else:
                    eff_trim_in = trim_in
                    timeline_start_frame = int(round(raw_sec * sr))

                src_start = int(round(eff_trim_in * sr))
                if src_start >= total_src:
                    continue

                if clip.trim_out_sec is not None:
                    src_end = min(total_src, int(round(max(0.0, float(clip.trim_out_sec)) * sr)))
                else:
                    src_end = total_src
                length = src_end - src_start
                if length <= 0:
                    continue

                fade_in = min(length, max(0, int(round(max(0.0, float(clip.fade_in_sec)) * sr))))
                fade_out = min(length, max(0, int(round(max(0.0, float(clip.fade_out_sec)) * sr))))
                prepared.append(
                    PreparedClip(
                        track_idx=ai,
                        audio=audio,
                        timeline_start_frame=timeline_start_frame,
                        source_start_frame=src_start,
                        length_frames=length,
                        fade_in_frames=fade_in,
                        fade_out_frames=fade_out,
                        clip_gain_lin=_db_to_lin(float(clip.gain_db)),
                    )
                )

        with self._lock:
            self._prepared = prepared
            self._track_auto = track_auto
            self._dirty = False
            self._last_exp_id = id(expanded)
            self._last_time_shift = int(time_shift)
        return prepared

    def audible_end_sec(self, expanded: model.Expanded | None = None, time_shift: int = 0) -> float:
        """Return latest end time (seconds) among audible AudioTracks."""
        if not self.song.audio_tracks:
            return 0.0
        with self._lock:
            if expanded is not None and (
                self._dirty or self._last_exp_id != id(expanded) or self._last_time_shift != int(time_shift)
            ):
                self.prepare(expanded, time_shift=time_shift)
            clips = list(self._prepared)
        max_end = 0
        for pc in clips:
            if not model.audio_track_audible(self.song, pc.track_idx):
                continue
            end_f = pc.timeline_start_frame + pc.length_frames
            if end_f > max_end:
                max_end = end_f
        return max_end / float(self.sample_rate)

    # -- mixing -------------------------------------------------------------
    def _target_track_lr(self, track_idx: int) -> tuple[float, float]:
        if not model.audio_track_audible(self.song, track_idx):
            return (0.0, 0.0)
        at = self.song.audio_tracks[track_idx]
        g = _db_to_lin(float(at.gain_db))
        pan = _clamp(float(at.pan), -1.0, 1.0)
        lg = g * min(1.0, 1.0 - pan)
        rg = g * min(1.0, 1.0 + pan)
        return (lg, rg)

    def render_audio_tracks_block(self, start_frame: int, frames: int) -> dict[int, Any]:
        """Render raw per-track AudioTrack PCM (clips + fades + gain_automation)."""
        out_tracks: dict[int, Any] = {}
        if np is None or frames <= 0:
            return out_tracks
        blk_start = int(start_frame)
        blk_end = blk_start + int(frames)
        with self._lock:
            clips = list(self._prepared)
            track_auto = {k: list(v) for k, v in self._track_auto.items()}

        for pc in clips:
            c_start = pc.timeline_start_frame
            c_end = c_start + pc.length_frames
            if c_end <= blk_start or c_start >= blk_end:
                continue
            ov_start = max(blk_start, c_start)
            ov_end = min(blk_end, c_end)
            n = ov_end - ov_start
            if n <= 0:
                continue
            dst_lo = ov_start - blk_start
            dst_hi = dst_lo + n
            rel_lo = ov_start - c_start
            src_lo = pc.source_start_frame + rel_lo
            src_hi = src_lo + n

            chunk = np.array(pc.audio.data[src_lo:src_hi], dtype=np.float32, copy=True)
            if pc.clip_gain_lin != 1.0:
                chunk *= pc.clip_gain_lin

            if pc.fade_in_frames > 0 and rel_lo < pc.fade_in_frames:
                pos = np.arange(rel_lo, rel_lo + n, dtype=np.float32)
                fi = np.clip(pos / float(pc.fade_in_frames), 0.0, 1.0)
                chunk *= fi[:, None]
            if pc.fade_out_frames > 0 and (rel_lo + n) > (pc.length_frames - pc.fade_out_frames):
                pos = np.arange(rel_lo, rel_lo + n, dtype=np.float32)
                rem = float(pc.length_frames) - pos
                fo = np.clip(rem / float(pc.fade_out_frames), 0.0, 1.0)
                chunk *= fo[:, None]

            regs = track_auto.get(pc.track_idx)
            if regs:
                pos_tl = np.arange(ov_start, ov_end, dtype=np.float32)
                env = np.ones(n, dtype=np.float32)
                for reg in regs:
                    if reg.end_frame is not None and reg.end_frame <= ov_start:
                        continue
                    if reg.start_frame >= ov_end:
                        continue
                    if reg.ramp_frames > 0:
                        rf = float(reg.ramp_frames)
                        w = np.clip((pos_tl - float(reg.start_frame)) / rf, 0.0, 1.0)
                        if reg.end_frame is not None:
                            w = np.minimum(w, np.clip((float(reg.end_frame) - pos_tl) / rf, 0.0, 1.0))
                    else:
                        if reg.end_frame is not None:
                            w = ((pos_tl >= reg.start_frame) & (pos_tl < reg.end_frame)).astype(np.float32)
                        else:
                            w = (pos_tl >= reg.start_frame).astype(np.float32)
                    env *= (1.0 + (reg.gain_lin - 1.0) * w)
                chunk *= env[:, None]

            tbuf = out_tracks.get(pc.track_idx)
            if tbuf is None:
                tbuf = np.zeros((frames, CHANNELS), dtype=np.float32)
                out_tracks[pc.track_idx] = tbuf
            tbuf[dst_lo:dst_hi] += chunk

        return out_tracks

    def _collect_midi_block_events(
        self,
        blk_start: int,
        frames: int,
        *,
        only_track_idx: int | None = None,
        live_mode: bool = False,
    ) -> list[tuple[int, int, bytes]]:
        out: list[tuple[int, int, bytes]] = []
        with self._lock:
            tl = self._midi_timeline
            backend = self._midi_backend
            if tl is None or backend is None:
                return out
            if live_mode:
                out.extend(backend.drain_live_events())
                # Detect live mixer reverb_send / chorus_send updates.
                for ti, t in enumerate(self.song.tracks):
                    tm = getattr(t, "mix", None)
                    cur = (
                        (None if tm is None else tm.reverb_send),
                        (None if tm is None else tm.chorus_send),
                    )
                    prev = self._midi_sent_send.get(ti)
                    if prev is None:
                        self._midi_sent_send[ti] = cur
                        continue
                    if cur[0] != prev[0]:
                        val91 = cur[0] if cur[0] is not None else self._song_cc91.get(ti, 40)
                        out.append((0, ti, bytes([0xB0, 91, val91 & 0x7F])))
                    if cur[1] != prev[1]:
                        val93 = cur[1] if cur[1] is not None else self._song_cc93.get(ti, 0)
                        out.append((0, ti, bytes([0xB0, 93, val93 & 0x7F])))
                    self._midi_sent_send[ti] = cur

            blk_end = blk_start + frames
            eframes = self._midi_event_frames
            events = tl.events
            if blk_start != self._midi_last_frame:
                idx = bisect.bisect_left(eframes, max(0, blk_start))
            else:
                idx = self._midi_cursor
            n = len(events)
            while idx < n:
                ev_f, _seq, tidx, vch, _orig_ch, kind, payload = events[idx]
                if ev_f >= blk_end:
                    break
                if ev_f < blk_start:
                    idx += 1
                    continue
                off = ev_f - blk_start
                if kind == "midi":
                    st = payload[0] & 0xF0 if payload else 0
                    if st == 0x90 and tidx >= 0:
                        if only_track_idx is not None:
                            if tidx != only_track_idx:
                                idx += 1
                                continue
                        elif live_mode and not model.track_audible(self.song, tidx):
                            idx += 1
                            continue
                        if len(payload) >= 3 and payload[2] > 0:
                            self._midi_sounding.setdefault(tidx, set()).add(payload[1] & 0x7F)
                    elif st == 0x80 and tidx >= 0 and len(payload) >= 2:
                        s = self._midi_sounding.get(tidx)
                        if s:
                            s.discard(payload[1] & 0x7F)
                    elif st == 0xB0 and tidx >= 0 and len(payload) >= 3:
                        ctrl_num = payload[1] & 0x7F
                        ctrl_val = payload[2] & 0x7F
                        if ctrl_num == 91:
                            rv = (
                                self.song.tracks[tidx].mix.reverb_send
                                if tidx < len(self.song.tracks)
                                else None
                            )
                            if rv is None:
                                self._song_cc91[tidx] = ctrl_val
                            elif live_mode:
                                payload = bytes([0xB0, 91, rv & 0x7F])
                        elif ctrl_num == 93:
                            cv = (
                                self.song.tracks[tidx].mix.chorus_send
                                if tidx < len(self.song.tracks)
                                else None
                            )
                            if cv is None:
                                self._song_cc93[tidx] = ctrl_val
                            elif live_mode:
                                payload = bytes([0xB0, 93, cv & 0x7F])
                    out.append((off, vch, payload))
                elif kind in ("sysex", "chan_type"):
                    out.append((off, vch, payload))
                idx += 1
            self._midi_cursor = idx
            self._midi_last_frame = blk_end
        return out

    def render_block(
        self,
        start_frame: int,
        frames: int,
        *,
        apply_smoothing: bool = True,
        only_track_idx: int | None = None,
        only_audio_idx: int | None = None,
        apply_master: bool = True,
        live_midi: bool = False,
    ):
        """Render `frames` stereo float32 samples starting at timeline `start_frame`."""
        if np is None:
            return None
        if frames <= 0:
            return np.zeros((0, CHANNELS), dtype=np.float32)

        midi_bufs: dict[int, Any] = {}
        metro_buf = None
        with self._lock:
            backend = self._midi_backend
            tl = self._midi_timeline
        if (
            backend is not None
            and tl is not None
            and only_audio_idx is None
            and hasattr(backend, "send_events_and_render")
        ):
            block_events = self._collect_midi_block_events(
                int(start_frame),
                int(frames),
                only_track_idx=only_track_idx,
                live_mode=live_midi,
            )
            ret = backend.send_events_and_render(int(frames), block_events)
            metro_vch = tl.n_tracks
            for vch, pcm in ret.items():
                if vch == metro_vch:
                    metro_buf = pcm
                else:
                    midi_bufs[vch] = pcm

        audio_bufs = (
            {}
            if (only_track_idx is not None or not self.song.audio_tracks)
            else self.render_audio_tracks_block(int(start_frame), int(frames))
        )

        return self.mixer.mix_block(
            self.song,
            int(frames),
            midi_bufs,
            audio_bufs,
            apply_smoothing=apply_smoothing,
            only_track_idx=only_track_idx,
            only_audio_idx=only_audio_idx,
            apply_master=apply_master,
            metronome_buf=metro_buf,
        )

    def _producer_loop(self, gen: int) -> None:
        bs = max(64, int(self.block_size))
        while True:
            with self._ring_cond:
                while (
                    not self._producer_stop
                    and self._produce_gen == gen
                    and len(self._ring) >= 3
                ):
                    self._ring_cond.wait(timeout=0.05)
                if self._producer_stop or self._produce_gen != gen:
                    return
                start_f = self._produce_frame
                end_f = self._end_frame
                loop_b = self._loop_bounds_frames
                on_fin = self._on_finished
                on_loop = self._on_loop

            # Check loop wrap / end-of-song before rendering the next block.
            if loop_b is not None and start_f >= loop_b[1]:
                loop_start = loop_b[0]
                with self._lock:
                    if self._midi_backend is not None and hasattr(self._midi_backend, "reset"):
                        try:
                            self._midi_backend.reset()
                        except Exception:
                            pass
                    self._midi_cursor = 0
                    self._midi_last_frame = -1
                    self._midi_sounding.clear()
                    # Re-apply setup/control/program events before loop_start when wrapping.
                    if self._midi_timeline is not None and loop_start > 0:
                        setup_ev = [
                            (0, vch, payload)
                            for f, _s, _ti, vch, _oc, kind, payload in self._midi_timeline.events
                            if f < loop_start and (
                                kind in ("sysex", "chan_type")
                                or (kind == "midi" and payload and (payload[0] & 0xF0) in (0xB0, 0xC0))
                            )
                        ]
                        if setup_ev and self._midi_backend is not None:
                            self._midi_backend.send_events_and_render(0, setup_ev)
                with self._ring_cond:
                    if self._produce_gen == gen:
                        self._produce_frame = loop_start
                if on_loop is not None:
                    on_loop(loop_start)
                continue

            if end_f is not None and start_f >= end_f and loop_b is None:
                with self._ring_cond:
                    while (
                        not self._producer_stop
                        and self._produce_gen == gen
                        and len(self._ring) > 0
                    ):
                        self._ring_cond.wait(timeout=0.02)
                    if self._producer_stop or self._produce_gen != gen:
                        return
                if on_fin is not None:
                    on_fin()
                return

            try:
                blk = self.render_block(start_f, bs, apply_smoothing=True, live_midi=True)
            except Exception as exc:
                self.last_error = str(exc)
                blk = np.zeros((bs, CHANNELS), dtype=np.float32) if np is not None else None

            with self._ring_cond:
                if self._producer_stop or self._produce_gen != gen:
                    return
                if blk is not None:
                    self._ring.append((start_f, blk))
                self._produce_frame = start_f + bs
                self._ring_cond.notify_all()

    def _callback(self, outdata, frames, _time_info, _status) -> None:
        if not self._playing or np is None:
            outdata.fill(0.0)
            return
        if self.has_midi_return() and self._midi_timeline is not None:
            item = None
            with self._ring_cond:
                if self._ring:
                    item = self._ring.popleft()
                    self._ring_cond.notify_all()
            if item is None:
                outdata.fill(0.0)
                return
            blk_start, blk = item
            if blk.shape[0] == frames:
                outdata[:] = blk
            elif blk.shape[0] > frames:
                outdata[:] = blk[:frames]
            else:
                outdata[: blk.shape[0]] = blk
                outdata[blk.shape[0] :] = 0.0
            with self._lock:
                self._played_frames = blk_start + frames
            return

        with self._lock:
            start = self._frame_pos
            self._frame_pos += frames
            self._played_frames = max(0, start + frames)
        block = self.render_block(start, frames, apply_smoothing=True)
        if block is None:
            outdata.fill(0.0)
        else:
            outdata[:] = block

    # -- transport ----------------------------------------------------------
    def start(self, base_sec: float, expanded: model.Expanded | None = None, time_shift: int = 0) -> None:
        """Prepare (if needed) and start real-time audio output at `base_sec`."""
        use_midi_return = self.has_midi_return() and self._midi_timeline is not None
        if not self.song.audio_tracks and not use_midi_return:
            self.stop()
            return
        if expanded is not None and self.song.audio_tracks and (
            self._dirty or self._last_exp_id != id(expanded) or self._last_time_shift != int(time_shift)
        ):
            self.prepare(expanded, time_shift=time_shift)

        base_frame = int(round(max(0.0, float(base_sec)) * self.sample_rate))
        with self._lock:
            self._frame_pos = base_frame - (0 if use_midi_return else self._latency_frames())
            self._played_frames = base_frame
            self._track_gains = {
                ti: self._target_track_lr(ti) for ti in range(len(self.song.audio_tracks))
            }
            self.mixer.reset()
            self.mixer.seed_gains(self.song)
            self._playing = True
            should_open = (not self.null_output) and is_available() and self._stream is None

        if use_midi_return:
            with self._ring_cond:
                self._ring.clear()
                self._producer_stop = False
                self._produce_gen += 1
                gen = self._produce_gen
                self._produce_frame = base_frame
            # Pre-send setup events at frame 0 when starting past frame 0.
            if base_frame > 0 and self._midi_timeline is not None and self._midi_backend is not None:
                pre_ev = [
                    (0, vch, payload)
                    for f, _s, _ti, vch, _oc, kind, payload in self._midi_timeline.events
                    if f < base_frame and kind in ("sysex", "chan_type")
                    or (f < base_frame and kind == "midi" and (payload[0] & 0xF0) in (0xB0, 0xC0))
                ]
                if pre_ev:
                    try:
                        self._midi_backend.send_events_and_render(0, pre_ev)
                    except Exception:
                        pass
            if not self.null_output and is_available():
                t = threading.Thread(target=self._producer_loop, args=(gen,), daemon=True)
                self._producer_thread = t
                t.start()
                # Wait briefly for initial pre-buffer so playback begins smoothly.
                t_wait = time.monotonic() + 0.15
                with self._ring_cond:
                    while len(self._ring) < 2 and time.monotonic() < t_wait and not self._producer_stop:
                        self._ring_cond.wait(timeout=0.01)

        if should_open:
            sd_mod = _get_sd()
            if sd_mod is not None:
                try:
                    stream = sd_mod.OutputStream(
                        samplerate=self.sample_rate,
                        channels=CHANNELS,
                        dtype="float32",
                        blocksize=self.block_size,
                        callback=self._callback,
                    )
                    stream.start()
                    with self._lock:
                        if self._playing:
                            self._stream = stream
                        else:
                            stream.stop()
                            stream.close()
                    self.last_error = ""
                except Exception as exc:
                    self.last_error = str(exc)

    def seek(self, base_sec: float) -> None:
        """Jump audio playhead immediately without closing the output stream."""
        base_frame = int(round(max(0.0, float(base_sec)) * self.sample_rate))
        with self._lock:
            self._frame_pos = base_frame - (0 if self.has_midi_return() else self._latency_frames())
            self._played_frames = base_frame
            self._midi_cursor = 0
            self._midi_last_frame = -1
        with self._ring_cond:
            self._ring.clear()
            self._produce_frame = base_frame
            self._ring_cond.notify_all()

    def stop(self) -> None:
        """Stop playback and close any active OutputStream."""
        with self._lock:
            self._playing = False
            stream = self._stream
            self._stream = None
        with self._ring_cond:
            self._producer_stop = True
            self._produce_gen += 1
            self._ring.clear()
            self._ring_cond.notify_all()
        prod = self._producer_thread
        self._producer_thread = None
        if prod is not None and prod.is_alive() and prod is not threading.current_thread():
            prod.join(timeout=1.0)
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def audition_midi_note(
        self,
        vch: int,
        note: int,
        vel: int = 100,
        dur: float = 0.35,
        *,
        is_drum: bool = False,
        program: int | None = None,
    ) -> bool:
        """One-shot MIDI note audition through the audio-return backend + MixerEngine."""
        with self._lock:
            backend = self._midi_backend
            playing = self._playing
        if backend is None or not hasattr(backend, "send_events_and_render"):
            return False
        if playing:
            # While playing, inject directly into the live producer queue.
            if program is not None:
                backend.enqueue_live_event(vch, bytes([0xC0, int(program) & 0x7F]))
            backend.enqueue_live_event(vch, bytes([0x90, note & 0x7F, max(1, min(127, int(vel)))]))

            def _off_job():
                time.sleep(max(0.05, float(dur)))
                backend.enqueue_live_event(vch, bytes([0x80, note & 0x7F, 64]))

            threading.Thread(target=_off_job, daemon=True).start()
            return True

        if self.null_output or not is_available():
            return True

        def _preview_job():
            sr = self.sample_rate
            bs = self.block_size
            note_frames = max(1, int(round(max(0.05, float(dur)) * sr)))
            tail_frames = int(round(0.3 * sr))
            total = note_frames + tail_frames
            chunks = []
            try:
                ev_list = [(0, vch, bytes([0xFF, 0x01, 1 if is_drum else 0]))]
                if program is not None:
                    ev_list.append((0, vch, bytes([0xC0, int(program) & 0x7F])))
                ev_list.append((0, vch, bytes([0x90, note & 0x7F, max(1, min(127, int(vel)))])))
                backend.send_events_and_render(0, ev_list)
                pos = 0
                sent_off = False
                while pos < total:
                    n = min(bs, total - pos)
                    evs = []
                    if not sent_off and pos + n >= note_frames:
                        evs.append((max(0, note_frames - pos), vch, bytes([0x80, note & 0x7F, 64])))
                        sent_off = True
                    ret = backend.send_events_and_render(n, evs)
                    mixed = self.mixer.mix_block(
                        self.song, n, ret, {}, apply_smoothing=False, apply_master=True
                    )
                    if mixed is not None:
                        chunks.append(mixed)
                    pos += n
                if not chunks:
                    return
                buf = np.concatenate(chunks, axis=0)
                sd_mod = _get_sd()
                if sd_mod is not None:
                    sd_mod.play(buf, samplerate=sr, blocking=True)
            except Exception as exc:
                self.last_error = str(exc)

        threading.Thread(target=_preview_job, daemon=True).start()
        return True

    def audition_clip(self, audio_track_idx: int, clip_idx: int = 0, max_sec: float = 4.0) -> bool:
        """One-shot preview of a clip (Phase A3 edit-screen 'N' / MCP)."""
        if not (0 <= audio_track_idx < len(self.song.audio_tracks)):
            return False
        at = self.song.audio_tracks[audio_track_idx]
        if not (0 <= clip_idx < len(at.clips)):
            return False
        clip = at.clips[clip_idx]
        resolved = format_project.resolve_audio_path(clip.path, self.song.source_path)
        audio = self.cache.get(resolved)
        if audio is None:
            return False
        sr = self.sample_rate
        s_lo = max(0, int(round(max(0.0, float(clip.trim_in_sec)) * sr)))
        total = int(audio.data.shape[0])
        if s_lo >= total:
            return False
        max_frames = max(1, int(round(max(0.05, float(max_sec)) * sr)))
        s_hi = min(total, s_lo + max_frames)
        if clip.trim_out_sec is not None:
            s_hi = min(s_hi, max(s_lo, int(round(float(clip.trim_out_sec) * sr))))
        if s_hi <= s_lo:
            return False

        if self.null_output or not is_available():
            return True

        buf = np.array(audio.data[s_lo:s_hi], dtype=np.float32, copy=True)
        g = _db_to_lin(float(at.gain_db) + float(clip.gain_db))
        pan = _clamp(float(at.pan), -1.0, 1.0)
        buf[:, 0] *= g * min(1.0, 1.0 - pan)
        buf[:, 1] *= g * min(1.0, 1.0 + pan)
        np.clip(buf, -1.0, 1.0, out=buf)

        def _play_job():
            sd_mod = _get_sd()
            if sd_mod is None:
                return
            try:
                sd_mod.play(buf, samplerate=sr, blocking=True)
            except Exception as exc:
                self.last_error = str(exc)

        threading.Thread(target=_play_job, daemon=True).start()
        return True

    def close(self) -> None:
        self.stop()
        self.cache.close()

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
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from typing import Any

from . import format_project, model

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
        self._prepared: list[PreparedClip] = []
        self._dirty = True
        self._last_exp_id: int | None = None
        self._last_time_shift: int = 0
        self._frame_pos = 0
        self._playing = False
        self._stream: Any = None
        self._track_gains: dict[int, tuple[float, float]] = {}
        self._audition_buf: Any = None
        self._audition_pos = 0
        self._audition_stream: Any = None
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
            self._dirty = True
            self._track_gains.clear()

    def set_null_output(self, flag: bool) -> None:
        with self._lock:
            self.null_output = bool(flag)

    def _latency_frames(self) -> int:
        lat_ms = float(getattr(self.song, "audio_latency_ms", 0.0))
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

        for ai, at in enumerate(song.audio_tracks):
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

    def render_block(self, start_frame: int, frames: int, *, apply_smoothing: bool = True):
        """Render `frames` stereo float32 samples starting at timeline `start_frame`."""
        if np is None:
            return None
        out = np.zeros((frames, CHANNELS), dtype=np.float32)
        if frames <= 0:
            return out
        blk_start = int(start_frame)
        blk_end = blk_start + int(frames)

        with self._lock:
            clips = list(self._prepared)
            # Compute target & ramped gains once per track for this block.
            track_targets: dict[int, tuple[float, float]] = {}
            track_prevs: dict[int, tuple[float, float]] = {}
            for ti in range(len(self.song.audio_tracks)):
                tgt = self._target_track_lr(ti)
                prev = self._track_gains.get(ti, tgt)
                track_targets[ti] = tgt
                track_prevs[ti] = prev
                self._track_gains[ti] = tgt

        for pc in clips:
            c_start = pc.timeline_start_frame
            c_end = c_start + pc.length_frames
            if c_end <= blk_start or c_start >= blk_end:
                continue
            prev_l, prev_r = track_prevs.get(pc.track_idx, (0.0, 0.0))
            tgt_l, tgt_r = track_targets.get(pc.track_idx, (0.0, 0.0))
            if prev_l == 0.0 and prev_r == 0.0 and tgt_l == 0.0 and tgt_r == 0.0:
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

            # Fade-in / fade-out envelopes
            if pc.fade_in_frames > 0 and rel_lo < pc.fade_in_frames:
                pos = np.arange(rel_lo, rel_lo + n, dtype=np.float32)
                fi = np.clip(pos / float(pc.fade_in_frames), 0.0, 1.0)
                chunk *= fi[:, None]
            if pc.fade_out_frames > 0 and (rel_lo + n) > (pc.length_frames - pc.fade_out_frames):
                pos = np.arange(rel_lo, rel_lo + n, dtype=np.float32)
                rem = float(pc.length_frames) - pos
                fo = np.clip(rem / float(pc.fade_out_frames), 0.0, 1.0)
                chunk *= fo[:, None]

            # Track gain/pan with optional per-block linear ramp (anti-click)
            if apply_smoothing and (prev_l != tgt_l or prev_r != tgt_r):
                l_full = np.linspace(prev_l, tgt_l, frames, dtype=np.float32)
                r_full = np.linspace(prev_r, tgt_r, frames, dtype=np.float32)
                chunk[:, 0] *= l_full[dst_lo:dst_hi]
                chunk[:, 1] *= r_full[dst_lo:dst_hi]
            else:
                chunk[:, 0] *= tgt_l
                chunk[:, 1] *= tgt_r

            out[dst_lo:dst_hi] += chunk

        np.clip(out, -1.0, 1.0, out=out)
        return out

    def _callback(self, outdata, frames, _time_info, _status) -> None:
        if not self._playing or np is None:
            outdata.fill(0.0)
            return
        with self._lock:
            start = self._frame_pos
            self._frame_pos += frames
        block = self.render_block(start, frames, apply_smoothing=True)
        if block is None:
            outdata.fill(0.0)
        else:
            outdata[:] = block

    # -- transport ----------------------------------------------------------
    def start(self, base_sec: float, expanded: model.Expanded | None = None, time_shift: int = 0) -> None:
        """Prepare (if needed) and start real-time audio output at `base_sec`."""
        if not self.song.audio_tracks:
            self.stop()
            return
        if expanded is not None and (
            self._dirty or self._last_exp_id != id(expanded) or self._last_time_shift != int(time_shift)
        ):
            self.prepare(expanded, time_shift=time_shift)

        with self._lock:
            self._frame_pos = int(round(max(0.0, float(base_sec)) * self.sample_rate)) - self._latency_frames()
            # Initialize per-track gains to current targets so playback starts cleanly.
            self._track_gains = {
                ti: self._target_track_lr(ti) for ti in range(len(self.song.audio_tracks))
            }
            self._playing = True
            should_open = (not self.null_output) and is_available() and self._stream is None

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
        with self._lock:
            self._frame_pos = int(round(max(0.0, float(base_sec)) * self.sample_rate)) - self._latency_frames()

    def stop(self) -> None:
        """Stop playback and close any active OutputStream."""
        with self._lock:
            self._playing = False
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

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

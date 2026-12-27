"""Sidecar project persistence (``<stem>.rcm98.json``) for Audio Tracks.

Preserves 100% binary compatibility with RCP / R36 / G36 / SMF by storing
audio-track metadata and alignment offsets in a UTF-8 JSON sidecar alongside
the sequence file (same convention as ``.cm6`` / ``.gsd`` control files).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import wave
from typing import Any

from . import model

SIDECAR_SUFFIX = ".rcm98.json"
SIDECAR_VERSION = 1
AUDIO_INPUT_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aif", ".aiff")


def sidecar_path(song_path: str) -> str:
    """Return the sidecar JSON path for a sequence file path."""
    base, _ext = os.path.splitext(str(song_path))
    return f"{base}{SIDECAR_SUFFIX}"


def resolve_audio_path(clip_path: str, song_path: str = "") -> str:
    """Resolve an AudioClip path against the song file's directory if relative."""
    raw = os.path.expanduser(str(clip_path or "").strip())
    if not raw:
        return ""
    if os.path.isabs(raw):
        return raw
    if song_path:
        base_dir = os.path.dirname(os.path.abspath(os.path.expanduser(str(song_path))))
        cand = os.path.abspath(os.path.join(base_dir, raw))
        if os.path.exists(cand):
            return cand
        return cand
    return os.path.abspath(raw)


def relativize_audio_path(clip_path: str, song_path: str) -> str:
    """Prefer a short relative path from `song_path`'s dir when practical."""
    raw = os.path.expanduser(str(clip_path or "").strip())
    if not raw or not song_path:
        return raw
    abs_clip = resolve_audio_path(raw, song_path)
    base_dir = os.path.dirname(os.path.abspath(os.path.expanduser(str(song_path))))
    try:
        rel = os.path.relpath(abs_clip, base_dir)
    except ValueError:
        return abs_clip
    parts = rel.split(os.sep)
    up_count = sum(1 for p in parts if p == "..")
    if up_count <= 2:
        return rel
    return abs_clip


def probe_audio_file(path: str) -> dict[str, Any]:
    """Inspect duration, sample rate, channels, and codec via ffprobe (or wave)."""
    info: dict[str, Any] = {
        "duration_sec": None,
        "sample_rate": None,
        "channels": None,
        "codec": None,
    }
    full = os.path.expanduser(str(path or ""))
    if not full or not os.path.isfile(full):
        return info

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        cmd = [
            ffprobe,
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            full,
        ]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                fmt = data.get("format") or {}
                if fmt.get("duration") is not None:
                    try:
                        info["duration_sec"] = round(float(fmt["duration"]), 4)
                    except (TypeError, ValueError):
                        pass
                for st in data.get("streams") or []:
                    if st.get("codec_type") == "audio":
                        if info["duration_sec"] is None and st.get("duration") is not None:
                            try:
                                info["duration_sec"] = round(float(st["duration"]), 4)
                            except (TypeError, ValueError):
                                pass
                        if st.get("sample_rate") is not None:
                            try:
                                info["sample_rate"] = int(st["sample_rate"])
                            except (TypeError, ValueError):
                                pass
                        if st.get("channels") is not None:
                            try:
                                info["channels"] = int(st["channels"])
                            except (TypeError, ValueError):
                                pass
                        if st.get("codec_name"):
                            info["codec"] = str(st["codec_name"])
                        break
                if info["duration_sec"] is not None or info["sample_rate"] is not None:
                    return info
        except (OSError, json.JSONDecodeError, ValueError):
            pass

    if full.lower().endswith(".wav"):
        try:
            with wave.open(full, "rb") as wf:
                fr = wf.getframerate()
                nf = wf.getnframes()
                info["sample_rate"] = int(fr)
                info["channels"] = int(wf.getnchannels())
                info["duration_sec"] = round(nf / float(fr), 4) if fr > 0 else 0.0
                info["codec"] = "pcm"
        except Exception:
            pass
    return info


def _has_sidecar_state(song: model.Song) -> bool:
    return bool(
        song.audio_tracks
        or float(getattr(song, "audio_offset_ms", 0.0)) != 0.0
        or float(getattr(song, "audio_latency_ms", 0.0)) != 0.0
    )


def save_sidecar(song: model.Song, song_path: str) -> str | None:
    """Write ``<stem>.rcm98.json`` when audio metadata exists (or already existed).

    Leaves pure MIDI songs untouched (returns None and creates no sidecar file).
    """
    dest = sidecar_path(os.path.abspath(os.path.expanduser(str(song_path))))
    has_state = _has_sidecar_state(song)
    if not has_state and not os.path.exists(dest):
        return None

    payload = {
        "version": SIDECAR_VERSION,
        "audio_offset_ms": float(getattr(song, "audio_offset_ms", 0.0)),
        "audio_latency_ms": float(getattr(song, "audio_latency_ms", 0.0)),
        "audio_tracks": [
            {
                "name": str(at.name),
                "muted": bool(at.muted),
                "solo": bool(at.solo),
                "gain_db": float(at.gain_db),
                "pan": float(at.pan),
                "clips": [
                    {
                        "path": relativize_audio_path(c.path, song_path),
                        "start_meas": int(c.start_meas),
                        "start_tick": int(c.start_tick),
                        "offset_ms": float(c.offset_ms),
                        "trim_in_sec": float(c.trim_in_sec),
                        "trim_out_sec": None if c.trim_out_sec is None else float(c.trim_out_sec),
                        "fade_in_sec": float(c.fade_in_sec),
                        "fade_out_sec": float(c.fade_out_sec),
                        "gain_db": float(c.gain_db),
                    }
                    for c in at.clips
                ],
            }
            for at in song.audio_tracks
        ],
    }

    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return dest


def load_sidecar(song: model.Song, song_path: str) -> bool:
    """Load ``<stem>.rcm98.json`` into `song` if present. Never raises on bad data."""
    if not song_path:
        return False
    sc = sidecar_path(os.path.abspath(os.path.expanduser(str(song_path))))
    if not os.path.isfile(sc):
        return False

    try:
        with open(sc, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            song.warnings.append(f"Invalid sidecar JSON (expected object): {os.path.basename(sc)}")
            return False
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        song.warnings.append(f"Failed to read sidecar {os.path.basename(sc)}: {exc}")
        return False

    try:
        song.audio_offset_ms = float(data.get("audio_offset_ms", 0.0))
        song.audio_latency_ms = float(data.get("audio_latency_ms", 0.0))
        raw_tracks = data.get("audio_tracks") or []
        if not isinstance(raw_tracks, list):
            raise ValueError("audio_tracks must be a list")
        tracks: list[model.AudioTrack] = []
        for rt in raw_tracks:
            if not isinstance(rt, dict):
                raise ValueError("audio track entry must be an object")
            raw_clips = rt.get("clips") or []
            if not isinstance(raw_clips, list):
                raise ValueError("clips must be a list")
            clips: list[model.AudioClip] = []
            for rc in raw_clips:
                if not isinstance(rc, dict):
                    raise ValueError("clip entry must be an object")
                c_path = str(rc.get("path", ""))
                trim_out = rc.get("trim_out_sec")
                clip = model.AudioClip(
                    path=c_path,
                    start_meas=max(0, int(rc.get("start_meas", 0))),
                    start_tick=max(0, int(rc.get("start_tick", 0))),
                    offset_ms=float(rc.get("offset_ms", 0.0)),
                    trim_in_sec=max(0.0, float(rc.get("trim_in_sec", 0.0))),
                    trim_out_sec=None if trim_out is None else max(0.0, float(trim_out)),
                    fade_in_sec=max(0.0, float(rc.get("fade_in_sec", 0.0))),
                    fade_out_sec=max(0.0, float(rc.get("fade_out_sec", 0.0))),
                    gain_db=max(-60.0, min(12.0, float(rc.get("gain_db", 0.0)))),
                )
                resolved = resolve_audio_path(c_path, song_path)
                if not resolved or not os.path.isfile(resolved):
                    song.warnings.append(f"Audio file not found: {c_path}")
                clips.append(clip)
            tracks.append(
                model.AudioTrack(
                    name=str(rt.get("name", "")),
                    muted=bool(rt.get("muted", False)),
                    solo=bool(rt.get("solo", False)),
                    gain_db=max(-60.0, min(12.0, float(rt.get("gain_db", 0.0)))),
                    pan=max(-1.0, min(1.0, float(rt.get("pan", 0.0)))),
                    clips=clips,
                )
            )
        song.audio_tracks = tracks
    except (TypeError, ValueError) as exc:
        song.warnings.append(f"Invalid sidecar data in {os.path.basename(sc)}: {exc}")
        return False

    return True

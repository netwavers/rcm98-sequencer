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
SIDECAR_VERSION = 2
AUDIO_INPUT_EXTS = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aif", ".aiff")
_KNOWN_KEYS = frozenset({
    "version",
    "time_base",
    "tempo",
    "audio_offset_ms",
    "audio_latency_ms",
    "audio_tracks",
    "track_st_shift_ext",
    "a2m_links",
    "sections",
    "mixer",
})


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
    tempo = float(getattr(song, "tempo", 120.0))
    has_frac_tempo = abs(tempo - round(tempo)) > 1e-6
    has_ext_st_shift = any(abs(int(t.st_shift)) > 127 for t in song.tracks)
    has_extras = bool(getattr(song, "sidecar_extras", None))
    has_links = bool(getattr(song, "a2m_links", None))
    has_sections = bool(getattr(song, "sections", None))
    has_mixer = (
        any(not getattr(t, "mix", model.TrackMix()).is_default() for t in song.tracks)
        or any(not getattr(at, "eq", model.Eq3Band()).is_flat() for at in song.audio_tracks)
        or not getattr(song, "master_mix", model.MasterMix()).is_default()
    )
    return bool(
        song.audio_tracks
        or float(getattr(song, "audio_offset_ms", 0.0)) != 0.0
        or float(getattr(song, "audio_latency_ms", 0.0)) != 0.0
        or has_frac_tempo
        or has_ext_st_shift
        or has_extras
        or has_links
        or has_sections
        or has_mixer
    )


def save_sidecar(song: model.Song, song_path: str) -> str | None:
    """Write ``<stem>.rcm98.json`` when sidecar metadata exists (or already existed).

    Leaves pure MIDI songs (integer tempo, no AudioTracks/extras) untouched.
    """
    dest = sidecar_path(os.path.abspath(os.path.expanduser(str(song_path))))
    has_state = _has_sidecar_state(song)
    if not has_state and not os.path.exists(dest):
        return None

    payload: dict[str, Any] = {
        "version": SIDECAR_VERSION,
        "time_base": int(song.time_base),
        "tempo": round(float(getattr(song, "tempo", 120.0)), 4),
        "audio_offset_ms": float(getattr(song, "audio_offset_ms", 0.0)),
        "audio_latency_ms": float(getattr(song, "audio_latency_ms", 0.0)),
    }
    ext_st = {
        str(i): int(t.st_shift)
        for i, t in enumerate(song.tracks)
        if abs(int(t.st_shift)) > 127
    }
    if ext_st:
        payload["track_st_shift_ext"] = ext_st

    links = getattr(song, "a2m_links", None)
    if isinstance(links, dict) and links:
        payload["a2m_links"] = {str(int(k)): int(v) for k, v in links.items()}

    extras = getattr(song, "sidecar_extras", None)
    if isinstance(extras, dict):
        for k, v in extras.items():
            if k not in _KNOWN_KEYS:
                payload[k] = v

    sections = getattr(song, "sections", None) or []
    if sections:
        payload["sections"] = [
            {
                "meas": int(s.meas),
                "name": str(s.name),
                **({"lyrics": str(s.lyrics)} if s.lyrics else {}),
            }
            for s in sorted(sections, key=lambda x: x.meas)
        ]

    mixer_tracks: dict[str, Any] = {}
    for i, t in enumerate(song.tracks):
        tm = getattr(t, "mix", None)
        if tm is None or tm.is_default():
            continue
        entry: dict[str, Any] = {
            "gain_db": round(float(tm.gain_db), 3),
            "pan": round(float(tm.pan), 4),
        }
        if not tm.eq.is_flat():
            entry["eq"] = {
                "low_db": round(float(tm.eq.low_db), 3),
                "mid_db": round(float(tm.eq.mid_db), 3),
                "high_db": round(float(tm.eq.high_db), 3),
            }
        if tm.reverb_send is not None:
            entry["reverb_send"] = max(0, min(127, int(tm.reverb_send)))
        if tm.chorus_send is not None:
            entry["chorus_send"] = max(0, min(127, int(tm.chorus_send)))
        mixer_tracks[str(i)] = entry

    mixer_obj: dict[str, Any] = {}
    if mixer_tracks:
        mixer_obj["tracks"] = mixer_tracks
    mm = getattr(song, "master_mix", None)
    if mm is not None and not mm.is_default():
        master_entry: dict[str, Any] = {
            "gain_db": round(float(mm.gain_db), 3),
        }
        if not mm.eq.is_flat():
            master_entry["eq"] = {
                "low_db": round(float(mm.eq.low_db), 3),
                "mid_db": round(float(mm.eq.mid_db), 3),
                "high_db": round(float(mm.eq.high_db), 3),
            }
        mixer_obj["master"] = master_entry
    if mixer_obj:
        payload["mixer"] = mixer_obj

    payload["audio_tracks"] = [
        {
            "name": str(at.name),
            "muted": bool(at.muted),
            "solo": bool(at.solo),
            "gain_db": float(at.gain_db),
            "pan": float(at.pan),
            **(
                {
                    "eq": {
                        "low_db": round(float(at.eq.low_db), 3),
                        "mid_db": round(float(at.eq.mid_db), 3),
                        "high_db": round(float(at.eq.high_db), 3),
                    }
                }
                if not getattr(at, "eq", model.Eq3Band()).is_flat()
                else {}
            ),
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
            **(
                {
                    "gain_automation": [
                        {
                            "start_meas": int(r.start_meas),
                            "end_meas": None if r.end_meas is None else int(r.end_meas),
                            "gain_db": float(r.gain_db),
                            "ramp_sec": float(r.ramp_sec),
                            **({"label": str(r.label)} if r.label else {}),
                        }
                        for r in at.gain_automation
                    ]
                }
                if getattr(at, "gain_automation", None)
                else {}
            ),
        }
        for at in song.audio_tracks
    ]

    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return dest


def apply_pending_st_shift_ext(song: model.Song) -> None:
    """Restore extended track.st_shift values deferred until after TB normalization."""
    ext = getattr(song, "_pending_st_shift_ext", None)
    if not isinstance(ext, dict):
        return
    for k, v in ext.items():
        try:
            ti = int(k)
            if 0 <= ti < len(song.tracks):
                song.tracks[ti].st_shift = int(v)
        except (TypeError, ValueError):
            continue
    delattr(song, "_pending_st_shift_ext")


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
        # Preserve unknown/reserved top-level keys (e.g. synth plugin config).
        song.sidecar_extras = {
            k: v for k, v in data.items() if k not in _KNOWN_KEYS
        }

        if "tempo" in data and data["tempo"] is not None:
            sc_tempo = float(data["tempo"])
            if 20.0 <= sc_tempo <= 300.0:
                hdr_tempo = float(song.tempo)
                if abs(sc_tempo - hdr_tempo) >= 1.0:
                    song.warnings.append(
                        f"Sidecar tempo ({model.format_tempo(sc_tempo)}) differs from file header ({model.format_tempo(hdr_tempo)}); using sidecar"
                    )
                model.set_song_tempo(song, sc_tempo)
            else:
                song.warnings.append(f"Ignoring out-of-range sidecar tempo: {sc_tempo}")

        sc_tb_raw = data.get("time_base")
        sc_tb = int(sc_tb_raw) if sc_tb_raw is not None else None
        tick_scale = (
            float(song.time_base) / float(sc_tb)
            if (sc_tb is not None and sc_tb > 0 and sc_tb != song.time_base)
            else 1.0
        )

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
                raw_st_tick = max(0, int(rc.get("start_tick", 0)))
                st_tick = int(round(raw_st_tick * tick_scale)) if tick_scale != 1.0 else raw_st_tick
                clip = model.AudioClip(
                    path=c_path,
                    start_meas=max(0, int(rc.get("start_meas", 0))),
                    start_tick=st_tick,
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
            raw_auto = rt.get("gain_automation") or []
            gain_auto: list[model.AudioGainRegion] = []
            if isinstance(raw_auto, list):
                for ra in raw_auto:
                    if not isinstance(ra, dict):
                        continue
                    sm_r = max(0, int(ra.get("start_meas", 0)))
                    em_raw = ra.get("end_meas")
                    em_r = None if em_raw is None else int(em_raw)
                    if em_r is not None and em_r <= sm_r:
                        continue
                    gain_auto.append(
                        model.AudioGainRegion(
                            start_meas=sm_r,
                            end_meas=em_r,
                            gain_db=max(-60.0, min(12.0, float(ra.get("gain_db", 0.0)))),
                            ramp_sec=max(0.0, float(ra.get("ramp_sec", 0.15))),
                            label=str(ra.get("label", "")),
                        )
                    )
            raw_eq = rt.get("eq")
            at_eq = model.Eq3Band()
            if isinstance(raw_eq, dict):
                at_eq = model.Eq3Band(
                    low_db=max(-12.0, min(12.0, float(raw_eq.get("low_db", 0.0)))),
                    mid_db=max(-12.0, min(12.0, float(raw_eq.get("mid_db", 0.0)))),
                    high_db=max(-12.0, min(12.0, float(raw_eq.get("high_db", 0.0)))),
                )
            tracks.append(
                model.AudioTrack(
                    name=str(rt.get("name", "")),
                    muted=bool(rt.get("muted", False)),
                    solo=bool(rt.get("solo", False)),
                    gain_db=max(-60.0, min(12.0, float(rt.get("gain_db", 0.0)))),
                    pan=max(-1.0, min(1.0, float(rt.get("pan", 0.0)))),
                    clips=clips,
                    gain_automation=gain_auto,
                    eq=at_eq,
                )
            )
        song.audio_tracks = tracks

        raw_mixer = data.get("mixer")
        if isinstance(raw_mixer, dict):
            raw_mtracks = raw_mixer.get("tracks")
            if isinstance(raw_mtracks, dict):
                for k, rm in raw_mtracks.items():
                    if not isinstance(rm, dict):
                        continue
                    try:
                        ti = int(k)
                    except (TypeError, ValueError):
                        continue
                    if not (0 <= ti < len(song.tracks)):
                        continue
                    try:
                        req = rm.get("eq")
                        eq_obj = model.Eq3Band()
                        if isinstance(req, dict):
                            eq_obj = model.Eq3Band(
                                low_db=max(-12.0, min(12.0, float(req.get("low_db", 0.0)))),
                                mid_db=max(-12.0, min(12.0, float(req.get("mid_db", 0.0)))),
                                high_db=max(-12.0, min(12.0, float(req.get("high_db", 0.0)))),
                            )
                        rs = rm.get("reverb_send")
                        cs = rm.get("chorus_send")
                        song.tracks[ti].mix = model.TrackMix(
                            gain_db=max(-60.0, min(12.0, float(rm.get("gain_db", 0.0)))),
                            pan=max(-1.0, min(1.0, float(rm.get("pan", 0.0)))),
                            eq=eq_obj,
                            reverb_send=None if rs is None else max(0, min(127, int(rs))),
                            chorus_send=None if cs is None else max(0, min(127, int(cs))),
                        )
                    except (TypeError, ValueError):
                        song.warnings.append(f"Ignoring invalid mixer entry for track {ti + 1}")
            raw_master = raw_mixer.get("master")
            if isinstance(raw_master, dict):
                try:
                    req = raw_master.get("eq")
                    meq = model.Eq3Band()
                    if isinstance(req, dict):
                        meq = model.Eq3Band(
                            low_db=max(-12.0, min(12.0, float(req.get("low_db", 0.0)))),
                            mid_db=max(-12.0, min(12.0, float(req.get("mid_db", 0.0)))),
                            high_db=max(-12.0, min(12.0, float(req.get("high_db", 0.0)))),
                        )
                    song.master_mix = model.MasterMix(
                        gain_db=max(-60.0, min(12.0, float(raw_master.get("gain_db", 0.0)))),
                        eq=meq,
                    )
                except (TypeError, ValueError):
                    song.warnings.append("Ignoring invalid mixer master entry")

        raw_secs = data.get("sections") or []
        if isinstance(raw_secs, list):
            parsed_secs: list[model.SectionMarker] = []
            for rs in raw_secs:
                if not isinstance(rs, dict):
                    continue
                nm = str(rs.get("name", "")).strip()
                if not nm:
                    continue
                parsed_secs.append(
                    model.SectionMarker(
                        meas=max(0, int(rs.get("meas", 0))),
                        name=nm,
                        lyrics=str(rs.get("lyrics", "")),
                    )
                )
            parsed_secs.sort(key=lambda s: s.meas)
            song.sections = parsed_secs

        raw_ext_st = data.get("track_st_shift_ext")
        if isinstance(raw_ext_st, dict) and raw_ext_st:
            song._pending_st_shift_ext = dict(raw_ext_st)  # type: ignore[attr-defined]
            if song.time_base == model.INTERNAL_TIME_BASE:
                apply_pending_st_shift_ext(song)

        raw_links = data.get("a2m_links")
        if isinstance(raw_links, dict):
            parsed_links: dict[int, int] = {}
            for k, v in raw_links.items():
                try:
                    parsed_links[int(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            song.a2m_links = parsed_links
    except (TypeError, ValueError) as exc:
        song.warnings.append(f"Invalid sidecar data in {os.path.basename(sc)}: {exc}")
        return False

    return True

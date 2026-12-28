"""Playback-faithful offline audio rendering (WAV / MP3 / FLAC / OGG + stems).

Translates Song events through the exact same rules as rcm98/player.py:
  - active MUTE / SOLO filtering (or single-track isolation for stems)
  - MT-32 -> GM program map, pan inversion, and MT-32 SysEx skipping
  - GS bank-select removal, GSD initial part tones, and GS SysEx skipping
  - per-channel program overrides (`program_overrides`)
  - pitch-bend range resolution (manual override > CM6 > GSD/GS > RCP/G36 ±12)
  - in-track GS Part BEND Pitch Control (40 2x 10) -> RPN translation
  - automatic RPN bend re-assertion after in-track GM/GS/XG Reset SysEx
  - MT-32 setup measure dead-air skipping under GM translation
  - configurable release/reverb tail padding

FluidSynth handles fast offline WAV synthesis (`-ni -T wav -F`), pure stdlib
handles peak normalization (`wave` + `array`), and `ffmpeg` handles MP3/FLAC/OGG
transcoding.  All subprocesses run with stdout redirected to DEVNULL so MCP
stdio stays clean.
"""

from __future__ import annotations

import array
import os
import re
import shutil
import subprocess
import tempfile
import wave
from typing import Any

import mido

from . import (
    audio_engine as audio_engine_mod,
    format_project,
    mixer as mixer_mod,
    model,
    mt32gm,
    player as player_mod,
    synth_plugin as synth_plugin_mod,
)

AUDIO_EXTS = (".wav", ".mp3", ".flac", ".ogg")
_NON_SLUG = re.compile(r"[^A-Za-z0-9_-]+")


def _strip_framing(data: bytes) -> bytes:
    b = bytes(data)
    if b[:1] == b"\xF0":
        b = b[1:]
    if b[-1:] == b"\xF7":
        b = b[:-1]
    return b


def _slugify(text: str, fallback: str = "track") -> str:
    s = _NON_SLUG.sub("_", (text or "").strip()).strip("_")
    return s[:24] or fallback


def _track_audible(
    song: model.Song,
    tidx: int | None,
    only_track_idx: int | None,
    only_audio_idx: int | None = None,
) -> bool:
    if only_audio_idx is not None:
        return False
    if tidx is None or tidx < 0 or tidx >= len(song.tracks):
        return only_track_idx is None
    if only_track_idx is not None:
        return tidx == only_track_idx
    return model.track_audible(song, tidx)


def _audio_track_audible(
    song: model.Song,
    aidx: int,
    only_track_idx: int | None = None,
    only_audio_idx: int | None = None,
) -> bool:
    if only_track_idx is not None:
        return False
    if only_audio_idx is not None:
        return aidx == only_audio_idx
    return model.audio_track_audible(song, aidx)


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
        extra_meas = sm - (len(offsets) - 1)
        base = offsets[-1] + extra_meas * nominal
    return int(exp.start_time + base + max(0, int(clip.start_tick)))


def _meas_to_sec_render(song: model.Song, exp: model.Expanded, meas: int, time_shift: int) -> float:
    nominal = model.nominal_measure_ticks(song)
    offsets = exp.measure_offsets or [0]
    m = max(0, int(meas))
    if m < len(offsets):
        base = offsets[m]
    else:
        base = offsets[-1] + (m - (len(offsets) - 1)) * nominal
    tick = int(exp.start_time + base)
    return _tempo_tick_to_seconds(song.time_base, exp.tempo_events, max(0, tick - time_shift))


def _ffmpeg_gain_auto_expr(auto_regions: list[tuple[float, float | None, float, float]]) -> str:
    parts: list[str] = []
    for t0, t1, g, ramp in auto_regions:
        if ramp > 1e-4:
            if t1 is None:
                parts.append(f"(1+({g - 1.0:.6f})*clip((t-{t0:.6f})/{ramp:.6f},0,1))")
            else:
                parts.append(
                    f"(1+({g - 1.0:.6f})*min(clip((t-{t0:.6f})/{ramp:.6f},0,1),"
                    f"clip(({t1:.6f}-t)/{ramp:.6f},0,1)))"
                )
        else:
            if t1 is None:
                parts.append(f"if(gte(t,{t0:.6f}),{g:.6f},1)")
            else:
                parts.append(f"if(between(t,{t0:.6f},{t1:.6f}),{g:.6f},1)")
    return "*".join(parts)


def _collect_audio_clip_specs(
    song: model.Song,
    exp: model.Expanded,
    *,
    time_shift: int,
    include_audio: bool,
    only_track_idx: int | None,
    only_audio_idx: int | None,
) -> tuple[list[dict[str, Any]], set[int], list[str]]:
    if not include_audio or not song.audio_tracks:
        return [], set(), []
    specs: list[dict[str, Any]] = []
    used_tracks: set[int] = set()
    missing: list[str] = []
    global_off_ms = float(getattr(song, "audio_offset_ms", 0.0))

    for ai, at in enumerate(song.audio_tracks):
        if not _audio_track_audible(song, ai, only_track_idx, only_audio_idx):
            continue
        auto_regions: list[tuple[float, float | None, float, float]] = []
        for r in getattr(at, "gain_automation", None) or []:
            t0 = _meas_to_sec_render(song, exp, r.start_meas, time_shift)
            t1 = None if r.end_meas is None else _meas_to_sec_render(song, exp, r.end_meas, time_shift)
            if t1 is not None and t1 <= t0:
                continue
            gdb_r = max(-60.0, min(12.0, float(r.gain_db)))
            g_lin = float(10.0 ** (gdb_r / 20.0))
            auto_regions.append((t0, t1, g_lin, max(0.0, float(r.ramp_sec))))
        for clip in at.clips:
            resolved = format_project.resolve_audio_path(clip.path, song.source_path)
            if not resolved or not os.path.isfile(resolved):
                missing.append(clip.path)
                continue
            start_tick = _clip_start_tick(song, exp, clip)
            tick_sec = _tempo_tick_to_seconds(
                song.time_base, exp.tempo_events, max(0, start_tick - time_shift)
            )
            raw_sec = tick_sec + (global_off_ms + float(clip.offset_ms)) / 1000.0
            trim_in = max(0.0, float(clip.trim_in_sec))
            if raw_sec < 0.0:
                eff_trim_in = trim_in + (-raw_sec)
                delay_ms = 0
            else:
                eff_trim_in = trim_in
                delay_ms = int(round(raw_sec * 1000.0))
            trim_out = None if clip.trim_out_sec is None else max(0.0, float(clip.trim_out_sec))
            if trim_out is not None and eff_trim_in >= trim_out:
                continue

            total_db = max(-60.0, min(24.0, float(at.gain_db) + float(clip.gain_db)))
            pan = max(-1.0, min(1.0, float(at.pan)))
            fade_in = max(0.0, float(clip.fade_in_sec))
            fade_out = max(0.0, float(clip.fade_out_sec))
            eff_dur: float | None = None
            if trim_out is not None:
                eff_dur = max(0.0, trim_out - eff_trim_in)
            elif fade_out > 0.0:
                probed = format_project.probe_audio_file(resolved)
                if probed.get("duration_sec") is not None:
                    eff_dur = max(0.0, float(probed["duration_sec"]) - eff_trim_in)

            specs.append({
                "audio_track_idx": ai,
                "path": resolved,
                "trim_in": eff_trim_in,
                "trim_out": trim_out,
                "delay_ms": delay_ms,
                "fade_in": fade_in,
                "fade_out": fade_out,
                "eff_dur": eff_dur,
                "gain_db": total_db,
                "pan": pan,
                "auto_regions": auto_regions,
            })
            used_tracks.add(ai)
    return specs, used_tracks, missing


def _mix_with_ffmpeg(
    midi_wav: str | None,
    clip_specs: list[dict[str, Any]],
    out_wav: str,
    sample_rate: int,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH (required for Audio Track mixdown)")
    if midi_wav is None and not clip_specs:
        raise RuntimeError("no audio sources to mix")

    cmd = [ffmpeg, "-y"]
    filters: list[str] = []
    mix_labels: list[str] = []
    in_idx = 0

    if midi_wav is not None:
        cmd.extend(["-i", midi_wav])
        filters.append(
            f"[{in_idx}:a]aresample={int(sample_rate)},"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo[m0]"
        )
        mix_labels.append("[m0]")
        in_idx += 1

    for ci, sp in enumerate(clip_specs):
        cmd.extend(["-i", sp["path"]])
        chain: list[str] = []
        if sp["trim_out"] is not None:
            chain.append(f"atrim=start={sp['trim_in']:.6f}:end={sp['trim_out']:.6f}")
        else:
            chain.append(f"atrim=start={sp['trim_in']:.6f}")
        chain.append("asetpts=PTS-STARTPTS")
        chain.append(f"aresample={int(sample_rate)}")
        chain.append("aformat=sample_fmts=fltp:channel_layouts=stereo")
        if sp["fade_in"] > 0.0:
            chain.append(f"afade=t=in:st=0:d={sp['fade_in']:.4f}")
        if sp["fade_out"] > 0.0 and sp["eff_dur"] is not None and sp["eff_dur"] > 0.0:
            st_out = max(0.0, sp["eff_dur"] - sp["fade_out"])
            d_out = min(sp["fade_out"], sp["eff_dur"])
            if d_out > 0.0:
                chain.append(f"afade=t=out:st={st_out:.4f}:d={d_out:.4f}")
        chain.append(f"volume={sp['gain_db']:.2f}dB")
        auto_regs = sp.get("auto_regions") or []
        if auto_regs:
            if sp["delay_ms"] > 0:
                chain.append(f"adelay={sp['delay_ms']}|{sp['delay_ms']}")
            chain.append(f"volume='{_ffmpeg_gain_auto_expr(auto_regs)}':eval=frame")
            lg = min(1.0, 1.0 - sp["pan"])
            rg = min(1.0, 1.0 + sp["pan"])
            chain.append(f"pan=stereo|c0={lg:.4f}*c0|c1={rg:.4f}*c1")
        else:
            lg = min(1.0, 1.0 - sp["pan"])
            rg = min(1.0, 1.0 + sp["pan"])
            chain.append(f"pan=stereo|c0={lg:.4f}*c0|c1={rg:.4f}*c1")
            if sp["delay_ms"] > 0:
                chain.append(f"adelay={sp['delay_ms']}|{sp['delay_ms']}")
        lbl = f"[a{ci}]"
        filters.append(f"[{in_idx}:a]" + ",".join(chain) + lbl)
        mix_labels.append(lbl)
        in_idx += 1

    if len(mix_labels) == 1:
        out_label = mix_labels[0]
    else:
        filters.append(
            "".join(mix_labels)
            + f"amix=inputs={len(mix_labels)}:duration=longest:dropout_transition=0:normalize=0[mix]"
        )
        out_label = "[mix]"

    cmd.extend([
        "-filter_complex", ";".join(filters),
        "-map", out_label,
        "-c:a", "pcm_s16le",
        "-ar", str(int(sample_rate)),
        "-ac", "2",
        out_wav,
    ])
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0 or not os.path.isfile(out_wav) or os.path.getsize(out_wav) <= 44:
        err = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"ffmpeg mixdown failed (rc={proc.returncode}): {err}")


def _effective_init_bends(
    song: model.Song,
    exp: model.Expanded,
    song_kind: str,
    bend_override: int | None,
) -> dict[int, int]:
    """Mirror Player._effective_init_bends for offline rendering."""
    if bend_override is not None:
        val = max(1, min(24, int(bend_override)))
        return {ch: val for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
    if song_kind == "mt32" or song.ctrl_names.get("CM6"):
        bend = mt32gm.song_bend_range(song)
        return {ch: bend for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
    if song_kind == "gs":
        bends = {ch: v for ch, v in song.gsd_part_bends.items()
                 if ch != mt32gm.DRUM_CHANNEL}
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


def _to_mido(ev: tuple, delta: int):
    kind = ev[0]
    if kind == "note_on":
        _k, ch, note, vel = ev
        return mido.Message("note_on", channel=ch, note=note, velocity=vel, time=delta)
    if kind == "note_off":
        _k, ch, note = ev
        return mido.Message("note_off", channel=ch, note=note, velocity=64, time=delta)
    if kind == "control":
        _k, ch, ctrl, val = ev
        return mido.Message("control_change", channel=ch, control=ctrl, value=val, time=delta)
    if kind == "program":
        _k, ch, prog = ev
        return mido.Message("program_change", channel=ch, program=prog, time=delta)
    if kind == "pitch":
        _k, ch, value = ev
        return mido.Message("pitchwheel", channel=ch, pitch=value - 8192, time=delta)
    if kind == "after_ch":
        _k, ch, val = ev
        return mido.Message("aftertouch", channel=ch, value=val, time=delta)
    if kind == "after_key":
        _k, ch, note, val = ev
        return mido.Message("polytouch", channel=ch, note=note, value=val, time=delta)
    if kind == "sysex":
        return mido.Message("sysex", data=list(_strip_framing(ev[1])), time=delta)
    return None


def _tail_ticks(song: model.Song, tempo_events: list, tail_sec: float) -> int:
    if tail_sec <= 0:
        return 0
    upb = tempo_events[-1][1] if tempo_events else 500000
    if upb <= 0:
        upb = 500000
    return max(0, int(round(tail_sec * 1e6 * song.time_base / upb)))


def build_render_smf(
    song: model.Song,
    dest_mid: str,
    *,
    gm_translate: bool = True,
    program_overrides: dict[int, int] | None = None,
    bend_override: int | None = None,
    only_track_idx: int | None = None,
    tail_sec: float = 2.0,
) -> dict[str, Any]:
    """Build a playback-faithful Format 1 SMF for FluidSynth rendering."""
    overrides = dict(program_overrides or {})
    song_kind = mt32gm.song_kind(song)
    exp = model.expand_song(song, include_muted=True)
    init_bends = _effective_init_bends(song, exp, song_kind, bend_override)

    skip_setup = bool(gm_translate and exp.start_time > 0)
    time_shift = exp.start_time if skip_setup else 0

    def _shift(t: int) -> int:
        return max(0, int(t) - time_shift)

    # Translate one expanded event tuple into 0+ output tuples.
    def _translate_ev(ev: tuple, allow_reset_reassert: bool = True) -> list[tuple]:
        kind = ev[0]
        if kind == "control":
            _k, ch, ctrl, val = ev
            if gm_translate and song_kind == "mt32":
                val = mt32gm.map_control(ch, ctrl, val)
            elif gm_translate and song_kind == "gs" and ctrl in (0, 32):
                return []
            return [("control", ch, ctrl, val)]
        if kind == "program":
            _k, ch, prog = ev
            if gm_translate and song_kind == "mt32":
                prog = mt32gm.map_program(ch, prog)
            if ch in overrides:
                prog = overrides[ch] & 0x7F
            return [("program", ch, prog)]
        if kind == "sysex":
            sx = ev[1]
            if gm_translate and mt32gm.is_mt32_sysex(sx):
                return []
            gs_bend = mt32gm.parse_gs_bend_sysex(sx)
            if gs_bend is not None:
                bch, bsemis = gs_bend
                out_b = []
                if bch != mt32gm.DRUM_CHANNEL:
                    val = bend_override if bend_override is not None else bsemis
                    out_b.extend(mt32gm.bend_sensitivity_events(bch, val))
                if gm_translate:
                    return out_b
                return out_b + [ev]
            if gm_translate and song_kind == "gs" and mt32gm.is_gs_sysex(sx):
                return []
            res = [ev]
            if allow_reset_reassert and init_bends and mt32gm.is_synth_reset_sysex(sx):
                for bch, bsemis in sorted(init_bends.items()):
                    res.extend(mt32gm.bend_sensitivity_events(bch, bsemis))
            return res
        return [ev]

    mid = mido.MidiFile(type=1, ticks_per_beat=song.time_base)

    # --- conductor / setup track -----------------------------------------
    conductor = mido.MidiTrack()
    mid.tracks.append(conductor)
    title_raw = (song.title_text() or "RCM98").encode("cp932", errors="replace").decode("latin-1")
    conductor.append(mido.MetaMessage("track_name", name=title_raw, time=0))
    conductor.append(mido.MetaMessage(
        "time_signature",
        numerator=song.beat_n,
        denominator=song.beat_d,
        clocks_per_click=24,
        notated_32nd_notes_per_beat=8,
        time=0,
    ))

    def _ctrl_part_setup_events() -> list[tuple]:
        out: list[tuple] = []
        gsd_params = getattr(song, "gsd_part_params", None) or {}
        gsd_tones = getattr(song, "gsd_part_tones", None) or {}
        cm6_params = getattr(song, "cm6_part_params", None) or {}
        if song_kind != "mt32" and (gsd_params or gsd_tones):
            chs = sorted(set(gsd_params) | set(gsd_tones))
            for ch in chs:
                is_d = (ch == mt32gm.DRUM_CHANNEL)
                if ch in gsd_params:
                    p = gsd_params[ch]
                    if not gm_translate and not is_d:
                        out.append(("control", ch, 0, int(p["bank_msb"]) & 0x7F))
                        out.append(("control", ch, 32, 0))
                    prog = int(p["program"]) & 0x7F
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    if not is_d or prog > 0 or ch in overrides:
                        out.append(("program", ch, prog))
                    out.append(("control", ch, 7, int(p["volume"]) & 0x7F))
                    out.append(("control", ch, 10, int(p["pan"]) & 0x7F))
                    out.append(("control", ch, 91, int(p["reverb"]) & 0x7F))
                    out.append(("control", ch, 93, int(p["chorus"]) & 0x7F))
                elif ch in gsd_tones:
                    prog = int(gsd_tones[ch]) & 0x7F
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    if not is_d or prog > 0 or ch in overrides:
                        out.append(("program", ch, prog))
        elif gm_translate and song_kind == "mt32" and cm6_params:
            for ch in sorted(cm6_params):
                p = cm6_params[ch]
                if ch != mt32gm.DRUM_CHANNEL and p.get("program") is not None:
                    prog = mt32gm.map_program(ch, int(p["program"]))
                    if ch in overrides:
                        prog = int(overrides[ch]) & 0x7F
                    out.append(("program", ch, prog & 0x7F))
                elif ch in overrides:
                    out.append(("program", ch, int(overrides[ch]) & 0x7F))
                cc7 = max(0, min(127, round(int(p["level"]) * 127 / 100)))
                cc10 = max(0, min(127, round((14 - int(p["pan"])) * 127 / 14)))
                out.append(("control", ch, 7, cc7))
                out.append(("control", ch, 10, cc10))
                out.append(("control", ch, 91, 64 if p.get("reverb_on") else 0))
        return out

    # Build initial setup messages at tick 0 mirroring Player._run().
    setup_events: list[tuple] = []
    has_mt32_sx = any(mt32gm.is_mt32_sysex(sx) for _t, sx in exp.sysex_events)
    if gm_translate and has_mt32_sx:
        setup_events.append(("sysex", mt32gm.GM_RESET))
        for bch, bsemis in sorted(init_bends.items()):
            setup_events.extend(mt32gm.bend_sensitivity_events(bch, bsemis))
    elif gm_translate and song_kind == "gs":
        setup_events.append(("sysex", mt32gm.GM_RESET))
        for bch, bsemis in sorted(init_bends.items()):
            setup_events.extend(mt32gm.bend_sensitivity_events(bch, bsemis))
    elif init_bends:
        for bch, bsemis in sorted(init_bends.items()):
            setup_events.extend(mt32gm.bend_sensitivity_events(bch, bsemis))
    ctrl_setup = _ctrl_part_setup_events()
    setup_events.extend(ctrl_setup)

    cond_items: list[tuple[int, int, str, Any]] = []
    seq = 0
    for tick, upb in exp.tempo_events:
        st = _shift(tick)
        if skip_setup and tick < exp.start_time and tick > 0:
            continue
        cond_items.append((st, seq, "tempo", int(round(upb))))
        seq += 1
    for sev in setup_events:
        cond_items.append((0, seq, "ev", sev))
        seq += 1
    for tick, sx in exp.sysex_events:
        st = _shift(tick)
        for tev in _translate_ev(("sysex", sx), allow_reset_reassert=False):
            cond_items.append((st, seq, "ev", tev))
            seq += 1
            if (tev[0] == "sysex"
                    and mt32gm.is_synth_reset_sysex(tev[1])):
                for bch, bsemis in sorted(init_bends.items()):
                    for bev in mt32gm.bend_sensitivity_events(bch, bsemis):
                        cond_items.append((st, seq, "ev", bev))
                        seq += 1
                if st == 0:
                    for cev in ctrl_setup:
                        cond_items.append((st, seq, "ev", cev))
                        seq += 1

    cond_items.sort(key=lambda it: (it[0], it[1]))
    total_ticks = max(0, exp.total_ticks - time_shift) + _tail_ticks(song, exp.tempo_events, tail_sec)
    last = 0
    for tick, _seq, kind, payload in cond_items:
        delta = max(0, tick - last)
        if kind == "tempo":
            conductor.append(mido.MetaMessage("set_tempo", tempo=payload, time=delta))
            last = tick
        else:
            msg = _to_mido(payload, delta)
            if msg is not None:
                conductor.append(msg)
                last = tick
    conductor.append(mido.MetaMessage("end_of_track", time=max(0, total_ticks - last)))

    # --- musical track ---------------------------------------------------
    mtrack = mido.MidiTrack()
    mid.tracks.append(mtrack)
    note_count = 0
    last = 0
    # Gather events belonging to audible tracks in chronological order.
    for (tick, ev), tidx in zip(exp.events, exp.event_tracks):
        if not _track_audible(song, tidx, only_track_idx):
            continue
        # Keep setup controls/programs even during setup skip only if non-note?
        # Shift clamps to tick 0 so initial programs/CCs still take effect cleanly.
        t_out = _shift(tick)
        for tev in _translate_ev(ev):
            delta = max(0, t_out - last)
            msg = _to_mido(tev, delta)
            if msg is None:
                continue
            mtrack.append(msg)
            last = t_out
            if tev[0] == "note_on":
                note_count += 1
    mtrack.append(mido.MetaMessage("end_of_track", time=max(0, total_ticks - last)))

    os.makedirs(os.path.dirname(os.path.abspath(dest_mid)), exist_ok=True)
    mid.save(dest_mid)
    return {
        "path": dest_mid,
        "notes": note_count,
        "total_ticks": total_ticks,
        "init_bends": init_bends,
        "song_kind": song_kind,
    }


def _wav_duration(wav_path: str) -> float:
    try:
        with wave.open(wav_path, "rb") as wf:
            fr = wf.getframerate()
            return round(wf.getnframes() / float(fr), 3) if fr > 0 else 0.0
    except Exception:
        return 0.0


def normalize_wav_peak(wav_path: str, target_dbfs: float = -1.0) -> dict[str, Any]:
    """Pure-stdlib peak normalization for 16-bit PCM WAV files."""
    import math

    with wave.open(wav_path, "rb") as wf:
        params = wf.getparams()
        if params.sampwidth != 2:
            return {"applied": False, "reason": f"unsupported sample width {params.sampwidth}"}
        raw = wf.readframes(params.nframes)

    samples = array.array("h")
    samples.frombytes(raw)
    if not samples:
        return {"applied": False, "reason": "empty wav"}

    max_abs = max(abs(s) for s in samples)
    if max_abs == 0:
        return {"applied": False, "reason": "silence", "peak_before": 0.0, "gain_db": 0.0}

    target_amp = int(32767 * (10.0 ** (target_dbfs / 20.0)))
    scale = target_amp / float(max_abs)
    for i, s in enumerate(samples):
        v = int(round(s * scale))
        if v > 32767:
            v = 32767
        elif v < -32768:
            v = -32768
        samples[i] = v

    with wave.open(wav_path, "wb") as wf:
        wf.setparams(params)
        wf.writeframes(samples.tobytes())

    peak_before = max_abs / 32767.0
    gain_db = round(20.0 * math.log10(scale), 2)
    return {
        "applied": True,
        "peak_before": round(peak_before, 4),
        "target_dbfs": target_dbfs,
        "gain_db": gain_db,
    }


def _transcode_audio(wav_path: str, dest_path: str, sample_rate: int = 44100) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH (required for MP3/FLAC/OGG export)")
    ext = os.path.splitext(dest_path)[1].lower()
    cmd = [ffmpeg, "-y", "-i", wav_path, "-ar", str(int(sample_rate))]
    if ext == ".mp3":
        cmd.extend(["-codec:a", "libmp3lame", "-qscale:a", "2"])
    elif ext == ".flac":
        cmd.extend(["-codec:a", "flac"])
    elif ext == ".ogg":
        cmd.extend(["-codec:a", "libvorbis", "-qscale:a", "5"])
    else:
        raise ValueError(f"unsupported transcode format: {ext}")
    cmd.append(dest_path)
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"ffmpeg failed (rc={proc.returncode}): {err}")


def _resolve_synth(soundfont: str | None) -> tuple[str, str]:
    exe = player_mod.find_fluidsynth()
    if not exe:
        raise RuntimeError("fluidsynth not found in PATH")
    sf2 = os.path.expanduser(soundfont) if soundfont else ""
    if not sf2:
        found = player_mod.find_soundfonts()
        if not found:
            raise RuntimeError("no SoundFont (.sf2) found; pass soundfont or set RCM98_SOUNDFONT")
        sf2 = found[0]
    if not os.path.isfile(sf2):
        raise RuntimeError(f"SoundFont not found: {sf2}")
    return exe, sf2


def _run_fluidsynth(exe: str, sf2: str, mid_path: str, wav_path: str, sample_rate: int, gain: float) -> None:
    cmd = [
        exe,
        "-ni",
        "-T", "wav",
        "-F", wav_path,
        "-r", str(int(sample_rate)),
        "-g", str(float(gain)),
        sf2,
        mid_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0 or not os.path.isfile(wav_path) or os.path.getsize(wav_path) <= 44:
        err = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"fluidsynth render failed (rc={proc.returncode}): {err}")


def _render_via_mixer_pipeline(
    song: model.Song,
    exp: model.Expanded,
    wav_path: str,
    *,
    plug: synth_plugin_mod.SynthPlugin | None,
    preset_id: str | None,
    eff_cfg: dict[str, Any],
    sample_rate: int,
    gain: float,
    gm_translate: bool,
    program_overrides: dict[int, int] | None,
    bend_override: int | None,
    only_track_idx: int | None,
    only_audio_idx: int | None,
    include_audio: bool,
    tail_sec: float,
    time_shift: int,
    audio_only: bool,
) -> tuple[int, dict[int, int], str]:
    """Unified block-by-block render through AudioReturnSynthBackend + AudioEngine + MixerEngine."""
    import numpy as np

    sr = int(sample_rate)
    bs = 512
    ae = audio_engine_mod.AudioEngine(song, null_output=True, sample_rate=sr, block_size=bs)
    backend = None
    sf2 = ""
    notes_rendered = 0
    init_bends: dict[int, int] = {}
    try:
        if include_audio and song.audio_tracks and only_track_idx is None:
            ae.prepare(exp, time_shift=time_shift)
            aud_end_frames = int(round(ae.audible_end_sec(exp, time_shift=time_shift) * sr))
            if only_audio_idx is not None:
                # Limit to the selected audio track's audible end
                aud_end_frames = 0
                with ae._lock:
                    for pc in ae._prepared:
                        if pc.track_idx == only_audio_idx:
                            aud_end_frames = max(aud_end_frames, pc.timeline_start_frame + pc.length_frames)
        else:
            aud_end_frames = 0

        midi_end_frames = 0
        if not audio_only and plug is not None:
            timeline = mixer_mod.compile_midi_timeline(
                song,
                exp,
                sample_rate=sr,
                gm_translate=gm_translate,
                program_overrides=program_overrides,
                bend_override=bend_override,
                only_track_idx=only_track_idx,
                tail_sec=tail_sec,
                metronome=False,
            )
            init_bends = dict(timeline.init_bends)
            notes_rendered = sum(
                1 for _f, _s, _ti, _v, _oc, k, p in timeline.events
                if k == "midi" and p and (p[0] & 0xF0) == 0x90 and (len(p) < 3 or p[2] > 0)
            )
            backend = synth_plugin_mod.open_audio_return_plugin(
                plug,
                preset_id,
                sample_rate=sr,
                block_size=bs,
                channels=len(song.tracks) + 1,
                gain=gain,
                config=eff_cfg,
            )
            sf2 = str(backend.soundfont or "")
            backend.configure_channels(timeline.drum_map)
            ae.attach_midi_backend(backend)
            ae.set_midi_timeline(timeline)
            midi_end_frames = int(timeline.total_frames)

        total_frames = max(midi_end_frames, aud_end_frames)
        apply_master = (only_track_idx is None and only_audio_idx is None)
        ae.mixer.reset()
        ae.mixer.seed_gains(song)

        os.makedirs(os.path.dirname(os.path.abspath(wav_path)), exist_ok=True)
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            pos = 0
            while pos < total_frames:
                n = min(bs, total_frames - pos)
                blk = ae.render_block(
                    pos,
                    n,
                    apply_smoothing=False,
                    only_track_idx=only_track_idx,
                    only_audio_idx=only_audio_idx,
                    apply_master=apply_master,
                    live_midi=False,
                )
                pcm = np.clip(np.rint(blk * 32767.0), -32768.0, 32767.0).astype("<i2")
                wf.writeframes(pcm.tobytes())
                pos += n
    finally:
        if backend is not None:
            backend.close()
        ae.close()

    return notes_rendered, init_bends, sf2


def render_audio(
    song: model.Song,
    dest_path: str,
    *,
    soundfont: str | None = None,
    synth_plugin: str | None = None,
    synth_preset: str | None = None,
    synth_config: dict[str, Any] | None = None,
    sample_rate: int = 44100,
    gain: float = 0.6,
    gm_translate: bool = True,
    program_overrides: dict[int, int] | None = None,
    bend_override: int | None = None,
    normalize: bool = False,
    target_dbfs: float = -1.0,
    tail_sec: float = 2.0,
    overwrite: bool = False,
    only_track_idx: int | None = None,
    include_audio: bool = True,
    only_audio_idx: int | None = None,
) -> dict[str, Any]:
    """Render `song` (MIDI + Audio Tracks, or one stem) to WAV/MP3/FLAC/OGG."""
    dest = os.path.abspath(os.path.expanduser(str(dest_path)))
    ext = os.path.splitext(dest)[1].lower()
    if ext not in AUDIO_EXTS:
        raise ValueError(f"unsupported audio extension {ext!r} (use {', '.join(AUDIO_EXTS)})")
    if os.path.exists(dest) and not overwrite:
        raise FileExistsError(f"file already exists: {dest} (pass overwrite=True to replace)")
    sr = int(sample_rate)
    if not (8000 <= sr <= 192000):
        raise ValueError(f"invalid sample_rate: {sr}")
    gn = max(0.05, min(5.0, float(gain)))

    exp = model.expand_song(song, include_muted=True)
    skip_setup = bool(gm_translate and exp.start_time > 0)
    time_shift = exp.start_time if skip_setup else 0

    clip_specs, used_audio_tracks, missing_audio = _collect_audio_clip_specs(
        song,
        exp,
        time_shift=time_shift,
        include_audio=include_audio,
        only_track_idx=only_track_idx,
        only_audio_idx=only_audio_idx,
    )

    has_audible_midi = False
    if only_audio_idx is None:
        for (_t, ev), tidx in zip(exp.events, exp.event_tracks):
            if ev[0] == "note_on" and _track_audible(song, tidx, only_track_idx, only_audio_idx):
                has_audible_midi = True
                break

    audio_only = bool(clip_specs) and (only_audio_idx is not None or not has_audible_midi)
    if only_audio_idx is not None and not clip_specs:
        raise RuntimeError(f"audio track {only_audio_idx + 1} has no readable clips")

    sf2 = ""
    synth_info: dict[str, Any] = {}
    plug = None
    preset_id: str | None = None
    eff_cfg: dict[str, Any] = {}
    use_audio_return = False
    if not audio_only:
        sm = synth_plugin_mod.SynthManager()
        if soundfont and synth_plugin is None:
            plug, preset_obj, eff_cfg, eff_caps = sm.resolve_selection(
                song,
                plugin_id="fluidsynth",
                preset_id=synth_preset or "fluidr3",
                config={"soundfont": os.path.expanduser(str(soundfont)), **(synth_config or {})},
            )
        else:
            plug, preset_obj, eff_cfg, eff_caps = sm.resolve_selection(
                song,
                plugin_id=synth_plugin,
                preset_id=synth_preset,
                config=synth_config,
            )
        preset_id = preset_obj.id if preset_obj is not None else synth_preset
        if plug.builtin or not (preset_obj.capabilities.offline if preset_obj is not None else plug.capabilities.offline):
            # Fallback to default FluidSynth plugin when song's realtime choice is offline-incompatible (e.g. midi_port/null).
            if synth_plugin is None and plug.builtin:
                plug, preset_obj, eff_cfg, eff_caps = sm.resolve_selection(
                    None, plugin_id="fluidsynth", preset_id="fluidr3", config=synth_config
                )
                preset_id = preset_obj.id if preset_obj is not None else "fluidr3"
            else:
                raise synth_plugin_mod.SynthPluginError(
                    f"synth '{plug.id}' does not support offline rendering"
                )
        use_audio_return = (eff_caps.audio_return == "per_channel") and (audio_engine_mod.np is not None)
        synth_info = {
            "plugin": plug.id,
            "preset": preset_id,
            "name": f"{plug.name}: {preset_obj.name}" if preset_obj is not None else plug.name,
            "audio_return": eff_caps.audio_return,
        }
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    notes_rendered = 0
    init_bends: dict[int, int] = {}
    with tempfile.TemporaryDirectory(prefix="rcm98_render_") as tmp:
        mid_path = os.path.join(tmp, "render.mid")
        midi_wav = os.path.join(tmp, "midi.wav")
        wav_path = os.path.join(tmp, "render.wav")
        if audio_only:
            if audio_engine_mod.np is not None:
                notes_rendered, init_bends, sf2 = _render_via_mixer_pipeline(
                    song,
                    exp,
                    wav_path,
                    plug=None,
                    preset_id=None,
                    eff_cfg={},
                    sample_rate=sr,
                    gain=gn,
                    gm_translate=gm_translate,
                    program_overrides=program_overrides,
                    bend_override=bend_override,
                    only_track_idx=None,
                    only_audio_idx=only_audio_idx,
                    include_audio=include_audio,
                    tail_sec=tail_sec,
                    time_shift=time_shift,
                    audio_only=True,
                )
            else:
                _mix_with_ffmpeg(None, clip_specs, wav_path, sr)
        elif use_audio_return:
            notes_rendered, init_bends, sf2 = _render_via_mixer_pipeline(
                song,
                exp,
                wav_path,
                plug=plug,
                preset_id=preset_id,
                eff_cfg=eff_cfg,
                sample_rate=sr,
                gain=gn,
                gm_translate=gm_translate,
                program_overrides=program_overrides,
                bend_override=bend_override,
                only_track_idx=only_track_idx,
                only_audio_idx=only_audio_idx,
                include_audio=include_audio,
                tail_sec=tail_sec,
                time_shift=time_shift,
                audio_only=False,
            )
        else:
            smf_info = build_render_smf(
                song,
                mid_path,
                gm_translate=gm_translate,
                program_overrides=program_overrides,
                bend_override=bend_override,
                only_track_idx=only_track_idx,
                tail_sec=tail_sec,
            )
            notes_rendered = smf_info["notes"]
            init_bends = smf_info["init_bends"]
            assert plug is not None
            rres = synth_plugin_mod.render_smf_with_plugin(
                plug, preset_id, mid_path, midi_wav,
                sample_rate=sr, gain=gn, config=eff_cfg,
            )
            sf2 = str(rres.get("soundfont") or "")
            if clip_specs:
                _mix_with_ffmpeg(midi_wav, clip_specs, wav_path, sr)
            else:
                shutil.move(midi_wav, wav_path)

        norm_info = normalize_wav_peak(wav_path, target_dbfs=target_dbfs) if normalize else {"applied": False}
        dur = _wav_duration(wav_path)
        if ext == ".wav":
            shutil.copyfile(wav_path, dest)
        else:
            _transcode_audio(wav_path, dest, sample_rate=sr)

    out: dict[str, Any] = {
        "path": dest,
        "format": ext.lstrip("."),
        "bytes": os.path.getsize(dest),
        "duration_sec": dur,
        "sample_rate": sr,
        "gain": gn,
        "soundfont": sf2,
        "synth": synth_info,
        "normalized": norm_info,
        "notes": notes_rendered,
        "init_bends": init_bends,
        "audio_tracks_mixed": len(used_audio_tracks),
        "audio_clips_mixed": len(clip_specs),
    }
    if missing_audio:
        out["missing_audio"] = missing_audio
    return out


def render_stems(
    song: model.Song,
    out_dir: str,
    *,
    fmt: str = "wav",
    soundfont: str | None = None,
    synth_plugin: str | None = None,
    synth_preset: str | None = None,
    synth_config: dict[str, Any] | None = None,
    sample_rate: int = 44100,
    gain: float = 0.6,
    gm_translate: bool = True,
    program_overrides: dict[int, int] | None = None,
    bend_override: int | None = None,
    normalize: bool = False,
    target_dbfs: float = -1.0,
    tail_sec: float = 2.0,
    overwrite: bool = False,
    include_audio: bool = True,
) -> dict[str, Any]:
    """Render each audible non-empty MIDI track and AudioTrack to `out_dir`."""
    ext = fmt.lower().lstrip(".")
    if f".{ext}" not in AUDIO_EXTS:
        raise ValueError(f"unsupported stem format {fmt!r} (use wav|mp3|flac|ogg)")
    dest_dir = os.path.abspath(os.path.expanduser(str(out_dir)))
    os.makedirs(dest_dir, exist_ok=True)

    exp = model.expand_song(song, include_muted=True)
    note_counts: dict[int, int] = {}
    for (_t, ev), tidx in zip(exp.events, exp.event_tracks):
        if ev[0] == "note_on" and tidx is not None and tidx >= 0:
            note_counts[tidx] = note_counts.get(tidx, 0) + 1

    stems = []
    for ti, tr in enumerate(song.tracks):
        if not _track_audible(song, ti, None):
            continue
        if note_counts.get(ti, 0) <= 0:
            continue
        slug = _slugify(tr.memo_text(), fallback=f"trk{ti + 1}")
        stem_path = os.path.join(dest_dir, f"trk{ti + 1:02d}_{slug}.{ext}")
        res = render_audio(
            song,
            stem_path,
            soundfont=soundfont,
            synth_plugin=synth_plugin,
            synth_preset=synth_preset,
            synth_config=synth_config,
            sample_rate=sample_rate,
            gain=gain,
            gm_translate=gm_translate,
            program_overrides=program_overrides,
            bend_override=bend_override,
            normalize=normalize,
            target_dbfs=target_dbfs,
            tail_sec=tail_sec,
            overwrite=overwrite,
            only_track_idx=ti,
            include_audio=False,
        )
        res["kind"] = "midi"
        res["track"] = ti + 1
        res["memo"] = tr.memo_text()
        stems.append(res)

    if include_audio:
        for ai, at in enumerate(song.audio_tracks):
            if not _audio_track_audible(song, ai):
                continue
            has_readable = any(
                os.path.isfile(format_project.resolve_audio_path(c.path, song.source_path))
                for c in at.clips
            )
            if not has_readable:
                continue
            slug = _slugify(at.name, fallback=f"aud{ai + 1}")
            stem_path = os.path.join(dest_dir, f"aud{ai + 1:02d}_{slug}.{ext}")
            res = render_audio(
                song,
                stem_path,
                soundfont=soundfont,
                synth_plugin=synth_plugin,
                synth_preset=synth_preset,
                synth_config=synth_config,
                sample_rate=sample_rate,
                gain=gain,
                gm_translate=gm_translate,
                program_overrides=program_overrides,
                bend_override=bend_override,
                normalize=normalize,
                target_dbfs=target_dbfs,
                tail_sec=tail_sec,
                overwrite=overwrite,
                include_audio=True,
                only_audio_idx=ai,
            )
            res["kind"] = "audio"
            res["audio_track"] = ai + 1
            res["name"] = at.name
            stems.append(res)

    return {
        "out_dir": dest_dir,
        "format": ext,
        "count": len(stems),
        "stems": stems,
    }

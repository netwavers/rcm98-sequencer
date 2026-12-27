"""Headless session controller for RCM98 full-control automation & MCP.

Centralizes all song, track, measure, event, rhythm, RCM table, playback,
and music-theory operations without importing curses, so both the stdio MCP
server (Mode A) and the live TUI via IPC (Mode B) share identical behavior,
validation, and undo semantics.

External indices are 1-based for `track` and `meas` (matching the TUI and
musicians' conventions). Event indices (`event_idx`, `after_idx`, `start_idx`,
`end_idx`) are 0-based so `after_idx=-1` cleanly inserts at measure start.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from typing import Any, Callable

from . import (
    ai_assist,
    audio_to_midi,
    format_project,
    format_rcp,
    format_rcp_export,
    format_smf,
    format_smf_export,
    lane,
    model,
    mt32gm,
    player as player_mod,
    render as render_mod,
    rhythm,
    theory,
)
from .instnames import GM_NAMES

_SPECIAL_BY_NAME = {
    "PROGRAM": (model.PROGRAM, 0, 0, 0),
    "CONTROL": (model.CONTROL, 0, 11, 100),
    "PITCH": (model.PITCH, 0, 0, 64),
    "TEMPO": (model.TEMPO, 0, 64, 0),
    "BANK_PRG": (model.BANK_PRG, 0, 0, 0),
    "BANK_PRG_L": (model.BANK_PRG_L, 0, 0, 0),
    "MIDI_CH": (model.MIDI_CH, 0, 1, 0),
    "AFTER_C": (model.AFTER_C, 0, 0, 0),
    "AFTER_K": (model.AFTER_K, 0, 60, 0),
    "MUSIC_KEY": (model.MUSIC_KEY, 0, 0, 0),
    "COMMENT": (model.COMMENT, 0x20, 0x20),
    "LOOP_START": (model.LOOP_START, 0, 0, 0),
    "LOOP_END": (model.LOOP_END, 2, 0, 0),
}

_CMD_NAMES = {
    model.PROGRAM: "PROGRAM",
    model.CONTROL: "CONTROL",
    model.PITCH: "PITCH",
    model.TEMPO: "TEMPO",
    model.BANK_PRG: "BANK_PRG",
    model.BANK_PRG_L: "BANK_PRG_L",
    model.MIDI_CH: "MIDI_CH",
    model.AFTER_C: "AFTER_C",
    model.AFTER_K: "AFTER_K",
    model.MUSIC_KEY: "MUSIC_KEY",
    model.COMMENT: "COMMENT",
    model.SAME_MEAS: "SameMeas",
    model.LOOP_START: "LoopStart",
    model.LOOP_END: "LoopEnd",
    model.TR_EXCL: "TR_EXCL",
    model.EXT_CMD: "EXT_CMD",
    model.MEAS_END: "MEAS_END",
    model.TRACK_END: "TRACK_END",
}


def _ok(**data: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    out.update(data)
    return out


def _err(message: str) -> dict[str, Any]:
    return {"ok": False, "error": str(message)}


def _parse_pitch(value: int | str) -> int:
    if isinstance(value, int):
        if not 0 <= value <= 127:
            raise ValueError(f"pitch out of range (0..127): {value}")
        return value
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        n = int(s)
        if not 0 <= n <= 127:
            raise ValueError(f"pitch out of range (0..127): {n}")
        return n
    midi = theory.note_name_to_midi(s)
    if midi is None:
        raise ValueError(f"invalid note name or MIDI pitch: {value!r}")
    return midi


def _event_label(ev: tuple, key_sig: str) -> str:
    cmd = ev[0]
    if cmd < 0x80:
        return theory.pitch_label(cmd, key_sig)
    return _CMD_NAMES.get(cmd, f"0x{cmd:02X}")


def _parse_beat(beat: str) -> tuple[int, int]:
    if "/" not in str(beat):
        raise ValueError(f"invalid time signature {beat!r} (expected e.g. '4/4')")
    n_s, d_s = str(beat).split("/", 1)
    n, d = int(n_s.strip()), int(d_s.strip())
    if not (1 <= n <= 32 and d in (1, 2, 4, 8, 16, 32)):
        raise ValueError(f"invalid time signature {n}/{d}")
    return n, d


def _parse_loop_range(value: Any) -> tuple[int, int]:
    if isinstance(value, str):
        parts = [p.strip() for p in value.split("-")]
        if len(parts) == 1:
            a = b = int(parts[0])
        elif len(parts) == 2:
            a, b = int(parts[0]), int(parts[1])
        else:
            raise ValueError(f"invalid loop_range: {value!r}")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        a, b = int(value[0]), int(value[1])
    else:
        raise ValueError(f"invalid loop_range: {value!r} (expected '1-4' or [1, 4])")
    if a < 1 or b < 1:
        raise ValueError("loop_range measures must be >= 1")
    if a > b:
        a, b = b, a
    return a - 1, b - 1


def _parse_lane_param(text: str) -> tuple[str, int]:
    s = str(text).strip().upper()
    if s in ("VEL", "VELOCITY"):
        return ("vel", 0)
    if s in ("PITCH", "PIT", "BEND"):
        return ("pitch", 0)
    if s.startswith("CC"):
        rest = s[2:].lstrip(":").strip()
        num = int(rest)
        if not 0 <= num <= 127:
            raise ValueError(f"CC number out of range (0..127): {num}")
        return ("cc", num)
    raise ValueError(f"unknown lane param {text!r} (use VEL, PITCH, or CC:<num>)")


def _format_lane_param(param: tuple[str, int]) -> str:
    kind, num = param
    if kind == "vel":
        return "VEL"
    if kind == "pitch":
        return "PITCH"
    return f"CC:{num}"


class SessionController:
    """Unified headless/TUI controller exposing all 20 RCM98 MCP operations."""

    def __init__(
        self,
        song: model.Song | None = None,
        player: player_mod.Player | None = None,
        undo_stack: model.UndoStack | None = None,
        extra_drum_notes: set[int] | None = None,
        *,
        audio_mode: str = "auto",
        backend_info: str = "null (lazy audio)",
        attached: bool = False,
        on_mutated: Callable[[str], None] | None = None,
        on_song_replaced: Callable[[model.Song, str], None] | None = None,
        get_dirty: Callable[[], bool] | None = None,
        set_dirty: Callable[[bool], None] | None = None,
        get_backend_info: Callable[[], str] | None = None,
        set_backend_info: Callable[[str], None] | None = None,
    ):
        self.song = song if song is not None else model.new_song()
        self.player = (
            player
            if player is not None
            else player_mod.Player(self.song, player_mod.NullBackend("lazy null"), gm_translate=False)
        )
        self.undo_stack = undo_stack if undo_stack is not None else model.UndoStack()
        self.extra_drum_notes = extra_drum_notes if extra_drum_notes is not None else set()
        self.meas_clip: list | None = None
        self.track_clip: dict | None = None
        self.audio_mode = (audio_mode or "auto").lower()
        self._attached = attached
        self._audio_initialized = attached or (self.audio_mode == "null")
        self._fluidsynth_proc = None
        self._backend_info = backend_info
        self._dirty = False
        self._on_mutated = on_mutated
        self._on_song_replaced = on_song_replaced
        self._get_dirty = get_dirty
        self._set_dirty = set_dirty
        self._get_backend_info = get_backend_info
        self._set_backend_info = set_backend_info

    @classmethod
    def attach_app(cls, app: Any) -> "SessionController":
        """Attach controller to a live curses TUI App instance (Mode B)."""
        def _on_mutated(label: str):
            app._clamp_cursors()
            app._fix_field()
            app.status = f"[MCP] {label}"

        def _on_song_replaced(song: model.Song, label: str):
            app.song = song
            app.song_is_mt32 = bool(song.ctrl_sysex.get("CM6"))
            app.track_idx = 0
            app.measure_idx = 0
            app.event_idx = 0
            app.sel_anchor = None
            app.edit_buf = ""
            app.rhythm_override = None
            app.lane_param = None
            app.wide = False
            app.status = f"[MCP] {label}"

        return cls(
            song=app.song,
            player=app.player,
            undo_stack=app.undo_stack,
            extra_drum_notes=app.extra_drum_notes,
            audio_mode="attached",
            backend_info=app.backend_info,
            attached=True,
            on_mutated=_on_mutated,
            on_song_replaced=_on_song_replaced,
            get_dirty=lambda: bool(app.dirty),
            set_dirty=lambda v: setattr(app, "dirty", bool(v)),
            get_backend_info=lambda: str(app.backend_info),
            set_backend_info=lambda v: setattr(app, "backend_info", str(v)),
        )

    # -- internal state helpers -------------------------------------------
    @property
    def dirty(self) -> bool:
        return self._get_dirty() if self._get_dirty else self._dirty

    @dirty.setter
    def dirty(self, value: bool):
        if self._set_dirty:
            self._set_dirty(bool(value))
        else:
            self._dirty = bool(value)

    @property
    def backend_info(self) -> str:
        return self._get_backend_info() if self._get_backend_info else self._backend_info

    @backend_info.setter
    def backend_info(self, value: str):
        if self._set_backend_info:
            self._set_backend_info(str(value))
        else:
            self._backend_info = str(value)

    def _notify_mutated(self, label: str, refresh_player: bool = True, mark_dirty: bool = True):
        if refresh_player:
            self.player.refresh()
        if mark_dirty:
            self.dirty = True
        if self._on_mutated:
            self._on_mutated(label)

    def _notify_song_replaced(self, song: model.Song, label: str):
        self.song = song
        self.player.load_song(song)
        self.undo_stack.clear()
        self.dirty = False
        if self._on_song_replaced:
            self._on_song_replaced(song, label)

    def _get_track(self, track: int) -> tuple[int, model.Track]:
        if not self.song.tracks:
            raise ValueError("song has no tracks")
        ti = int(track) - 1
        if not 0 <= ti < len(self.song.tracks):
            raise ValueError(f"track out of range (1..{len(self.song.tracks)}): {track}")
        return ti, self.song.tracks[ti]

    def _get_measure(self, tr: model.Track, meas: int, ensure: bool = False) -> tuple[int, list]:
        mi = int(meas) - 1
        if mi < 0:
            raise ValueError(f"meas must be >= 1: {meas}")
        if ensure:
            while len(tr.measures) <= mi:
                tr.measures.append([])
        if mi >= len(tr.measures):
            raise ValueError(f"meas out of range (1..{len(tr.measures)}): {meas}")
        return mi, tr.measures[mi]

    def _ensure_audio(self):
        """Lazily initialize FluidSynth / ALSA MIDI in standalone Mode A."""
        if self._audio_initialized or self._attached:
            return
        self._audio_initialized = True
        if self.audio_mode == "null":
            return
        # Never allow audio startup messages to pollute MCP stdio stdout.
        with contextlib.redirect_stdout(sys.stderr):
            backend = None
            info = ""
            gm_translate = False
            if self.audio_mode in ("auto", "fluidsynth"):
                soundfonts = player_mod.find_soundfonts()
                if player_mod.find_fluidsynth() and soundfonts:
                    backend, proc, info = player_mod.start_fluidsynth(soundfonts[0])
                    if backend is not None:
                        self._fluidsynth_proc = proc
                        gm_translate = True
            if backend is None and self.audio_mode in ("auto", "midi"):
                backend, info2 = player_mod.open_output()
                info = f"{info} {info2}".strip() if info else info2
            if backend is not None:
                try:
                    self.player.backend.close()
                except Exception:
                    pass
                self.player.backend = backend
                self.player.gm_translate = gm_translate
                self.player.audio_engine.set_null_output(
                    isinstance(backend, player_mod.NullBackend)
                )
                self.backend_info = info or "audio ready"

    def close(self):
        if self._attached:
            return
        try:
            self.player.stop()
        except Exception:
            pass
        try:
            self.player.audio_engine.close()
        except Exception:
            pass
        try:
            self.player.backend.close()
        except Exception:
            pass
        if self._fluidsynth_proc is not None:
            try:
                self._fluidsynth_proc.terminate()
            except Exception:
                pass
            self._fluidsynth_proc = None

    def _measure_start_tick(self, meas_idx: int, track: model.Track | None = None) -> int:
        exp = self.player.expanded
        offsets = getattr(exp, "measure_offsets", None)
        if offsets and 0 <= meas_idx < len(offsets):
            return int(exp.start_time + offsets[meas_idx])
        if track is not None:
            t = int(exp.start_time)
            for i in range(min(meas_idx, len(track.measures))):
                t += model.measure_ticks(track.measures[i])
            return t
        return int(exp.start_time + meas_idx * model.nominal_measure_ticks(self.song))

    def _current_meas_1based(self, tick: float) -> int:
        exp = self.player.expanded
        offsets = getattr(exp, "measure_offsets", None)
        if not offsets:
            return 1
        rel = max(0.0, tick - exp.start_time)
        idx = 0
        for i, off in enumerate(offsets):
            if off <= rel:
                idx = i
            else:
                break
        return idx + 1

    # -- A. Song / File / History (6) -------------------------------------
    def song_new(
        self,
        title: str = "UNTITLED",
        tracks: int = 18,
        time_base: int = 48,
        tempo: int = 120,
        beat_n: int = 4,
        beat_d: int = 4,
        key: str = "C",
    ) -> dict[str, Any]:
        if not (1 <= int(tracks) <= 36):
            return _err("tracks must be 1..36")
        if not (24 <= int(time_base) <= 960):
            return _err("time_base must be 24..960")
        if not (20 <= int(tempo) <= 300):
            return _err("tempo must be 20..300")
        if not (1 <= int(beat_n) <= 32 and int(beat_d) in (1, 2, 4, 8, 16, 32)):
            return _err(f"invalid beat signature {beat_n}/{beat_d}")
        song = model.new_song(
            title=str(title),
            tracks=int(tracks),
            time_base=int(time_base),
            tempo=int(tempo),
            beat_n=int(beat_n),
            beat_d=int(beat_d),
        )
        song.key = model.parse_key_name(str(key))
        self._notify_song_replaced(song, f"NEW SONG: {song.title_text()}")
        return _ok(message="new song created", info=self.song_info())

    def song_load(self, path: str) -> dict[str, Any]:
        full = os.path.expanduser(str(path).strip())
        if not full:
            return _err("path is empty")
        try:
            if full.lower().endswith((".mid", ".midi")):
                song = format_smf.load_file(full)
            else:
                song = format_rcp.load_file(full)
        except (model.RcmError, OSError, ValueError) as exc:
            return _err(f"load failed: {exc}")
        self._notify_song_replaced(song, f"LOADED: {os.path.basename(full)}")
        return _ok(path=full, warnings=list(song.warnings), info=self.song_info())

    def song_save(self, path: str, overwrite: bool = False) -> dict[str, Any]:
        dest = os.path.expanduser(str(path).strip())
        if not dest:
            return _err("path is empty")
        if os.path.exists(dest) and not overwrite:
            return _err(
                f"file already exists: {dest} (pass overwrite=True to replace)"
            )
        parent = os.path.dirname(os.path.abspath(dest))
        if parent and not os.path.isdir(parent):
            return _err(f"directory does not exist: {parent}")
        lower = dest.lower()
        try:
            if lower.endswith((".rcp", ".r36")):
                stats = format_rcp_export.export_rcp(self.song, dest)
                fmt = "rcp"
            elif lower.endswith(".g36"):
                stats = format_rcp_export.export_g36(self.song, dest)
                fmt = "g36"
            else:
                stats = format_smf_export.export_smf(self.song, dest)
                fmt = "smf"
        except (model.RcmError, OSError, ValueError) as exc:
            return _err(f"save failed: {exc}")
        self.dirty = False
        if self._on_mutated:
            self._on_mutated(f"SAVED {fmt.upper()}: {os.path.basename(dest)}")
        return _ok(format=fmt, stats=stats)

    def song_info(self) -> dict[str, Any]:
        song = self.song
        tracks = []
        for ti, tr in enumerate(song.tracks):
            prg = None
            for m in tr.measures:
                for ev in m:
                    if ev[0] == model.PROGRAM and len(ev) > 2:
                        prg = ev[2] & 0x7F
                        break
                if prg is not None:
                    break
            ev_count = sum(len(m) for m in tr.measures)
            tracks.append({
                "track": ti + 1,
                "midi_ch": 0 if tr.midi_ch < 0 else tr.ch_no + 1,
                "muted": bool(tr.muted),
                "solo": bool(tr.solo),
                "key_shift": tr.key_shift,
                "st_plus": tr.st_shift,
                "memo": tr.memo_text(),
                "measures": len(tr.measures),
                "events": ev_count,
                "initial_prg": prg,
                "initial_prg_name": (
                    GM_NAMES[prg] if (prg is not None and 0 <= prg < len(GM_NAMES)) else None
                ),
            })
        return _ok(
            title=song.title_text(),
            source_path=song.source_path,
            source_format=getattr(song, "source_format", ""),
            tempo=song.tempo,
            beat=f"{song.beat_n}/{song.beat_d}",
            beat_n=song.beat_n,
            beat_d=song.beat_d,
            key=model.key_name(song.key),
            time_base=song.time_base,
            nominal_measure_ticks=model.nominal_measure_ticks(song),
            play_bias=song.play_bias,
            max_measures=song.max_measures(),
            track_count=len(song.tracks),
            audio_offset_ms=float(getattr(song, "audio_offset_ms", 0.0)),
            audio_latency_ms=float(getattr(song, "audio_latency_ms", 0.0)),
            audio_track_count=len(song.audio_tracks),
            audio_tracks=self._audio_tracks_summary(),
            dirty=self.dirty,
            undo_depth=len(self.undo_stack._undo),
            redo_depth=len(self.undo_stack._redo),
            player=self._player_status_dict(),
            tracks=tracks,
        )

    def song_config(
        self,
        title: str | None = None,
        tempo: int | None = None,
        beat: str | None = None,
        key: str | None = None,
        time_base: int | None = None,
        play_bias: int | None = None,
        auto_key: bool = False,
    ) -> dict[str, Any]:
        song = self.song
        changes = []
        new_beat = _parse_beat(beat) if beat is not None else None
        new_key = model.parse_key_name(key) if key is not None else None
        if tempo is not None and not (20 <= int(tempo) <= 300):
            return _err("tempo must be 20..300")
        if time_base is not None and not (24 <= int(time_base) <= 960):
            return _err("time_base must be 24..960")
        if play_bias is not None and not (-63 <= int(play_bias) <= 63):
            return _err("play_bias must be -63..63")

        detected = None
        if auto_key:
            detected = theory.detect_song_key(song)
            if detected is None:
                return _err("AUTO-KEY needs at least 3 melodic notes")

        self.undo_stack.push(song, "song_config")
        if title is not None:
            song.title = str(title).encode("cp932", "replace")[:64]
            changes.append("title")
        if tempo is not None:
            song.tempo = int(tempo)
            changes.append("tempo")
        if new_beat is not None:
            song.beat_n, song.beat_d = new_beat
            changes.append("beat")
        if new_key is not None:
            song.key = new_key
            changes.append("key")
        if time_base is not None:
            song.time_base = int(time_base)
            changes.append("time_base")
        if play_bias is not None:
            song.play_bias = int(play_bias)
            changes.append("play_bias")
        if detected is not None:
            dkey, dscore = detected
            song.key = model.parse_key_name(dkey)
            changes.append(f"auto_key={dkey}(r={dscore:.2f})")

        self._notify_mutated("CONF " + ",".join(changes or ["noop"]))
        return _ok(
            changes=changes,
            title=song.title_text(),
            tempo=song.tempo,
            beat=f"{song.beat_n}/{song.beat_d}",
            key=model.key_name(song.key),
            time_base=song.time_base,
            play_bias=song.play_bias,
            detected_key=({"key": detected[0], "score": round(detected[1], 4)} if detected else None),
        )

    def song_history(self, op: str) -> dict[str, Any]:
        action = str(op).strip().lower()
        if action == "undo":
            label = self.undo_stack.undo(self.song)
            if label is None:
                return _err("nothing to undo")
            self._notify_mutated(f"UNDO: {label}", mark_dirty=True)
            return _ok(
                op="undo",
                label=label,
                undo_depth=len(self.undo_stack._undo),
                redo_depth=len(self.undo_stack._redo),
            )
        if action == "redo":
            label = self.undo_stack.redo(self.song)
            if label is None:
                return _err("nothing to redo")
            self._notify_mutated(f"REDO: {label}", mark_dirty=True)
            return _ok(
                op="redo",
                label=label,
                undo_depth=len(self.undo_stack._undo),
                redo_depth=len(self.undo_stack._redo),
            )
        return _err(f"invalid history op {op!r} (expected 'undo' or 'redo')")

    # -- B. Track management (2) ------------------------------------------
    def track_config(
        self,
        track: int,
        midi_ch: int | None = None,
        key_shift: int | None = None,
        st_plus: int | None = None,
        memo: str | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        prg_override: int | None = None,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        if midi_ch is not None and not (0 <= int(midi_ch) <= 16):
            return _err("midi_ch must be 0 (OFF) or 1..16")
        if key_shift is not None and not (-63 <= int(key_shift) <= 63):
            return _err("key_shift must be -63..63")
        if st_plus is not None and not (-480 <= int(st_plus) <= 480):
            return _err("st_plus must be -480..480")
        if prg_override is not None and not (-1 <= int(prg_override) <= 127):
            return _err("prg_override must be -1 (clear) or 0..127")

        only_live_mix = all(
            v is None for v in (midi_ch, key_shift, st_plus, memo, prg_override)
        ) and (muted is not None or solo is not None)

        self.undo_stack.push(self.song, f"track_config TRK{ti + 1}")
        if midi_ch is not None:
            ch = int(midi_ch)
            tr.midi_ch = -1 if ch == 0 else ch - 1
        if key_shift is not None:
            tr.key_shift = int(key_shift)
        if st_plus is not None:
            tr.st_shift = int(st_plus)
        if memo is not None:
            tr.memo = str(memo).encode("cp932", "replace")[:36]
        if muted is not None:
            tr.mode = (tr.mode | 1) if muted else (tr.mode & ~1)
        if solo is not None:
            tr.solo = bool(solo)
        if prg_override is not None and tr.ch_no >= 0:
            val = int(prg_override)
            self.player.set_override(tr.ch_no, None if val < 0 else val)

        if only_live_mix and self.player.state == "playing":
            self.player.sync_mute_solo()
            self._notify_mutated(f"TRK{ti + 1} mix", refresh_player=False)
        else:
            self._notify_mutated(f"TRK{ti + 1} config")

        ovr = self.player.program_overrides.get(tr.ch_no) if tr.ch_no >= 0 else None
        return _ok(
            track=ti + 1,
            midi_ch=0 if tr.midi_ch < 0 else tr.ch_no + 1,
            key_shift=tr.key_shift,
            st_plus=tr.st_shift,
            memo=tr.memo_text(),
            muted=bool(tr.muted),
            solo=bool(tr.solo),
            prg_override=ovr,
        )

    def track_op(
        self,
        op: str,
        track: int,
        target_track: int | None = None,
    ) -> dict[str, Any]:
        action = str(op).strip().lower()
        ti, tr = self._get_track(track)
        if action == "copy":
            self.track_clip = model.copy_track_data(tr)
            return _ok(op="copy", track=ti + 1, measures=len(tr.measures))
        if action == "paste":
            if self.track_clip is None:
                return _err("track clipboard is empty (copy a track first)")
            self.undo_stack.push(self.song, f"paste TRK{ti + 1}")
            model.paste_track_data(tr, self.track_clip)
            self._notify_mutated(f"PASTE TRK{ti + 1}")
            return _ok(op="paste", track=ti + 1, measures=len(tr.measures))
        if action == "clear":
            self.undo_stack.push(self.song, f"clear TRK{ti + 1}")
            model.clear_track(tr)
            self._notify_mutated(f"CLEAR TRK{ti + 1}")
            return _ok(op="clear", track=ti + 1)
        if action == "swap":
            if target_track is None:
                return _err("swap requires target_track")
            ti_b, _tr_b = self._get_track(target_track)
            self.undo_stack.push(self.song, f"swap TRK{ti + 1}/TRK{ti_b + 1}")
            model.swap_tracks(self.song, ti, ti_b)
            self._notify_mutated(f"SWAP TRK{ti + 1}<->TRK{ti_b + 1}")
            return _ok(op="swap", track=ti + 1, target_track=ti_b + 1)
        if action == "merge":
            if target_track is not None:
                _tb, src_tr = self._get_track(target_track)
                src_measures = [list(m) for m in src_tr.measures]
                src_lbl = f"TRK{target_track}"
            elif self.track_clip is not None:
                src_measures = self.track_clip["measures"]
                src_lbl = "clipboard"
            else:
                return _err("merge requires target_track or a copied track clipboard")
            self.undo_stack.push(self.song, f"merge {src_lbl} -> TRK{ti + 1}")
            model.merge_tracks(self.song, tr, src_measures)
            self._notify_mutated(f"MERGE {src_lbl}->TRK{ti + 1}")
            return _ok(op="merge", track=ti + 1, source=src_lbl, measures=len(tr.measures))
        return _err(f"invalid track_op {op!r}")

    # -- C. Measures / Structure / Bulk Notes (3) -------------------------
    def measure_read(
        self,
        track: int,
        start_meas: int = 1,
        end_meas: int | None = None,
        format: str = "compact",
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        if not tr.measures:
            return _ok(track=ti + 1, format=format, measures=[])
        a = max(1, int(start_meas))
        b = a if end_meas is None else max(a, int(end_meas))
        if a > len(tr.measures):
            return _err(f"start_meas out of range (1..{len(tr.measures)}): {a}")
        b = min(b, len(tr.measures))
        fmt = str(format).strip().lower()
        key_sig = model.key_name(self.song.key)
        tb = max(1, self.song.time_base)
        out = []
        for mi in range(a - 1, b):
            m = tr.measures[mi]
            total_ticks = model.measure_ticks(m)
            if fmt == "compact":
                out.append({
                    "index": mi + 1,
                    "ticks": total_ticks,
                    "compact": theory.format_measure_compact(self.song, tr, mi),
                })
            elif fmt == "events":
                ev_list = []
                pos = 0
                for ei, ev in enumerate(m):
                    ev_list.append({
                        "event_idx": ei,
                        "tick": pos,
                        "label": _event_label(ev, key_sig),
                        "raw": [int(x) for x in ev],
                    })
                    pos += model.effective_st(ev)
                out.append({"index": mi + 1, "ticks": total_ticks, "events": ev_list})
            elif fmt == "beats":
                notes = []
                controls = []
                pos = 0
                for ei, ev in enumerate(m):
                    if ev[0] < 0x80:
                        if len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
                            notes.append({
                                "pitch": int(ev[0]),
                                "note": theory.pitch_label(ev[0], key_sig),
                                "startBeat": round(pos / tb, 4),
                                "durationBeats": round(ev[2] / tb, 4),
                                "velocity": int(ev[3]),
                            })
                    else:
                        controls.append({
                            "event_idx": ei,
                            "tick": pos,
                            "beat": round(pos / tb, 4),
                            "kind": _event_label(ev, key_sig),
                            "raw": [int(x) for x in ev],
                        })
                    pos += model.effective_st(ev)
                out.append({
                    "index": mi + 1,
                    "ticks": total_ticks,
                    "notes": notes,
                    "controls": controls,
                })
            else:
                return _err(f"invalid format {format!r} (expected compact|beats|events)")
        return _ok(track=ti + 1, key=key_sig, format=fmt, measures=out)

    def measure_write_notes(
        self,
        track: int,
        measures: list,
        preserve_controls: bool = True,
        title: str = "MCP Edit",
        explanation: str = "",
    ) -> dict[str, Any]:
        ti, _tr = self._get_track(track)
        try:
            rev = ai_assist.validate_revision(
                {"title": title, "explanation": explanation, "measures": measures},
                self.song,
            )
        except (ValueError, TypeError, KeyError) as exc:
            return _err(f"invalid measures payload: {exc}")
        self.undo_stack.push(self.song, f"write notes TRK{ti + 1}")
        written, note_count = ai_assist.apply_revision(
            self.song, rev, ti, preserve_controls=bool(preserve_controls)
        )
        self._notify_mutated(f"WRITE TRK{ti + 1} ({written}m, {note_count}n)")
        return _ok(
            track=ti + 1,
            measures_written=written,
            notes_written=note_count,
            preserve_controls=bool(preserve_controls),
        )

    def measure_op(
        self,
        op: str,
        track: int,
        meas: int,
        target_meas: int | None = None,
    ) -> dict[str, Any]:
        action = str(op).strip().lower()
        ti, tr = self._get_track(track)
        mi, _m = self._get_measure(tr, meas, ensure=False)
        if action in ("insert_after", "insert_before"):
            before = action == "insert_before"
            self.undo_stack.push(self.song, f"{action} TRK{ti + 1} m{mi + 1}")
            new_mi = model.insert_measure(tr, mi, before=before)
            model.rebuild_extracted(tr)
            self._notify_mutated(f"MEAS INS TRK{ti + 1} m{new_mi + 1}")
            return _ok(op=action, track=ti + 1, meas=new_mi + 1, total_measures=len(tr.measures))
        if action == "delete":
            self.undo_stack.push(self.song, f"delete TRK{ti + 1} m{mi + 1}")
            new_mi = model.delete_measure(tr, mi)
            model.rebuild_extracted(tr)
            self._notify_mutated(f"MEAS DEL TRK{ti + 1} m{mi + 1}")
            return _ok(op="delete", track=ti + 1, meas=new_mi + 1, total_measures=len(tr.measures))
        if action == "clear":
            self.undo_stack.push(self.song, f"clear TRK{ti + 1} m{mi + 1}")
            model.clear_measure(tr, mi)
            model.rebuild_extracted(tr)
            self._notify_mutated(f"MEAS CLR TRK{ti + 1} m{mi + 1}")
            return _ok(op="clear", track=ti + 1, meas=mi + 1)
        if action == "copy":
            self.meas_clip = model.copy_measure(tr, mi)
            return _ok(op="copy", track=ti + 1, meas=mi + 1, events=len(self.meas_clip))
        if action == "paste":
            if self.meas_clip is None:
                return _err("measure clipboard is empty (copy a measure first)")
            self.undo_stack.push(self.song, f"paste TRK{ti + 1} m{mi + 1}")
            model.paste_measure(tr, mi, self.meas_clip)
            model.rebuild_extracted(tr)
            self._notify_mutated(f"MEAS PST TRK{ti + 1} m{mi + 1}")
            return _ok(op="paste", track=ti + 1, meas=mi + 1, events=len(self.meas_clip))
        if action == "set_same":
            if target_meas is None:
                return _err("set_same requires target_meas (1-based)")
            tgt = int(target_meas) - 1
            self.undo_stack.push(self.song, f"SameMeas TRK{ti + 1} m{mi + 1}->{tgt + 1}")
            try:
                model.set_same_measure(tr, mi, tgt)
            except ValueError as exc:
                self.undo_stack.undo(self.song)
                return _err(str(exc))
            model.rebuild_extracted(tr)
            self._notify_mutated(f"SAME TRK{ti + 1} m{mi + 1}->m{tgt + 1}")
            return _ok(op="set_same", track=ti + 1, meas=mi + 1, target_meas=tgt + 1)
        if action == "expand_same":
            self.undo_stack.push(self.song, f"expand SameMeas TRK{ti + 1} m{mi + 1}")
            if not model.expand_same_measure(tr, mi):
                self.undo_stack.undo(self.song)
                return _err(f"measure {mi + 1} is not a SameMeas")
            model.rebuild_extracted(tr)
            self._notify_mutated(f"EXP-SAME TRK{ti + 1} m{mi + 1}")
            return _ok(op="expand_same", track=ti + 1, meas=mi + 1, events=len(tr.measures[mi]))
        return _err(f"invalid measure_op {op!r}")

    # -- D. Precision Event Editing & Transforms (4) ----------------------
    def event_insert(
        self,
        track: int,
        meas: int,
        after_idx: int = -1,
        kind: str = "NOTE",
        pitch: int | str = 60,
        st: int | None = None,
        gt: int | None = None,
        vel: int = 100,
        val1: int = 0,
        val2: int = 0,
        text: str = "",
        chord: bool = False,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        mi, m = self._get_measure(tr, meas, ensure=True)
        k = str(kind).strip().upper()
        limit = model.field_limit(self.song)
        self.undo_stack.push(self.song, f"insert {k} TRK{ti + 1} m{mi + 1}")
        try:
            if k in ("NOTE", "CHORD"):
                is_chord = chord or (k == "CHORD")
                midi_pitch = _parse_pitch(pitch)
                use_st = 0 if is_chord else (self.song.time_base if st is None else int(st))
                use_gt = max(1, int(round(self.song.time_base * 0.9))) if gt is None else int(gt)
                use_st = max(0, min(limit, use_st))
                use_gt = max(0, min(limit, use_gt))
                use_vel = max(0, min(127, int(vel)))
                at = model.insert_event_after(tr, mi, int(after_idx), (midi_pitch, use_st, use_gt, use_vel))
            elif k == "REST":
                ticks = self.song.time_base if st is None else int(st)
                at = model.insert_rest(self.song, tr, mi, int(after_idx), ticks)
            elif k in _SPECIAL_BY_NAME:
                tpl = list(_SPECIAL_BY_NAME[k])
                use_st = 0 if st is None else max(0, min(limit, int(st)))
                if k == "COMMENT":
                    payload = text.encode("cp932", "replace") if text else b"  "
                    ev = (model.COMMENT,) + tuple(payload)
                elif k == "LOOP_START":
                    ev = (model.LOOP_START, 0, 0, 0)
                elif k == "LOOP_END":
                    cnt = max(0, min(255, int(val1 if val1 else (gt or 2))))
                    ev = (model.LOOP_END, cnt, 0, 0)
                else:
                    g = tpl[2] if gt is None else int(gt)
                    v = tpl[3] if (val1 == 0 and k == "PITCH" and vel != 100) else int(val1)
                    if k == "PROGRAM":
                        ev = (model.PROGRAM, use_st, max(0, min(127, g)), max(0, min(127, val2)))
                    elif k == "CONTROL":
                        cc_no = tpl[2] if gt is None else int(gt)
                        cc_val = int(val1 if val1 or vel == 100 else vel)
                        ev = (model.CONTROL, use_st, max(0, min(127, cc_no)), max(0, min(127, cc_val)))
                    elif k == "PITCH":
                        # Raw RCP pitch bytes: (0xE6, st, lo7, hi7) where 0/64 is center.
                        lo = max(0, min(127, int(g)))
                        hi = max(0, min(127, int(v if (val1 or vel != 100) else 64)))
                        ev = (model.PITCH, use_st, lo, hi)
                    elif k == "TEMPO":
                        ev = (model.TEMPO, use_st, max(0, min(255, g)), max(0, min(255, int(val1))))
                    elif k in ("BANK_PRG", "BANK_PRG_L"):
                        ev = (tpl[0], use_st, max(0, min(127, g)), max(0, min(127, int(val1))))
                    elif k == "MIDI_CH":
                        ev = (model.MIDI_CH, use_st, max(0, min(32, g)), 0)
                    elif k == "AFTER_C":
                        ev = (model.AFTER_C, use_st, max(0, min(127, g)), 0)
                    elif k == "AFTER_K":
                        ev = (model.AFTER_K, use_st, max(0, min(127, g)), max(0, min(127, int(val1))))
                    elif k == "MUSIC_KEY":
                        ev = (model.MUSIC_KEY, use_st, max(0, min(255, g)), max(0, min(255, int(val1))))
                    else:
                        ev = (tpl[0], use_st, max(0, min(255, g)), max(0, min(255, int(val1))))
                at = model.insert_event_after(tr, mi, int(after_idx), ev)
            else:
                raise ValueError(
                    f"unknown event kind {kind!r} (valid: NOTE, CHORD, REST, "
                    + ", ".join(sorted(_SPECIAL_BY_NAME)) + ")"
                )
        except (ValueError, TypeError) as exc:
            self.undo_stack.undo(self.song)
            return _err(str(exc))

        model.rebuild_extracted(tr)
        self._notify_mutated(f"INS {k} TRK{ti + 1} m{mi + 1}#{at}")
        return _ok(
            track=ti + 1,
            meas=mi + 1,
            event_idx=at,
            event=[int(x) for x in tr.measures[mi][at]],
        )

    def event_edit(
        self,
        track: int,
        meas: int,
        event_idx: int,
        field: str,
        value: int | str,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        mi, m = self._get_measure(tr, meas, ensure=False)
        ei = int(event_idx)
        if not 0 <= ei < len(m):
            return _err(f"event_idx out of range (0..{len(m) - 1}): {ei}")
        fld = str(field).strip().lower()
        ev = m[ei]
        if fld not in model.event_fields(ev):
            return _err(f"field {fld!r} not editable on event; editable={model.event_fields(ev)}")
        try:
            int_val = _parse_pitch(value) if fld == "note" else int(value)
        except ValueError as exc:
            return _err(str(exc))
        self.undo_stack.push(self.song, f"edit {fld} TRK{ti + 1} m{mi + 1}#{ei}")
        model.set_event_field(self.song, tr, mi, ei, fld, int_val)
        model.rebuild_extracted(tr)
        self._notify_mutated(f"EDIT TRK{ti + 1} m{mi + 1}#{ei} {fld}={int_val}")
        return _ok(
            track=ti + 1,
            meas=mi + 1,
            event_idx=ei,
            event=[int(x) for x in tr.measures[mi][ei]],
        )

    def event_delete(
        self,
        track: int,
        meas: int,
        start_idx: int,
        end_idx: int | None = None,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        mi, m = self._get_measure(tr, meas, ensure=False)
        if not m:
            return _err(f"measure {mi + 1} is empty")
        lo = int(start_idx)
        if not 0 <= lo < len(m):
            return _err(f"start_idx out of range (0..{len(m) - 1}): {lo}")
        self.undo_stack.push(self.song, f"delete TRK{ti + 1} m{mi + 1}")
        if end_idx is None or int(end_idx) == lo:
            model.delete_event(self.song, tr, mi, lo)
            remaining = len(tr.measures[mi])
        else:
            hi = int(end_idx)
            if not 0 <= hi < len(m):
                self.undo_stack.undo(self.song)
                return _err(f"end_idx out of range (0..{len(m) - 1}): {hi}")
            model.delete_range(self.song, tr, mi, lo, hi)
            remaining = len(tr.measures[mi])
        model.rebuild_extracted(tr)
        self._notify_mutated(f"DEL TRK{ti + 1} m{mi + 1}")
        return _ok(track=ti + 1, meas=mi + 1, remaining_events=remaining)

    def transform(
        self,
        track: int,
        meas: int,
        op: str,
        value: str | int,
        start_idx: int | None = None,
        end_idx: int | None = None,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        mi, m = self._get_measure(tr, meas, ensure=False)
        if not m:
            return _err(f"measure {mi + 1} is empty")
        lo = 0 if start_idx is None else int(start_idx)
        hi = (len(m) - 1) if end_idx is None else int(end_idx)
        action = str(op).strip().lower()
        self.undo_stack.push(self.song, f"transform {action} TRK{ti + 1} m{mi + 1}")
        try:
            if action == "transpose":
                changed = model.transform_transpose(tr, mi, lo, hi, int(value))
            elif action == "vel_offset":
                changed = model.transform_velocity_offset(tr, mi, lo, hi, int(value))
            elif action == "vel_ramp":
                s = str(value).strip()
                if "-" not in s:
                    raise ValueError("vel_ramp expects 'start-end' (e.g. '40-110')")
                a_s, b_s = s.split("-", 1)
                changed = model.transform_velocity_ramp(tr, mi, lo, hi, int(a_s), int(b_s))
            elif action == "gate_ratio":
                changed = model.transform_gate_ratio(self.song, tr, mi, lo, hi, int(value))
            elif action == "quantize":
                changed = model.transform_quantize(self.song, tr, mi, lo, hi, int(value))
            else:
                raise ValueError(
                    f"invalid transform op {op!r} "
                    "(transpose|vel_offset|vel_ramp|gate_ratio|quantize)"
                )
        except (ValueError, TypeError) as exc:
            self.undo_stack.undo(self.song)
            return _err(str(exc))
        model.rebuild_extracted(tr)
        self._notify_mutated(f"XFORM {action} TRK{ti + 1} m{mi + 1} ({changed})")
        return _ok(op=action, track=ti + 1, meas=mi + 1, changed=changed)

    # -- E. Rhythm Matrix & RCM Tables (2) --------------------------------
    def rhythm_matrix(
        self,
        op: str,
        track: int,
        meas: int,
        edits: list | None = None,
        add_note: int | None = None,
    ) -> dict[str, Any]:
        ti, tr = self._get_track(track)
        mi, m = self._get_measure(tr, meas, ensure=(str(op).lower() == "edit"))
        step = rhythm.step_ticks(self.song)
        if step <= 0:
            return _err(f"time_base {self.song.time_base} has no 16th-note grid")

        def _rows() -> list[int]:
            base, _names = rhythm.track_instruments(self.song, tr, gm=self.player.gm_translate)
            return sorted(set(base) | self.extra_drum_notes, reverse=True)

        action = str(op).strip().lower()
        if action == "read":
            mat = rhythm.build_matrix(self.song, m, gm=self.player.gm_translate, rows=_rows())
            grid = []
            for note in mat["rows"]:
                hits = {}
                for s in range(mat["steps"]):
                    if (note, s) in mat["cells"]:
                        v, c, off = mat["cells"][(note, s)]
                        hits[str(s)] = {"vel": v, "count": c, "offgrid": off, "tier": rhythm.tier_of(v) + 1}
                grid.append({"note": note, "name": mat["names"][note], "steps": hits})
            return _ok(
                track=ti + 1,
                meas=mi + 1,
                step_ticks=mat["step"],
                steps=mat["steps"],
                total_hits=mat["hits"],
                offgrid=mat["offgrid"],
                rows=grid,
            )

        if action == "edit":
            if add_note is not None:
                n = int(add_note)
                if not 0 <= n <= 127:
                    return _err("add_note must be 0..127")
                self.extra_drum_notes.add(n)
            edit_list = list(edits or [])
            if edit_list:
                self.undo_stack.push(self.song, f"rhythm edit TRK{ti + 1} m{mi + 1}")
            applied = 0
            errors = []
            nominal = model.nominal_measure_ticks(self.song)
            for item in edit_list:
                if not isinstance(item, dict):
                    errors.append(f"invalid edit entry: {item!r}")
                    continue
                try:
                    note = int(item["note"])
                    s = int(item["step"])
                    if not (0 <= note <= 127 and s >= 0):
                        raise ValueError("note must be 0..127 and step >= 0")
                    delete = bool(item.get("delete", False))
                    if "tier" in item and item["tier"] is not None:
                        t_idx = max(0, min(2, int(item["tier"]) - 1))
                        vel = rhythm.VEL_TIERS[t_idx]
                    else:
                        vel = max(1, min(127, int(item.get("velocity", 100))))
                    gt = max(1, min(model.field_limit(self.song), int(item.get("gate", max(1, step - 1)))))
                    on, off = rhythm.cell_events(tr.measures[mi], step, note, s)
                    if off:
                        errors.append(f"cell ({note}, step={s}) has off-grid hit (skipped)")
                        continue
                    if delete:
                        for ei in sorted(on, reverse=True):
                            model.delete_event(self.song, tr, mi, ei)
                        applied += 1
                    elif on:
                        model.set_event_field(self.song, tr, mi, on[0], "vel", vel)
                        applied += 1
                    else:
                        sil_on, _sil_off = rhythm.cell_silent(tr.measures[mi], step, note, s)
                        if sil_on:
                            ei = sil_on[0]
                            ev = tr.measures[mi][ei]
                            model.set_event_field(self.song, tr, mi, ei, "vel", vel)
                            if ev[2] <= 0:
                                model.set_event_field(self.song, tr, mi, ei, "gt", gt)
                        else:
                            tick = s * step
                            tail_st = max(step, nominal)
                            cur_total = model.measure_ticks(tr.measures[mi])
                            if tr.measures[mi] and tick >= cur_total:
                                # Extend last event's ST to cover target tick + 1 step
                                last_i = len(tr.measures[mi]) - 1
                                last_ev = tr.measures[mi][last_i]
                                need = (tick + step) - cur_total
                                if len(last_ev) > 1 and model.effective_st(last_ev) == last_ev[1]:
                                    tr.measures[mi][last_i] = last_ev[:1] + (last_ev[1] + need,) + last_ev[2:]
                                else:
                                    tr.measures[mi].append((note, need, 0, 0))
                            model.insert_note_at(self.song, tr, mi, tick, note, gt, vel, tail_st)
                        applied += 1
                except (KeyError, ValueError, TypeError) as exc:
                    errors.append(str(exc))
            if edit_list:
                model.rebuild_extracted(tr)
                self._notify_mutated(f"RHYTHM TRK{ti + 1} m{mi + 1} ({applied})")
            return _ok(
                track=ti + 1,
                meas=mi + 1,
                applied=applied,
                errors=errors,
                added_note=add_note,
            )
        return _err(f"invalid rhythm_matrix op {op!r} (expected read|edit)")

    def rcm_table(
        self,
        op: str,
        kind: str,
        index: int | None = None,
        name: str = "",
        note: int = 36,
        gate: int = 1,
        hex_data: str = "",
    ) -> dict[str, Any]:
        action = str(op).strip().lower()
        tbl = str(kind).strip().lower()
        if tbl == "rhythm_assign":
            if action == "read":
                entries = [
                    {
                        "index": i + 1,
                        "name": a["name"].decode("cp932", errors="replace").rstrip("\x00 "),
                        "note": int(a["note_no"]),
                        "gate": int(a["gate_time"]),
                    }
                    for i, a in enumerate(self.song.rhythm_assigns)
                ]
                return _ok(kind=tbl, entries=entries)
            if action == "edit":
                if index is None:
                    return _err("index (1..128) is required")
                idx = int(index) - 1
                if not (0 <= idx < 128 and 0 <= int(note) <= 127 and 0 <= int(gate) <= 255):
                    return _err("rhythm_assign requires index=1..128, note=0..127, gate=0..255")
                self.undo_stack.push(self.song, f"edit rhythm_assign #{idx + 1}")
                while len(self.song.rhythm_assigns) <= idx:
                    self.song.rhythm_assigns.append({"name": b"", "note_no": 0, "gate_time": 0})
                self.song.rhythm_assigns[idx] = {
                    "name": str(name).encode("cp932", "replace")[:14],
                    "note_no": int(note),
                    "gate_time": int(gate),
                }
                self._notify_mutated(f"RHYTHM TBL #{idx + 1}", refresh_player=False)
                return _ok(kind=tbl, index=idx + 1, name=name, note=int(note), gate=int(gate))
            return _err(f"invalid op {op!r}")

        if tbl == "user_sysex":
            if action == "read":
                entries = [
                    {
                        "index": i,
                        "memo": memo.decode("cp932", errors="replace").rstrip("\x00 "),
                        "hex": " ".join(f"{b:02X}" for b in data),
                    }
                    for i, (memo, data) in enumerate(self.song.user_sysex)
                ]
                return _ok(kind=tbl, entries=entries)
            if action == "edit":
                if index is None:
                    return _err("index (0..7) is required")
                idx = int(index)
                if not 0 <= idx <= 7:
                    return _err("user_sysex index must be 0..7")
                try:
                    raw = bytes(int(tok, 16) for tok in str(hex_data).strip().split())
                except ValueError:
                    return _err(f"invalid hex_data: {hex_data!r}")
                self.undo_stack.push(self.song, f"edit user_sysex #{idx}")
                while len(self.song.user_sysex) <= idx:
                    self.song.user_sysex.append((b"", b""))
                self.song.user_sysex[idx] = (
                    str(name).encode("cp932", "replace")[:24],
                    raw[:24],
                )
                self._notify_mutated(f"USR-EXC #{idx}")
                return _ok(
                    kind=tbl,
                    index=idx,
                    memo=name,
                    hex=" ".join(f"{b:02X}" for b in raw[:24]),
                )
            return _err(f"invalid op {op!r}")

        return _err(f"invalid rcm_table kind {kind!r} (expected rhythm_assign|user_sysex)")

    # -- F. Playback, Audio & Theory (3) ----------------------------------
    def _player_status_dict(self) -> dict[str, Any]:
        tick = self.player.current_tick()
        lr = self.player.loop_range
        return {
            "state": self.player.state,
            "current_tick": round(tick, 2),
            "total_ticks": int(self.player.total_ticks),
            "current_meas": self._current_meas_1based(tick),
            "tempo": self.song.tempo,
            "loop_range": [lr[0] + 1, lr[1] + 1] if lr is not None else None,
            "metronome": bool(self.player.metronome),
            "gm_translate": bool(self.player.gm_translate),
            "song_kind": self.player.song_kind,
            "bend_override": self.player.bend_override,
            "backend_info": self.backend_info,
        }

    def player_transport(
        self,
        op: str,
        from_meas: int = 1,
        track: int | None = None,
        channel: int | None = None,
        note: int = 60,
        velocity: int = 100,
        duration_ms: int = 250,
        audio_track: int | None = None,
        clip_idx: int = 0,
    ) -> dict[str, Any]:
        action = str(op).strip().lower()
        if action == "status":
            return _ok(**self._player_status_dict())
        if action == "play":
            self._ensure_audio()
            tr = self.song.tracks[int(track) - 1] if (track and 1 <= int(track) <= len(self.song.tracks)) else None
            mi = max(0, int(from_meas) - 1)
            tick = 0 if mi == 0 else self._measure_start_tick(mi, tr)
            self.player.play(tick)
            return _ok(op="play", from_meas=mi + 1, from_tick=tick, **self._player_status_dict())
        if action == "pause":
            self.player.pause()
            return _ok(op="pause", **self._player_status_dict())
        if action == "resume":
            self.player.resume()
            return _ok(op="resume", **self._player_status_dict())
        if action == "stop":
            self.player.stop()
            return _ok(op="stop", **self._player_status_dict())
        if action == "audition_note":
            self._ensure_audio()
            if track is not None:
                _ti, tr = self._get_track(track)
                ch = tr.ch_no if tr.ch_no >= 0 else 0
            elif channel is not None:
                ch = max(0, min(15, int(channel) - 1))
            else:
                ch = 0
            n = max(0, min(127, int(note)))
            v = max(1, min(127, int(velocity)))
            dur = max(0.02, min(5.0, int(duration_ms) / 1000.0))
            self.player.play_note(ch, n, v, dur=dur)
            return _ok(op="audition_note", channel=ch + 1, note=n, velocity=v, duration_ms=int(dur * 1000))
        if action == "audition_audio":
            self._ensure_audio()
            if audio_track is None:
                return _err("audition_audio requires audio_track (1-based)")
            ai, _at = self._get_audio_track(audio_track)
            dur = max(0.05, min(30.0, int(duration_ms) / 1000.0))
            ok = self.player.audio_engine.audition_clip(ai, int(clip_idx), max_sec=dur)
            if not ok:
                return _err(f"could not audition audio track {ai + 1} clip {clip_idx}")
            return _ok(op="audition_audio", audio_track=ai + 1, clip_idx=int(clip_idx), duration_ms=int(dur * 1000))
        return _err(f"invalid player_transport op {op!r}")

    def player_config(
        self,
        loop_range: str | list | None = None,
        clear_loop: bool = False,
        metronome: bool | None = None,
        gm_translate: bool | None = None,
        bend_override: int | None = None,
        clear_bend_override: bool = False,
        port: str | None = None,
        list_ports: bool = False,
    ) -> dict[str, Any]:
        port_msg = None
        if clear_loop:
            self.player.set_loop(None, None)
        elif loop_range is not None:
            a, b = _parse_loop_range(loop_range)
            self.player.set_loop(a, b)
        if metronome is not None:
            self.player.metronome = bool(metronome)
        if gm_translate is not None:
            self.player.gm_translate = bool(gm_translate)
        if clear_bend_override:
            self.player.set_bend_override(None)
        elif bend_override is not None:
            val = int(bend_override)
            if not 1 <= val <= 24:
                return _err("bend_override must be 1..24")
            self.player.set_bend_override(val)
        if port is not None:
            self._audio_initialized = True
            with contextlib.redirect_stdout(sys.stderr):
                port_msg = self.player.switch_output(str(port))
            self.backend_info = port_msg
        ports = player_mod.list_output_ports() if (list_ports or port is not None) else []
        res = self._player_status_dict()
        if port_msg is not None:
            res["port_message"] = port_msg
        if list_ports or port is not None:
            res["available_ports"] = ports
        return _ok(**res)

    def theory_analyze(
        self,
        op: str,
        track: int | None = None,
        meas: int = 1,
        param: str | None = None,
        width: int = 32,
    ) -> dict[str, Any]:
        action = str(op).strip().lower()
        if action == "detect_key":
            det = theory.detect_song_key(self.song)
            if det is None:
                return _ok(
                    op="detect_key",
                    key=None,
                    score=None,
                    current_song_key=model.key_name(self.song.key),
                    note="need at least 3 melodic notes",
                )
            return _ok(
                op="detect_key",
                key=det[0],
                score=round(det[1], 4),
                current_song_key=model.key_name(self.song.key),
            )
        if action == "controller_lane":
            if track is None:
                return _err("controller_lane requires track (1-based)")
            ti, tr = self._get_track(track)
            mi, m = self._get_measure(tr, meas, ensure=False)
            params = lane.params_in_track(tr)
            if not params:
                return _ok(
                    op="controller_lane",
                    track=ti + 1,
                    meas=mi + 1,
                    available_params=[],
                    param=None,
                    points=[],
                )
            chosen = _parse_lane_param(param) if param else params[0]
            bend_range = lane.track_bend_range(self.song, tr, self.player.bend_override)
            mticks = model.measure_ticks(m) or model.nominal_measure_ticks(self.song)
            pts = lane.series(self.song, tr, mi, chosen, mticks, max(4, min(256, int(width))))
            return _ok(
                op="controller_lane",
                track=ti + 1,
                meas=mi + 1,
                available_params=[_format_lane_param(p) for p in params],
                param=_format_lane_param(chosen),
                label=lane.param_label(chosen, bend_range),
                bend_range=bend_range,
                points=pts,
            )
        return _err(f"invalid theory_analyze op {op!r} (expected detect_key|controller_lane)")

    # -- MCP Resources ----------------------------------------------------
    def resource_song_summary(self) -> str:
        return json.dumps(self.song_info(), ensure_ascii=False, indent=2)

    def resource_track_compact(self, track: int, start_meas: int, end_meas: int) -> str:
        return json.dumps(
            self.measure_read(track=track, start_meas=start_meas, end_meas=end_meas, format="compact"),
            ensure_ascii=False,
            indent=2,
        )

    def resource_player_status(self) -> str:
        return json.dumps(self.player_transport("status"), ensure_ascii=False, indent=2)

    def read_resource_uri(self, uri: str) -> dict[str, Any]:
        u = str(uri).strip()
        if u == "rcm98://song/summary":
            return _ok(text=self.resource_song_summary())
        if u == "rcm98://player/status":
            return _ok(text=self.resource_player_status())
        prefix = "rcm98://track/"
        if u.startswith(prefix) and "/compact/" in u:
            rest = u[len(prefix):]
            trk_s, rng_s = rest.split("/compact/", 1)
            a_s, b_s = rng_s.split("-", 1) if "-" in rng_s else (rng_s, rng_s)
            return _ok(text=self.resource_track_compact(int(trk_s), int(a_s), int(b_s)))
        return _err(f"unknown resource URI: {uri}")

    def _get_audio_track(self, audio_track: int) -> tuple[int, model.AudioTrack]:
        if not self.song.audio_tracks:
            raise ValueError("song has no audio tracks")
        ai = int(audio_track) - 1
        if not 0 <= ai < len(self.song.audio_tracks):
            raise ValueError(f"audio_track out of range (1..{len(self.song.audio_tracks)}): {audio_track}")
        return ai, self.song.audio_tracks[ai]

    def _audio_track_dict(self, ai: int, at: model.AudioTrack) -> dict[str, Any]:
        clips = []
        for ci, c in enumerate(at.clips):
            resolved = format_project.resolve_audio_path(c.path, self.song.source_path)
            clips.append({
                "clip_idx": ci,
                "path": c.path,
                "exists": bool(resolved and os.path.isfile(resolved)),
                "start_meas": int(c.start_meas) + 1,
                "start_tick": int(c.start_tick),
                "offset_ms": float(c.offset_ms),
                "trim_in_sec": float(c.trim_in_sec),
                "trim_out_sec": c.trim_out_sec,
                "fade_in_sec": float(c.fade_in_sec),
                "fade_out_sec": float(c.fade_out_sec),
                "gain_db": float(c.gain_db),
            })
        return {
            "audio_track": ai + 1,
            "name": at.name,
            "muted": bool(at.muted),
            "solo": bool(at.solo),
            "gain_db": float(at.gain_db),
            "pan": float(at.pan),
            "clips": clips,
        }

    def _audio_tracks_summary(self) -> list[dict[str, Any]]:
        return [self._audio_track_dict(ai, at) for ai, at in enumerate(self.song.audio_tracks)]

    def audio_track_op(
        self,
        op: str,
        audio_track: int | None = None,
        clip_idx: int | None = None,
        path: str | None = None,
        name: str | None = None,
        start_meas: int = 1,
        start_tick: int = 0,
        offset_ms: float | None = None,
        latency_ms: float | None = None,
        trim_in_sec: float | None = None,
        trim_out_sec: float | None = None,
        clear_trim_out: bool = False,
        fade_in_sec: float | None = None,
        fade_out_sec: float | None = None,
        gain_db: float | None = None,
        pan: float | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        mode: str = "auto",
        target_track: int | None = None,
        quantize: int = 16,
    ) -> dict[str, Any]:
        """Manage Audio Tracks (1-based) and clips (0-based) with full Undo support."""
        action = str(op).strip().lower()
        if action == "list":
            return _ok(
                audio_offset_ms=float(self.song.audio_offset_ms),
                audio_latency_ms=float(self.song.audio_latency_ms),
                audio_tracks=self._audio_tracks_summary(),
            )

        if action == "add":
            if not path:
                return _err("add requires path to an audio file")
            raw_path = os.path.expanduser(str(path).strip())
            resolved = format_project.resolve_audio_path(raw_path, self.song.source_path)
            if not resolved or not os.path.isfile(resolved):
                return _err(f"audio file not found: {path}")
            if int(start_meas) < 1:
                return _err("start_meas must be >= 1")
            if int(start_tick) < 0:
                return _err("start_tick must be >= 0")
            tr_name = str(name).strip() if name else os.path.splitext(os.path.basename(resolved))[0]
            gdb = 0.0 if gain_db is None else max(-60.0, min(12.0, float(gain_db)))
            pn = 0.0 if pan is None else max(-1.0, min(1.0, float(pan)))
            clip = model.AudioClip(
                path=resolved,
                start_meas=int(start_meas) - 1,
                start_tick=int(start_tick),
                offset_ms=0.0 if offset_ms is None else float(offset_ms),
                trim_in_sec=0.0 if trim_in_sec is None else max(0.0, float(trim_in_sec)),
                trim_out_sec=None if trim_out_sec is None else max(0.0, float(trim_out_sec)),
                fade_in_sec=0.0 if fade_in_sec is None else max(0.0, float(fade_in_sec)),
                fade_out_sec=0.0 if fade_out_sec is None else max(0.0, float(fade_out_sec)),
                gain_db=0.0,
            )
            at = model.AudioTrack(
                name=tr_name,
                muted=bool(muted) if muted is not None else False,
                solo=bool(solo) if solo is not None else False,
                gain_db=gdb,
                pan=pn,
                clips=[clip],
            )
            probe = format_project.probe_audio_file(resolved)
            self.undo_stack.push(self.song, f"add audio track {tr_name}")
            self.song.audio_tracks.append(at)
            ai = len(self.song.audio_tracks) - 1
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"AUD ADD A{ai + 1} {tr_name}", refresh_player=False)
            return _ok(
                op="add",
                track=self._audio_track_dict(ai, at),
                probe=probe,
            )

        if action == "import_dir":
            if not path:
                return _err("import_dir requires path to a directory")
            dpath = os.path.abspath(os.path.expanduser(str(path).strip()))
            if not os.path.isdir(dpath):
                return _err(f"directory not found: {path}")
            if int(start_meas) < 1:
                return _err("start_meas must be >= 1")
            if int(start_tick) < 0:
                return _err("start_tick must be >= 0")
            files = sorted(
                os.path.join(dpath, fn)
                for fn in os.listdir(dpath)
                if fn.lower().endswith(format_project.AUDIO_INPUT_EXTS)
                and os.path.isfile(os.path.join(dpath, fn))
            )
            if not files:
                return _err(f"no supported audio files found in {dpath}")
            gdb = 0.0 if gain_db is None else max(-60.0, min(12.0, float(gain_db)))
            off = 0.0 if offset_ms is None else float(offset_ms)
            self.undo_stack.push(self.song, f"import {len(files)} audio stems")
            added = []
            for fp in files:
                tr_name = os.path.splitext(os.path.basename(fp))[0]
                clip = model.AudioClip(
                    path=fp,
                    start_meas=int(start_meas) - 1,
                    start_tick=int(start_tick),
                    offset_ms=off,
                )
                at = model.AudioTrack(name=tr_name, gain_db=gdb, pan=0.0, clips=[clip])
                self.song.audio_tracks.append(at)
                added.append(self._audio_track_dict(len(self.song.audio_tracks) - 1, at))
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"AUD IMPORT {len(added)} stems", refresh_player=False)
            return _ok(op="import_dir", count=len(added), tracks=added)

        if action == "config":
            if audio_track is None:
                return _err("config requires audio_track (1-based)")
            ai, at = self._get_audio_track(audio_track)
            if gain_db is not None and not (-60.0 <= float(gain_db) <= 12.0):
                return _err("gain_db must be -60..+12")
            if pan is not None and not (-1.0 <= float(pan) <= 1.0):
                return _err("pan must be -1.0..+1.0")
            only_live_mix = name is None and any(
                v is not None for v in (muted, solo, gain_db, pan)
            )
            self.undo_stack.push(self.song, f"config A{ai + 1}")
            if name is not None:
                at.name = str(name)
            if muted is not None:
                at.muted = bool(muted)
            if solo is not None:
                at.solo = bool(solo)
            if gain_db is not None:
                at.gain_db = float(gain_db)
            if pan is not None:
                at.pan = float(pan)
            if only_live_mix and self.player.state == "playing":
                self.player.sync_mute_solo()
                self._notify_mutated(f"A{ai + 1} mix", refresh_player=False)
            else:
                self._notify_mutated(f"A{ai + 1} config", refresh_player=False)
            return _ok(op="config", track=self._audio_track_dict(ai, at))

        if action == "remove":
            if audio_track is None:
                return _err("remove requires audio_track (1-based)")
            ai, at = self._get_audio_track(audio_track)
            removed_name = at.name
            self.undo_stack.push(self.song, f"remove A{ai + 1}")
            del self.song.audio_tracks[ai]
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"AUD DEL A{ai + 1} {removed_name}", refresh_player=False)
            return _ok(op="remove", removed=ai + 1, name=removed_name,
                       audio_track_count=len(self.song.audio_tracks))

        if action == "clear":
            count = len(self.song.audio_tracks)
            self.undo_stack.push(self.song, "clear audio tracks")
            self.song.audio_tracks.clear()
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"AUD CLEAR ({count})", refresh_player=False)
            return _ok(op="clear", cleared=count)

        if action == "set_offset":
            if offset_ms is None and latency_ms is None:
                return _err("set_offset requires offset_ms and/or latency_ms")
            if latency_ms is not None and not (-500.0 <= float(latency_ms) <= 500.0):
                return _err("latency_ms must be -500..+500")
            self.undo_stack.push(self.song, "set audio offset")
            if offset_ms is not None:
                self.song.audio_offset_ms = float(offset_ms)
            if latency_ms is not None:
                self.song.audio_latency_ms = float(latency_ms)
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"AUD OFF {self.song.audio_offset_ms:.1f}ms", refresh_player=False)
            return _ok(
                op="set_offset",
                audio_offset_ms=float(self.song.audio_offset_ms),
                audio_latency_ms=float(self.song.audio_latency_ms),
            )

        if action == "clip_add":
            if audio_track is None:
                return _err("clip_add requires audio_track (1-based)")
            if not path:
                return _err("clip_add requires path to an audio file")
            ai, at = self._get_audio_track(audio_track)
            resolved = format_project.resolve_audio_path(str(path), self.song.source_path)
            if not resolved or not os.path.isfile(resolved):
                return _err(f"audio file not found: {path}")
            if int(start_meas) < 1:
                return _err("start_meas must be >= 1")
            if int(start_tick) < 0:
                return _err("start_tick must be >= 0")
            gdb = 0.0 if gain_db is None else max(-60.0, min(12.0, float(gain_db)))
            clip = model.AudioClip(
                path=resolved,
                start_meas=int(start_meas) - 1,
                start_tick=int(start_tick),
                offset_ms=0.0 if offset_ms is None else float(offset_ms),
                trim_in_sec=0.0 if trim_in_sec is None else max(0.0, float(trim_in_sec)),
                trim_out_sec=None if trim_out_sec is None else max(0.0, float(trim_out_sec)),
                fade_in_sec=0.0 if fade_in_sec is None else max(0.0, float(fade_in_sec)),
                fade_out_sec=0.0 if fade_out_sec is None else max(0.0, float(fade_out_sec)),
                gain_db=gdb,
            )
            self.undo_stack.push(self.song, f"add clip A{ai + 1}")
            at.clips.append(clip)
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"A{ai + 1} CLIP+", refresh_player=False)
            return _ok(op="clip_add", clip_idx=len(at.clips) - 1, track=self._audio_track_dict(ai, at))

        if action == "clip_edit":
            if audio_track is None or clip_idx is None:
                return _err("clip_edit requires audio_track (1-based) and clip_idx (0-based)")
            ai, at = self._get_audio_track(audio_track)
            ci = int(clip_idx)
            if not 0 <= ci < len(at.clips):
                return _err(f"clip_idx out of range (0..{len(at.clips) - 1}): {clip_idx}")
            c = at.clips[ci]
            if gain_db is not None and not (-60.0 <= float(gain_db) <= 12.0):
                return _err("gain_db must be -60..+12")
            if int(start_meas) < 1:
                return _err("start_meas must be >= 1")
            if int(start_tick) < 0:
                return _err("start_tick must be >= 0")
            self.undo_stack.push(self.song, f"edit clip A{ai + 1}[{ci}]")
            if path is not None:
                c.path = format_project.resolve_audio_path(str(path), self.song.source_path)
            c.start_meas = int(start_meas) - 1
            c.start_tick = int(start_tick)
            if offset_ms is not None:
                c.offset_ms = float(offset_ms)
            if trim_in_sec is not None:
                c.trim_in_sec = max(0.0, float(trim_in_sec))
            if clear_trim_out:
                c.trim_out_sec = None
            elif trim_out_sec is not None:
                val = float(trim_out_sec)
                c.trim_out_sec = None if val < 0 else val
            if fade_in_sec is not None:
                c.fade_in_sec = max(0.0, float(fade_in_sec))
            if fade_out_sec is not None:
                c.fade_out_sec = max(0.0, float(fade_out_sec))
            if gain_db is not None:
                c.gain_db = float(gain_db)
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"A{ai + 1} CLIP[{ci}]", refresh_player=False)
            return _ok(op="clip_edit", clip_idx=ci, track=self._audio_track_dict(ai, at))

        if action == "clip_remove":
            if audio_track is None or clip_idx is None:
                return _err("clip_remove requires audio_track (1-based) and clip_idx (0-based)")
            ai, at = self._get_audio_track(audio_track)
            ci = int(clip_idx)
            if not 0 <= ci < len(at.clips):
                return _err(f"clip_idx out of range (0..{len(at.clips) - 1}): {clip_idx}")
            self.undo_stack.push(self.song, f"remove clip A{ai + 1}[{ci}]")
            del at.clips[ci]
            self.player.audio_engine.mark_dirty()
            self._notify_mutated(f"A{ai + 1} CLIP- [{ci}]", refresh_player=False)
            return _ok(op="clip_remove", removed_clip_idx=ci, track=self._audio_track_dict(ai, at))

        if action == "to_midi":
            if audio_track is None:
                return _err("to_midi requires audio_track (1-based)")
            ai, _at = self._get_audio_track(audio_track)
            tgt_idx = None
            if target_track is not None:
                tgt_idx, _tr = self._get_track(target_track)
            ci = 0 if clip_idx is None else int(clip_idx)
            try:
                res = audio_to_midi.transcribe_audio_track(
                    self.song,
                    ai,
                    clip_idx=ci,
                    mode=str(mode or "auto"),
                    target_track_idx=tgt_idx,
                    quantize=int(quantize),
                    cache=self.player.audio_engine.cache,
                    apply_to_song=False,
                )
            except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                return _err(f"to_midi failed: {exc}")
            self.undo_stack.push(self.song, f"audio->midi A{ai + 1}")
            audio_to_midi.apply_transcription_result(self.song, res)
            self._notify_mutated(
                f"A2M [{res['backend']}] A{ai + 1}->TRK{res['target_track']} ({res['notes']}n)"
            )
            out = {k: v for k, v in res.items() if k != "measures"}
            return _ok(op="to_midi", **out)

        if action == "import_midi":
            if not path:
                return _err("import_midi requires path to a .mid file")
            tgt_idx = None
            if target_track is not None:
                tgt_idx, _tr = self._get_track(target_track)
            self.undo_stack.push(self.song, "import midi tracks")
            try:
                res = audio_to_midi.import_midi_tracks(
                    self.song, str(path), target_track_idx=tgt_idx
                )
            except (ValueError, FileNotFoundError, RuntimeError, OSError, model.RcmError) as exc:
                self.undo_stack.undo(self.song)
                return _err(f"import_midi failed: {exc}")
            self._notify_mutated(f"IMP-MID {res['count']}trk ({res['notes_total']}n)")
            return _ok(op="import_midi", **res)

        return _err(
            f"invalid audio_track_op {op!r} "
            "(expected list|add|import_dir|config|remove|clear|set_offset|"
            "clip_add|clip_edit|clip_remove|to_midi|import_midi)"
        )

    def audio_render(
        self,
        path: str,
        soundfont: str | None = None,
        sample_rate: int = 44100,
        gain: float = 0.6,
        normalize: bool = False,
        stems: bool = False,
        format: str = "wav",
        tail_sec: float = 2.0,
        overwrite: bool = False,
        include_audio: bool = True,
    ) -> dict[str, Any]:
        """Render song (MIDI + Audio Tracks, or per-track stems) offline."""
        try:
            common = dict(
                soundfont=soundfont,
                sample_rate=sample_rate,
                gain=gain,
                gm_translate=bool(self.player.gm_translate),
                program_overrides=dict(self.player.program_overrides),
                bend_override=self.player.bend_override,
                normalize=bool(normalize),
                tail_sec=float(tail_sec),
                overwrite=bool(overwrite),
                include_audio=bool(include_audio),
            )
            if stems:
                res = render_mod.render_stems(self.song, path, fmt=format, **common)
            else:
                res = render_mod.render_audio(self.song, path, **common)
        except (ValueError, FileExistsError, RuntimeError, OSError) as exc:
            return _err(f"render failed: {exc}")
        return _ok(**res)

    # -- Unified dispatcher (used by IPC server & tests) ------------------
    _METHODS = frozenset({
        "song_new", "song_load", "song_save", "song_info", "song_config", "song_history",
        "track_config", "track_op",
        "measure_read", "measure_write_notes", "measure_op",
        "event_insert", "event_edit", "event_delete", "transform",
        "rhythm_matrix", "rcm_table",
        "player_transport", "player_config", "theory_analyze",
        "audio_track_op", "audio_render",
    })

    def dispatch(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(params or {})
        try:
            if method == "__resource__":
                return self.read_resource_uri(args.get("uri", ""))
            if method not in self._METHODS:
                return _err(f"unknown method: {method}")
            fn = getattr(self, method)
            return fn(**args)
        except Exception as exc:
            return _err(f"{type(exc).__name__}: {exc}")

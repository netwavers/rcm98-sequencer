"""curses TUI: track screen + edit screen (piano roll + numeric list).

Key assignments follow DESIGN.md §4.1 (XF style):
  F1 PLAY / F2 POINT PLAY / F3 RESUME / F4 PAUSE / F5 STOP
  edit screen: M major play, P point play, N note play
  Ctrl+N / Ctrl+B (and PageUp/PageDown): measure -/+
  Tab / Shift-Tab / [ ]: track switch, Esc: back, Q / F10: quit

Phase 2 adds editing: on the edit screen a field cursor (Left/Right)
selects NOTE/ST/GT/VEL, digits type a value (Enter commits, Esc
cancels, arrows commit then move), +/- adjust by 1, A-G/# enter note
names while the NOTE field is active, Enter on an empty buffer inserts
a note and Delete/Backspace/X deletes the event.  On the track screen
C/K/S/E edit the track's CH / KEY shift / ST+ / memo, T toggles mute
and W exports the song as SMF.
"""

from __future__ import annotations

import copy
import curses
import os
import threading
import time
from collections import deque

from . import (ai_assist, audio_analysis, audio_to_midi, controller as ctrl_mod, format_ctrl,
               format_project, format_rcp,
               format_rcp_export, format_smf, format_smf_export,
               ipc as ipc_mod, lane, mixer as mixer_mod, model, mt32gm,
               player as player_mod, render as render_mod, rhythm,
               synth_plugin as synth_plugin_mod, theory)
from .instnames import GM_CATEGORIES, GM_DRUM_NAMES, GM_NAMES, GS_DRUM_KIT_NAMES, MT32_NAMES, drum_kit_name
from .model import MEAS_END, TRACK_END, key_name, note_name
from .player import Player

HELP_TRACK = ("F1-5:PLAY Enter:EDIT F:MIX A:AUD SPC:SOLO D:TRK H:CONF L:LOAD "
              "?:HELP")
HELP_MIXER = ("LR:FLD +-:ADJ </>:BIG 0-9:NUM T:MUTE SPC:SOLO R:RST PgU/D:PG "
              "Esc:BACK")
HELP_EDIT = ("Enter:NOTE SPC:CHORD .:REST /:STEP T:XFORM I:INS "
             "::M-OP J:JMP ?:HELP Esc")
HELP_MATRIX = ("ARROWS:CELL SPC:HIT 1-3:VEL A:ADD-DRM R:ROLL J:JMP "
               "::M-OP ?:HELP Esc")
HELP_AUDIO = ("LR:FLD +/-:ADJ Enter:EDIT A:CLIP+ C:MIDI X:DEL N:AUD "
              "[ ]:ZM Z:WIDE Esc")
HELP_CTRL = ("1-5/Tab:TAB +-:±1 </>:±10 Enter:EDIT/PRG N:AUD W:SAVE F6:AS B:BAKE "
             "Esc:BACK")

AUDIO_CLIP_FIELDS = (
    "start_meas", "start_tick", "offset_ms",
    "trim_in_sec", "trim_out_sec", "gain_db",
    "fade_in_sec", "fade_out_sec",
)
AUDIO_ZOOM_STEPS = (1, 2, 4, 8, 16)

HELP_LINES = [
    ("GLOBAL / PLAYBACK", True),
    ("  F1 / F2 / F3 / F4 / F5   PLAY / POINT PLAY / RESUME / PAUSE / STOP", False),
    ("  Ctrl+L / Ctrl+K          Loop measure range / Metronome click ON/OFF", False),
    ("  G                        Toggle GM-MAP / GS-MAP (outside NOTE field)", False),
    ("  U / Ctrl+R               Undo / Redo", False),
    ("  Ctrl+E                   AI Assist (Accomp/Reharm/Continue/Prompt)", False),
    ("  ?                        Toggle this key reference (Help)", False),
    ("  Q / F10                  Quit (confirms if unsaved changes exist)", False),
    ("", False),
    ("TRACK SCREEN", True),
    ("  Up / Down / Enter        Select track / Open edit screen", False),
    ("  M / P                    Play from start / Point play", False),
    ("  T / Space                Toggle MUTE / SOLO (live while playing)", False),
    ("  C / K / S / E / O        Edit CH / KEY+ / ST+ / MEMO / PRG list (ovr)", False),
    ("  B                        Bend range override (AUTO / 1-24, e.g. 2 or 12)", False),
    ("  D                        Track ops: y/p/c/s/m/k/q + x:COMP 2-take", False),
    ("  V / [ / ]                Toggle chord lane / Scroll chord bars prev/next", False),
    ("  H                        Song CONF (Title/Tempo/Beat/Key/AutoKey/8:SEC)", False),
    ("  N / L                    New blank song / File manager LOAD (.rcp/.g36/.mid)", False),
    ("  W / F6                   Quick SMF export / File manager SAVE AS", False),
    ("  F7 / F8 / F9             MIDI port (s:Synth) / RCM tables / Synth picker", False),
    ("", False),
    ("EDIT SCREEN (LIST / PIANO ROLL / CONTROLLER LANE)", True),
    ("  Up / Down / Left / Right Move event / Move field (NOTE/ST/GT/VEL)", False),
    ("  A-G / # / 0-9 (on NOTE)  Enter pitch / Sharp / Set octave immediately", False),
    ("  0-9 + Enter / Esc        Enter numeric value / Cancel input buffer", False),
    ("  + / - / < / >            Adjust +/-1 / Adjust +/-10 (+/-12 on NOTE)", False),
    ("  Enter / Space / .        Insert note / Chord (ST=0) / Rest", False),
    ("  / / Ctrl+A               Note-length preset / Auto-audition ON/OFF", False),
    ("  I                        Insert special event (PRG/CC/PIT/TMP/Loop...)", False),
    ("  O                        Instrument list picker (edit/insert PROGRAM)", False),
    ("  Del / BS / X             Delete event (or selection), keeping timing", False),
    ("  F6 / F7 / F8 / F9        Range select / Cut / Copy / Paste", False),
    ("  Ctrl+D                   Duplicate current event", False),
    ("  T                        Transform: Transpose/Vel+/-/Ramp/Gate%/Quant", False),
    ("  : / J                    Measure ops (Ins/Del/Clr/Cpy/Pst/Same) / Jump", False),
    ("  Ctrl+N / Ctrl+B / PgDn/U Next / Previous measure", False),
    ("  Tab / Shift+Tab / ] / [  Next / Previous track", False),
    ("  R / V / Z / N / Esc      Rhythm map / Lane / Wide / Audition / Back", False),
    ("", False),
    ("RHYTHM MATRIX MODE", True),
    ("  Up / Down / Left / Right Move cell cursor (instrument x 16th step)", False),
    ("  Space / Enter            Toggle hit ON/OFF (revives silent cell)", False),
    ("  + / - / 1 / 2 / 3        Velocity tier: 1=weak(40) 2=mid(80) 3=hi(110)", False),
    ("  Del / X / A              Delete hit / Add drum instrument row (0-127)", False),
    ("  R / J / : / Esc          Piano roll / Jump measure / Measure ops / Back", False),
    ("", False),
    ("AUDIO TRACKS (A1, A2...)", True),
    ("  X (Track screen)         A/B preview cycle: Audio / MIDI / Both / Off", False),
    ("  A (Track screen)         Add audio / Import dir / Off / Latency / Fit BPM", False),
    ("  T / Space / E / K / O    MUTE / SOLO / Name / Gain(dB) / Pan (on A-row)", False),
    ("  S / + / - / D            Clip offset(ms) / Gain +/-1dB / Delete or clip+", False),
    ("  Enter (Audio Edit)       Waveform view + numeric clip editor", False),
    ("  LR / UD / +/- / </>      Select field / clip / Adjust small or big step", False),
    ("  Enter / N / A / X / G    Edit / Audition / Clip+ / Del / Gain Auto", False),
    ("  C (Audio / D->m)         Audio->MIDI (Auto/BasicPitch/Mono/Drums/ImpMid)", False),
    ("  D->g / D->x              Stem gain auto (Suno patch) / 2-take comp", False),
    ("  [ ] / PgUp/Dn / Z / Esc  Zoom measures / Scroll window / Wide / Back", False),
    ("", False),
    ("MIXER SCREEN (F / Tab from Track screen)", True),
    ("  Up / Down / PgUp / PgDn  Select channel (MIDI/Audio/MASTER) / Page", False),
    ("  Left / Right             Select field (VOL/PAN/LOW/MID/HI/REV/CHO)", False),
    ("  + / - / < / >            Small / Big step (live while playing)", False),
    ("  0-9 / . / Enter          Direct numeric input (PAN: L25/R50/C/-1..1)", False),
    ("  T / Space / r / R        MUTE / SOLO / Reset field / Reset channel", False),
    ("  F1-F5 / U / Ctrl+R / Esc Transport / Undo / Redo / Back to Track", False),
    ("", False),
    ("GSD / CM6 CONTROL EDITOR (F8 -> 3:GSD / 4:CM6)", True),
    ("  1-5 / Tab                Switch tab (PARTS/DETAIL/SYS/DRUM or MEM/PCM)", False),
    ("  Arrows / [ / ]           Move cursor / Switch part or drum map", False),
    ("  + / - / < / >            Adjust value +/-1 / +/-10 (live DT1 on ext MIDI)", False),
    ("  Enter                    Instrument Picker (PRG/TIMBRE) or edit value/text", False),
    ("  N / Space                Audition selected part with current params", False),
    ("  W / F6 / L / I           Save / Save As / Load .gsd/.cm6 / Init factory", False),
    ("  B                        Bake to Track (minimal DT1 SysEx + PC/CC, detach)", False),
    ("  U / Ctrl+R / Esc         Undo / Redo / Back to Track screen", False),
]

_PITCH_CLASS = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_NOTE_INPUT_KEYS = {ord(c) for c in "abcdefgABCDEFG"} | {ord("#")}


def _field_value(ev, field):
    """Current value of an editable field of an event (display/commit)."""
    if field == "note":
        return ev[0]
    if field == "st":
        return ev[1] if len(ev) > 1 else 0
    if field == "gt":
        if ev[0] == model.PITCH and len(ev) > 3:
            return (ev[2] | (ev[3] << 7))  # full 14-bit bend value
        return ev[2] if len(ev) > 2 else 0
    if field == "vel":
        return ev[3] if len(ev) > 3 else 0
    return 0


try:
    from wcwidth import wcwidth as _wcwidth  # type: ignore
except ImportError:  # pragma: no cover
    def _wcwidth(ch):
        return 1


def _clip_cols(text, max_cols):
    """Clip `text` to at most `max_cols` terminal display columns."""
    if max_cols <= 0:
        return ""
    out = []
    used = 0
    for ch in text:
        w = _wcwidth(ch)
        if w < 0:
            continue
        if used + w > max_cols:
            break
        out.append(ch)
        used += w
    return "".join(out)


def _pad_cols(text, width):
    """Clip and right-pad `text` to exactly `width` display columns."""
    clipped = _clip_cols(text, width)
    used = sum(max(0, _wcwidth(ch)) for ch in clipped)
    return clipped + " " * max(0, width - used)


def _put(win, y, x, text, attr=0, rows=24, cols=80):
    if y < 0 or y >= rows or x >= cols:
        return
    if x < 0:
        # Drop leading columns cleanly (respecting wide glyphs).
        drop = -x
        skipped = 0
        idx = 0
        while idx < len(text) and skipped < drop:
            w = max(0, _wcwidth(text[idx]))
            skipped += w
            idx += 1
        text = text[idx:]
        x = 0
    text = _clip_cols(text, max(0, cols - x))
    if not text:
        return
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def _key_shift_display(track, song):
    ks = track.key_shift
    if ks & 0x80:
        return 0
    return song.play_bias + ks - (0x80 if ks >= 0x40 else 0)


def _event_label(event, key_sig=None):
    cmd = event[0]
    if cmd < 0x80:
        return theory.pitch_label(cmd, key_sig) if key_sig else note_name(cmd)
    return "[" + model.EVENT_NAMES.get(cmd, f"{cmd:02X}") + "]"


class App:
    def __init__(self, stdscr, song, backend, backend_info, gm_translate=False,
                 ipc_socket=None, synth_manager=None):
        self.win = stdscr
        self.song = song
        self.player = Player(song, backend, gm_translate=gm_translate, synth_manager=synth_manager)
        self.backend_info = backend_info
        self._ipc = None
        self._controller = None
        self.screen = "track"          # track | edit
        self.song_is_mt32 = bool(song.ctrl_sysex.get("CM6"))
        self._input = None             # {"kind": str, "buf": str, ...}
        self._menu = None              # 1-key submenu: conf|meas_op|ins_evt|confirm_*
        self.dirty = False             # unsaved edits exist (Phase 2)
        self.undo_stack = model.UndoStack()
        self.event_clip = []           # event-range clipboard (Phase 5d)
        self.meas_clip = None          # measure clipboard (Phase 5b)
        self.track_clip = None         # track clipboard (Phase 6)
        self.sel_anchor = None         # range-selection anchor index (Phase 5d)
        self.step_preset = None        # None=inherit, else (label, st, gt)
        self.auto_audition = False     # Phase 6: play note on step entry
        self.extra_drum_notes = set()  # Phase 7: user-added drum rows
        self._port_choices = []        # Phase 7: MIDI port menu cache
        self.show_help = False         # Key reference overlay (? key)
        self.help_scroll = 0
        self._fb = None                # File browser state (LOAD / SAVE AS)
        self._inst_picker = None       # Instrument picker overlay (GM/MT-32)
        self._synth_picker = None      # Synth plugin picker overlay (F9 / F7->s)
        self._ctrl = None              # GSD/CM6 control-file editor state
        self._ai_busy = False          # Background AI generation flag
        self._ai_gen = 0               # Generation token for cancellation
        self._ai_cancel = None         # threading.Event for active subprocess
        self._ai_started = 0.0         # Wall-clock start of current job
        self._ai_label = ""            # Description of current job
        self._ai_chars = 0             # Streamed response bytes received
        self._ai_last_sec = -1         # Throttle elapsed-time status updates
        self._ai_result = None         # (gen, mode, target_idx, revision | error)
        self._ai_preview = None        # {"revision": AiRevision, "mode": str, "target_idx": int}
        self._render_busy = False      # Background audio render flag
        self._render_result = None     # ("ok", dict) | ("err", str)
        self._a2m_busy = False         # Background Audio->MIDI flag
        self._a2m_result = None        # ("ok", dict) | ("err", str)
        self._fit_busy = False         # Background tempo/offset fit flag
        self._fit_result = None        # ("ok", dict) | ("err", str)
        self._fit_pending = None       # Pending fit result awaiting confirmation
        self.ab_preview = model.AbPreview()
        self.show_chords = False       # Phase 6: per-bar chord lane toggle
        self.chord_view_meas = 0       # First bar shown when stopped (0-based)
        self._chord_rev = 0            # Invalidated on song mutation
        self._chord_cache = None       # (rev, key, [chord_label, ...])
        self.rhythm_override = None    # None=auto (drum CH), else bool
        self.cell_note = None          # rhythm matrix cursor: instrument
        self.cell_step = 0             # rhythm matrix cursor: step
        self.lane_param = None         # controller lane: (kind, cc) or None
        self.wide = False              # wide view: graphics get the height
        self._cols = 80                # last drawn width (key handling)
        self.field = "note"            # edit-screen field cursor
        self.edit_buf = ""             # pending digit input (edit screen)
        self.track_idx = 0
        self.measure_idx = 0
        self.event_idx = 0
        self.on_audio_track = False    # Phase A3: cursor on A1.. row
        self.audio_track_idx = 0
        self.audio_clip_idx = 0
        self.audio_field = "start_meas"
        self.audio_view_meas = 0
        self.audio_zoom_meas = 4
        self._audio_dur_cache = {}     # {resolved_path: float | None}
        self.mixer_row = 0             # MIDI 0..N-1 | Audio N..N+M-1 | Master N+M
        self.mixer_field = "vol"       # vol | pan | low | mid | hi | rev | cho
        self.mixer_page = 0
        self._mixer_status_until = 0.0
        self._pending = deque()
        self.status = backend_info
        if song.warnings:
            self.status = (f"{backend_info} | WARN: {song.warnings[0]}"
                           + (f" (+{len(song.warnings) - 1})"
                              if len(song.warnings) > 1 else ""))
        if ipc_socket:
            try:
                self._ipc = ipc_mod.IpcServer(ipc_socket)
                self._controller = ctrl_mod.SessionController.attach_app(self)
                self.status = f"{self.status} | MCP-IPC: {self._ipc.socket_path}"
            except OSError as exc:
                self.status = f"{self.status} | MCP-IPC ERR: {exc}"
        self.running = True
        try:
            # Too short an ESC delay makes arrow-key escape sequences be
            # misread as a bare Esc; 150 ms is a workable compromise.
            curses.set_escdelay(150)
        except Exception:
            pass
        if curses.has_colors():
            try:
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_CYAN, -1)
                curses.init_pair(2, curses.COLOR_GREEN, -1)
                curses.init_pair(3, curses.COLOR_YELLOW, -1)
                curses.init_pair(4, curses.COLOR_RED, -1)
            except curses.error:
                pass

    # ------------------------------------------------------------------
    @property
    def track(self):
        if not self.song.tracks:
            return None
        return self.song.tracks[min(self.track_idx, len(self.song.tracks) - 1)]

    def run(self):
        self.win.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.win.timeout(50)
        try:
            while self.running:
                self._poll_ipc()
                self._follow_playback()
                self._poll_ai_result()
                self._poll_render_result()
                self._poll_a2m_result()
                self._poll_fit_result()
                self._draw()
                key = self._read_key()
                if key != -1:
                    self._handle_key(key)
        finally:
            if self._ipc is not None:
                self._ipc.close()
                self._ipc = None
            self.player.close()

    def _poll_ipc(self):
        if self._ipc is None or self._controller is None:
            return
        self._ipc.poll(self._controller.dispatch)

    def _poll_render_result(self):
        if self._render_result is None:
            return
        status_kind, payload = self._render_result
        self._render_result = None
        self._render_busy = False
        if status_kind == "ok":
            self.status = (
                f"RENDERED {payload['format'].upper()}: "
                f"{os.path.basename(payload['path'])} "
                f"({payload['duration_sec']:.1f}s, {payload['bytes'] // 1024}KB)"
            )
        else:
            self.status = f"RENDER FAILED: {payload}"

    @staticmethod
    def _format_quality_short(q: dict | None) -> str:
        if not q:
            return ""
        parts = [f"{q.get('note_count', 0)}n"]
        oos = q.get("out_of_scale_ratio")
        if oos is not None:
            parts.append(f"OOS:{oos * 100.0:.1f}%")
        dk = q.get("detected_key")
        ks = q.get("key_score")
        if dk:
            parts.append(f"Key:{dk}({ks:.2f})" if ks is not None else f"Key:{dk}")
        sc = q.get("split_candidate_count")
        if sc:
            parts.append(f"Spl:{sc}")
        return " ".join(parts)

    def _poll_a2m_result(self):
        if self._a2m_result is None:
            return
        status_kind, payload = self._a2m_result
        self._a2m_result = None
        self._a2m_busy = False
        if status_kind == "ok":
            self._push_undo(f"audio->midi A{payload['audio_track']}")
            audio_to_midi.apply_transcription_result(self.song, payload)
            self.player.refresh()
            self.dirty = True
            q_txt = self._format_quality_short(payload.get("quality"))
            q_suf = f" | {q_txt}" if q_txt else ""
            self.status = (
                f"A2M [{payload['backend']}] -> TRK{payload['target_track']} "
                f"(CH{payload['midi_ch']}){q_suf}"
            )
        else:
            self.status = f"A2M FAILED: {payload}"

    def _poll_fit_result(self):
        if self._fit_result is None:
            return
        status_kind, payload = self._fit_result
        self._fit_result = None
        self._fit_busy = False
        if status_kind == "ok":
            self._fit_pending = payload
            self._open_menu("confirm_fit_tempo")
        else:
            self.status = f"FIT TEMPO FAILED: {payload}"

    def _start_fit_tempo_job(self, audio_idx: int | None = None, clip_idx: int = 0):
        if self._fit_busy:
            self.status = "FIT TEMPO already running..."
            return
        if not self.song.audio_tracks:
            self.status = "FIT TEMPO: add an audio track first"
            return
        song_snap = copy.deepcopy(self.song)
        cache = self.player.audio_engine.cache
        label = f"A{audio_idx + 1}" if audio_idx is not None else "mix"
        self._fit_busy = True
        self.status = f"FIT TEMPO analyzing {label}..."

        def _worker():
            try:
                res = audio_analysis.fit_song_tempo(
                    song_snap,
                    audio_track_idx=audio_idx,
                    clip_idx=clip_idx,
                    cache=cache,
                )
                self._fit_result = ("ok", res)
            except Exception as exc:
                self._fit_result = ("err", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _cycle_ab_preview(self):
        if not self.song.audio_tracks:
            self.status = "A/B PREVIEW: add an audio track first"
            return
        if self.on_audio_track:
            ai, _at = self._cur_audio_track()
            ai_arg, mi_arg = ai, None
        else:
            ai_arg, mi_arg = None, self.track_idx
        nxt_map = {"off": "audio", "audio": "midi", "midi": "both", "both": "restore"}
        target_mode = nxt_map.get(self.ab_preview.mode, "audio")
        try:
            st = self.ab_preview.apply(
                self.song, target_mode, audio_idx=ai_arg, midi_idx=mi_arg
            )
        except ValueError as exc:
            self.status = f"A/B: {exc}"
            return
        if self.player.state == "playing":
            self.player.sync_mute_solo()
        if not st["active"]:
            self.status = "A/B PREVIEW: OFF (MUTE/SOLO restored)"
        else:
            a_lbl = f"A{st['audio_track']}" if st["audio_track"] else "-"
            m_lbl = f"TRK{st['track']}" if st["track"] else "-"
            self.status = f"A/B PREVIEW [{st['mode'].upper()}]: {a_lbl} vs {m_lbl} (X:next)"

    def _start_a2m_job(self, audio_idx: int, clip_idx: int = 0, mode: str = "auto"):
        if self._a2m_busy:
            self.status = "A2M already running..."
            return
        if not (0 <= audio_idx < len(self.song.audio_tracks)):
            return
        at = self.song.audio_tracks[audio_idx]
        song_snap = copy.deepcopy(self.song)
        cache = self.player.audio_engine.cache
        backend = audio_to_midi.resolve_backend(mode, at.name)
        self._a2m_busy = True
        self.status = f"A2M [{backend}] transcribing A{audio_idx + 1} ({at.name})..."

        def _worker():
            try:
                res = audio_to_midi.transcribe_audio_track(
                    song_snap,
                    audio_idx,
                    clip_idx=clip_idx,
                    mode=mode,
                    cache=cache,
                    apply_to_song=False,
                )
                self._a2m_result = ("ok", res)
            except Exception as exc:
                self._a2m_result = ("err", str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    _RAW_ARROWS = {
        (ord("["), ord("A")): curses.KEY_UP,
        (ord("["), ord("B")): curses.KEY_DOWN,
        (ord("["), ord("C")): curses.KEY_RIGHT,
        (ord("["), ord("D")): curses.KEY_LEFT,
        (ord("O"), ord("A")): curses.KEY_UP,
        (ord("O"), ord("B")): curses.KEY_DOWN,
        (ord("O"), ord("C")): curses.KEY_RIGHT,
        (ord("O"), ord("D")): curses.KEY_LEFT,
    }

    def _read_key(self):
        """Read one key via get_wch() so UTF-8 / IME characters arrive intact.

        Returns:
          - int: special keys (KEY_UP, etc.), ASCII/control codes (0..127), or -1 on timeout
          - str: single non-ASCII printable character (e.g. Japanese)
        """
        if self._pending:
            return self._pending.popleft()
        try:
            raw = self.win.get_wch()
        except curses.error:
            return -1
        if isinstance(raw, str):
            if len(raw) == 1 and ord(raw) < 128:
                key = ord(raw)
            else:
                return raw
        else:
            key = raw
        if key != 27:
            return key
        self.win.timeout(30)
        seq = []
        while len(seq) < 2:
            try:
                r = self.win.get_wch()
            except curses.error:
                break
            k = ord(r) if isinstance(r, str) and len(r) == 1 else r
            if isinstance(k, int):
                seq.append(k)
            else:
                self._pending.append(k)
                break
        self.win.timeout(50)
        if not seq:
            return 27
        mapped = self._RAW_ARROWS.get(tuple(seq))
        if mapped is not None:
            return mapped
        self._pending.extend(seq)
        return 27

    # ------------------------------------------------------------------
    def _follow_playback(self):
        if self.player.state != "playing":
            return
        if self.screen == "audio_edit":
            exp = self.player.expanded
            music_tick = self.player.current_tick() - exp.start_time
            offsets = exp.measure_offsets
            if offsets:
                idx = 0
                for i, off in enumerate(offsets):
                    if off <= music_tick:
                        idx = i
                    else:
                        break
                if idx < self.audio_view_meas or idx >= self.audio_view_meas + self.audio_zoom_meas:
                    self.audio_view_meas = (idx // self.audio_zoom_meas) * self.audio_zoom_meas
            return
        if self.screen != "edit":
            return
        if self.edit_buf:
            return  # don't yank the cursor out of a pending edit
        exp = self.player.expanded
        music_tick = self.player.current_tick() - exp.start_time
        offsets = exp.measure_offsets
        idx = 0
        for i, off in enumerate(offsets):
            if off <= music_tick:
                idx = i
            else:
                break
        track = self.track
        if track is None or idx >= len(track.measures):
            self.measure_idx = idx
            return
        # The event cursor tracks the play position too: the last event
        # of the displayed track that starts at or before it.
        pos_in_meas = music_tick - offsets[idx]
        ev_idx = 0
        pos = 0
        for i, ev in enumerate(track.measures[idx]):
            if pos > pos_in_meas:
                break
            ev_idx = i
            pos += model.effective_st(ev)
        if idx != self.measure_idx or ev_idx != self.event_idx:
            self.measure_idx = idx
            self.event_idx = ev_idx
            self._fix_field()
            # Keep the rhythm matrix cursor on the sounding event.
            if self._rhythm_effective(track):
                ev = track.measures[idx][ev_idx]
                step = rhythm.step_ticks(self.song)
                if ev[0] < 0x80 and step > 0:
                    pos = sum(model.effective_st(e)
                              for e in track.measures[idx][:ev_idx])
                    self.cell_note = ev[0]
                    self.cell_step = pos // step

    # ------------------------------------------------------------------
    def _draw(self):
        rows, cols = self.win.getmaxyx()
        self._cols = cols
        self.win.erase()
        if self.show_help:
            self._draw_help_overlay(rows, cols)
        elif self._ai_preview is not None:
            self._draw_ai_preview(rows, cols)
        elif self._inst_picker is not None:
            self._draw_inst_picker(rows, cols)
        elif self._synth_picker is not None:
            self._draw_synth_picker(rows, cols)
        elif self._fb is not None:
            self._draw_file_browser(rows, cols)
        elif self.screen == "track":
            self._draw_track_screen(rows, cols)
        elif self.screen == "mixer":
            self._draw_mixer_screen(rows, cols)
        elif self.screen == "ctrl_edit":
            self._draw_ctrl_editor(rows, cols)
        elif self.screen == "audio_edit":
            self._draw_audio_edit_screen(rows, cols)
        else:
            self._draw_edit_screen(rows, cols)
        self.win.refresh()

    def _draw_help_overlay(self, rows, cols):
        title = " RCM98 KEY REFERENCE (HELP)"
        total = len(HELP_LINES)
        body_h = max(1, rows - 3)
        max_scroll = max(0, total - body_h)
        self.help_scroll = max(0, min(self.help_scroll, max_scroll))
        pos = f" {self.help_scroll + 1}-{min(total, self.help_scroll + body_h)}/{total} "
        _put(self.win, 0, 0, title + " " * max(0, cols - len(title) - len(pos)) + pos,
             curses.A_REVERSE, rows, cols)
        for vi in range(body_h):
            li = self.help_scroll + vi
            if li >= total:
                break
            text, is_hdr = HELP_LINES[li]
            attr = (curses.A_BOLD | curses.color_pair(1)
                    if is_hdr and curses.has_colors()
                    else (curses.A_BOLD if is_hdr else 0))
            _put(self.win, 1 + vi, 0, text, attr, rows, cols)
        _put(self.win, rows - 2, 0,
             " Up/Down/PgUp/PgDn:SCROLL   ?/Esc/Enter/Q:CLOSE HELP",
             curses.color_pair(3) if curses.has_colors() else curses.A_BOLD,
             rows, cols)
        _put(self.win, rows - 1, 0,
             " Tip: Track screen has F6(Save As), F7(Port), F8(Tables), D(TrkOps), H(Conf)",
             curses.A_DIM, rows, cols)

    # -- AI Assist (Gemini Interactions API + offline prompt export) ------
    def _poll_ai_result(self):
        if self._ai_result is not None:
            gen, mode, target_idx, payload = self._ai_result
            self._ai_result = None
            if gen != self._ai_gen:
                return  # stale result from a cancelled job
            self._ai_busy = False
            self._ai_last_sec = -1
            if isinstance(payload, Exception):
                err_txt = str(payload)
                try:
                    with open("/tmp/rcm98_ai_error.log", "w", encoding="utf-8") as fh:
                        fh.write(f"model={ai_assist.DEFAULT_MODEL}\n"
                                 f"timeout={ai_assist.DEFAULT_TIMEOUT}\n"
                                 f"error={err_txt}\n")
                except OSError:
                    pass
                self.status = f"AI ERROR: {err_txt}"
                return
            self._ai_preview = {
                "mode": mode,
                "target_idx": target_idx,
                "revision": payload,
            }
            self.status = "AI PREVIEW: Enter=new track, O=overwrite TRK, Esc=discard"
            return
        if self._ai_busy:
            elapsed = int(time.monotonic() - self._ai_started)
            if elapsed != self._ai_last_sec:
                self._ai_last_sec = elapsed
                if self._menu is None and self._input is None:
                    rx = f", {self._ai_chars}B" if self._ai_chars else ""
                    self.status = (f"AI ({self._ai_label}) {elapsed}s{rx} "
                                   "[Ctrl+E: cancel]")

    def _cancel_ai_job(self):
        self._ai_gen += 1
        if self._ai_cancel is not None:
            self._ai_cancel.set()
            self._ai_cancel = None
        self._ai_busy = False
        self._ai_result = None
        self._ai_chars = 0
        self._ai_last_sec = -1
        self.status = "AI generation cancelled"

    def _start_ai_job(self, mode, start_m, end_m, instruction):
        if self._ai_busy:
            self._open_menu("ai_busy")
            return
        prompt = ai_assist.build_context_prompt(
            self.song, mode, start_m, end_m, self.track_idx, instruction)
        self._ai_gen += 1
        gen = self._ai_gen
        cancel_ev = threading.Event()
        self._ai_cancel = cancel_ev
        self._ai_busy = True
        self._ai_started = time.monotonic()
        self._ai_chars = 0
        self._ai_last_sec = 0
        backend = ai_assist.active_backend_label()
        self._ai_label = f"{backend} {mode} m{start_m + 1}-{end_m + 1}"
        self.status = f"AI ({self._ai_label}) 0s [Ctrl+E: cancel]"
        target_idx = self.track_idx
        song = self.song

        def _on_progress(n_chars):
            if gen == self._ai_gen:
                self._ai_chars = n_chars

        def _worker():
            try:
                rev = ai_assist.generate_revision(
                    prompt, song, on_progress=_on_progress,
                    cancel_event=cancel_ev)
                self._ai_result = (gen, mode, target_idx, rev)
            except BaseException as exc:
                self._ai_result = (gen, mode, target_idx,
                                   exc if isinstance(exc, Exception)
                                   else RuntimeError(str(exc)))

        threading.Thread(target=_worker, daemon=True).start()

    def _draw_ai_preview(self, rows, cols):
        pv = self._ai_preview
        rev = pv["revision"]
        title = f" AI PREVIEW [{pv['mode'].upper()}]"
        _put(self.win, 0, 0, title + " " * max(0, cols - len(title)),
             curses.A_REVERSE, rows, cols)
        lines = ai_assist.preview_lines(self.song, rev)
        body_h = max(1, rows - 3)
        for i in range(body_h):
            if i >= len(lines):
                break
            attr = curses.A_BOLD if i == 0 else 0
            _put(self.win, 1 + i, 1, lines[i], attr, rows, cols)
        empty_idx = ai_assist.find_empty_track(self.song)
        new_lbl = f"TRK{empty_idx + 1}" if empty_idx is not None else "NEW(full)"
        _put(self.win, rows - 2, 0,
             f" Target TRK{pv['target_idx'] + 1} | Empty: {new_lbl} | "
             f"{len(rev.measures)} measure(s)",
             curses.color_pair(3) if curses.has_colors() else curses.A_BOLD,
             rows, cols)
        _put(self.win, rows - 1, 0,
             " Enter:APPLY TO EMPTY TRK   O:OVERWRITE TARGET TRK   Esc/Q:DISCARD",
             curses.A_DIM, rows, cols)

    def _handle_ai_preview_key(self, key):
        pv = self._ai_preview
        rev = pv["revision"]
        if key in (27, ord("q"), ord("Q")):
            self._ai_preview = None
            self.status = "AI preview discarded"
            return
        if key in (curses.KEY_ENTER, 10, 13):
            dst = ai_assist.find_empty_track(self.song)
            if dst is None:
                self.status = "No empty track available (press O to overwrite)"
                return
            self._push_undo(f"AI apply TRK{dst + 1}")
            src_idx = (pv["target_idx"] if pv["mode"] != "accompaniment" else None)
            w, n = ai_assist.apply_revision(
                self.song, rev, dst, preserve_controls=True,
                source_track_idx=src_idx)
            self.song.tracks[dst].memo = rev.title.encode("cp932", "replace")[:36]
            self.track_idx = dst
            self.player.refresh()
            self.dirty = True
            self._ai_preview = None
            self.status = f"AI APPLIED -> TRK{dst + 1} ({w} meas, {n} notes)"
            return
        if key in (ord("o"), ord("O")):
            dst = pv["target_idx"]
            self._push_undo(f"AI overwrite TRK{dst + 1}")
            w, n = ai_assist.apply_revision(
                self.song, rev, dst, preserve_controls=True)
            self.player.refresh()
            self.dirty = True
            self._ai_preview = None
            self.status = f"AI OVERWROTE TRK{dst + 1} ({w} meas, {n} notes, controls kept)"

    # -- Synth plugin picker overlay (F9 / F7->s) -------------------------
    def _open_synth_picker(self):
        sm = self.player.synth_manager
        sm.refresh()
        rows_list = []
        active_idx = 0
        for entry in sm.catalog():
            pid = entry["id"]
            if entry["presets"]:
                for pr in entry["presets"]:
                    is_act = (pid == sm.active_plugin_id and pr["id"] == sm.active_preset_id)
                    if is_act:
                        active_idx = len(rows_list)
                    rows_list.append({
                        "kind": "plugin",
                        "plugin_id": pid,
                        "preset_id": pr["id"],
                        "label": f"{entry['name']} / {pr['name']}",
                        "badges": pr["badges"],
                        "available": bool(pr["available"]),
                        "reason": pr.get("reason", ""),
                        "active": is_act,
                    })
            elif pid == "midi_port":
                ports = player_mod.list_output_ports()
                for p in ports:
                    is_act = (pid == sm.active_plugin_id and sm.active_config.get("port") == p)
                    if is_act:
                        active_idx = len(rows_list)
                    rows_list.append({
                        "kind": "midi_port",
                        "plugin_id": "midi_port",
                        "preset_id": p,
                        "label": f"MIDI Port / {p}",
                        "badges": entry["badges"],
                        "available": True,
                        "reason": "",
                        "active": is_act,
                    })
            elif pid == "null":
                is_act = (sm.active_plugin_id == "null")
                if is_act:
                    active_idx = len(rows_list)
                rows_list.append({
                    "kind": "null",
                    "plugin_id": "null",
                    "preset_id": None,
                    "label": "Null (No Sound)",
                    "badges": "SILENT",
                    "available": True,
                    "reason": "",
                    "active": is_act,
                })
        self._synth_picker = {"items": rows_list, "idx": active_idx, "scroll": 0}
        self.status = "SYNTH PICKER: Up/Down=select Enter=activate Esc=close"

    def _draw_synth_picker(self, rows, cols):
        pk = self._synth_picker
        items = pk["items"]
        hdr = f" SYNTH PLUGINS ({len(items)}) -- Active: {self.player.synth_manager.active_label}"
        _put(self.win, 0, 0, _pad_cols(hdr, cols), curses.A_REVERSE, rows, cols)
        _put(self.win, 1, 0,
             f" {'*':1} {'SYNTH / PRESET':<34} {'CAPABILITIES':<24} {'STATUS':<8}",
             curses.A_BOLD, rows, cols)
        list_top = 2
        list_h = max(1, rows - 4)
        idx = max(0, min(pk["idx"], max(0, len(items) - 1)))
        pk["idx"] = idx
        if idx < pk["scroll"]:
            pk["scroll"] = idx
        elif idx >= pk["scroll"] + list_h:
            pk["scroll"] = idx - list_h + 1
        scroll = pk["scroll"]
        for vi in range(list_h):
            ri = scroll + vi
            if ri >= len(items):
                break
            it = items[ri]
            mark = "*" if it["active"] else " "
            lbl = _pad_cols(it["label"], 34)
            bdg = _pad_cols(it["badges"], 24)
            st = "OK" if it["available"] else "UNAVAIL"
            line = f" {mark} {lbl} {bdg} {st:<8}"
            attr = curses.A_REVERSE if ri == idx else (curses.A_DIM if not it["available"] else 0)
            _put(self.win, list_top + vi, 0, line, attr, rows, cols)
        cur_reason = items[idx]["reason"] if (items and not items[idx]["available"]) else ""
        if cur_reason:
            self.status = f"UNAVAILABLE: {cur_reason}"
        self._draw_status(rows, cols, "Up/Down:SELECT Enter:ACTIVATE Esc:CANCEL")

    def _handle_synth_picker_key(self, key):
        pk = self._synth_picker
        items = pk["items"]
        if key in (27, curses.KEY_F9):
            self._synth_picker = None
            self.status = "SYNTH PICKER closed"
            return
        if not items:
            self._synth_picker = None
            return
        if key == curses.KEY_UP:
            pk["idx"] = max(0, pk["idx"] - 1)
        elif key == curses.KEY_DOWN:
            pk["idx"] = min(len(items) - 1, pk["idx"] + 1)
        elif key in (curses.KEY_ENTER, 10, 13):
            it = items[pk["idx"]]
            if not it["available"]:
                self.status = f"Cannot activate: {it['reason'] or 'unavailable'}"
                return
            self._synth_picker = None
            try:
                if it["kind"] == "midi_port":
                    self._push_undo("switch synth midi_port")
                    msg = self.player.switch_output(it["preset_id"])
                    synth_plugin_mod.set_song_synth(self.song, "midi_port", it["preset_id"])
                    self.dirty = True
                    self.status = msg
                else:
                    self._push_undo(f"switch synth {it['plugin_id']}")
                    res = self.player.switch_synth(
                        it["plugin_id"], it["preset_id"], save_to_song=True
                    )
                    self.dirty = True
                    warn = res.get("warnings") or []
                    self.status = (
                        f"{res['message']} [WARN: {warn[0]}]" if warn else res["message"]
                    )
            except synth_plugin_mod.SynthPluginError as exc:
                self.status = f"SYNTH SWITCH FAILED: {exc}"

    # -- Instrument list picker overlay (GM / MT-32 / DRUM 0-127) ---------
    def _open_inst_picker(self, mode, *, ch=0, initial_prog=0,
                          track_idx=0, measure_idx=0, event_idx=0):
        pk_ch = max(0, min(15, int(ch)))
        if mode == "ctrl_gsd_prg":
            bank_mode = "drum" if pk_ch == mt32gm.DRUM_CHANNEL else "gm"
        elif mode == "ctrl_cm6_prg":
            bank_mode = "mt32_gm" if self.player.gm_translate else "mt32"
        elif pk_ch == mt32gm.DRUM_CHANNEL:
            bank_mode = "drum"
        elif mode == "override":
            bank_mode = (
                "mt32" if (self.song_is_mt32 and not self.player.gm_translate)
                else "gm"
            )
        elif self.song_is_mt32 and self.player.gm_translate:
            bank_mode = "mt32_gm"
        elif self.song_is_mt32:
            bank_mode = "mt32"
        else:
            bank_mode = "gm"
        prog = max(0, min(127, int(initial_prog)))
        self._inst_picker = {
            "mode": mode,              # "event_edit" | "event_insert" | "override" | "track_prg"
            "ch": pk_ch,
            "bank_mode": bank_mode,    # "gm" | "mt32" | "mt32_gm" | "drum"
            "use_mt32": bank_mode in ("mt32", "mt32_gm"),
            "query": "",
            "idx": prog,
            "list_h": 20,
            "track_idx": int(track_idx),
            "measure_idx": int(measure_idx),
            "event_idx": int(event_idx),
        }
        lbl = self._format_program_label(
            pk_ch, prog, is_override=(mode == "override"), compact=False
        )
        self.status = f"INSTRUMENT LIST: {prog} {lbl} (Tab=audition, Enter=select)"

    def _inst_picker_items(self, pk):
        bank_mode = pk.get("bank_mode", "mt32" if pk.get("use_mt32") else "gm")
        q = pk["query"].strip().lower()
        if bank_mode == "drum":
            out = []
            for i in range(128):
                name = drum_kit_name(i)
                if not q or q in name.lower() or q in str(i):
                    out.append((i, name))
            return out
        if bank_mode == "mt32_gm":
            out = []
            for i in range(128):
                mapped = mt32gm.MT32_TO_GM[i]
                mt_name = MT32_NAMES[i]
                gm_name = GM_NAMES[mapped]
                if (not q or q in mt_name.lower() or q in gm_name.lower()
                        or q in str(i) or q in str(mapped)):
                    out.append((i, f"{mt_name} -> {gm_name}"))
            return out
        names = MT32_NAMES if bank_mode == "mt32" else GM_NAMES
        if not q:
            return [(i, names[i]) for i in range(128)]
        return [
            (i, name) for i, name in enumerate(names)
            if q in name.lower() or q in str(i)
        ]

    def _audition_program(self, ch, prog, bank_mode="gm", track_idx=None):
        send_prog = (
            mt32gm.map_program(ch, prog) if bank_mode == "mt32_gm" else int(prog) & 0x7F
        )
        note = 36 if ch == mt32gm.DRUM_CHANNEL else 60
        self.player.play_note(
            ch, note, 100, dur=0.35, track_idx=track_idx, program=send_prog
        )

    def _draw_inst_picker(self, rows, cols):
        pk = self._inst_picker
        mode_lbl = (
            "GSD PRG" if pk["mode"] == "ctrl_gsd_prg" else
            "CM6 PRG" if pk["mode"] == "ctrl_cm6_prg" else
            "TRK PRG" if pk["mode"] == "track_prg" else
            "OVERRIDE" if pk["mode"] == "override" else
            "EDIT PRG" if pk["mode"] == "event_edit" else "INS PRG"
        )
        bank_mode = pk.get("bank_mode", "mt32" if pk.get("use_mt32") else "gm")
        bank_lbl = {
            "gm": "GM",
            "mt32": "MT-32",
            "mt32_gm": "MT-32->GM",
            "drum": "DRUM",
        }[bank_mode]
        items = self._inst_picker_items(pk)
        if items:
            pk["idx"] = max(0, min(pk["idx"], len(items) - 1))
        else:
            pk["idx"] = 0

        top_l = f" INSTRUMENT LIST [{bank_lbl}] {mode_lbl} CH:{pk['ch'] + 1}  FILTER: {pk['query']}_"
        top_r = f" {len(items)}/128 "
        pad = max(0, cols - len(top_l) - len(top_r))
        _put(self.win, 0, 0, top_l + " " * pad + top_r, curses.A_REVERSE, rows, cols)

        if items:
            sel_prog, sel_name = items[pk["idx"]]
            if bank_mode == "gm":
                sub = f" [{GM_CATEGORIES[sel_prog // 8]}] PRG {sel_prog:>3}: {sel_name}"
            elif bank_mode == "mt32_gm":
                lbl = self._format_program_label(
                    pk["ch"], sel_prog, is_override=False, compact=False
                )
                sub = f" PRG {sel_prog:>3}: {lbl}"
            else:
                sub = f" PRG {sel_prog:>3}: {sel_name}"
        else:
            sub = " (no matching instrument)"
        sub = sub + " " * max(0, cols - len(sub))
        sub_attr = (curses.A_BOLD | curses.color_pair(1)
                    if curses.has_colors() else curses.A_BOLD)
        _put(self.win, 1, 0, sub, sub_attr, rows, cols)

        list_top = 2
        list_h = max(1, rows - 2 - list_top)
        pk["list_h"] = list_h
        ncols = 2 if cols >= 70 else 1
        page_sz = list_h * ncols
        col_w = max(20, (cols - 1) // ncols)
        name_w = max(10, col_w - 6)

        start = 0
        if page_sz > 0 and pk["idx"] >= page_sz:
            start = (pk["idx"] // page_sz) * page_sz

        for vi in range(page_sz):
            ii = start + vi
            if ii >= len(items):
                break
            prog, name = items[ii]
            c_idx = vi // list_h
            r_idx = vi % list_h
            x = c_idx * col_w
            y = list_top + r_idx
            cell = f" {prog:>3} {name[:name_w]:<{name_w}}"
            attr = curses.A_REVERSE if ii == pk["idx"] else 0
            _put(self.win, y, x, cell, attr, rows, cols)

        if pk["mode"] == "track_prg":
            help_txt = "UD/LR/Pg:SEL Tab:AUD []:CAT Type:FILTER Enter:SET-PRG ^O:OVR Del:CLR Esc"
        elif pk["mode"] == "override":
            help_txt = "UD/LR/Pg:SEL Tab:AUD Type:FILTER Del/c:CLR Enter:OK Esc"
        else:
            help_txt = "UD/LR/Pg:SEL Tab:AUD []:CAT Type:FILTER Enter:OK Esc"
        self._draw_status(rows, cols, help_txt)

    def _handle_inst_picker_key(self, key):
        pk = self._inst_picker
        bank_mode = pk.get("bank_mode", "mt32" if pk.get("use_mt32") else "gm")
        items = self._inst_picker_items(pk)
        list_h = max(1, pk.get("list_h", 20))
        if items:
            pk["idx"] = max(0, min(pk["idx"], len(items) - 1))
        else:
            pk["idx"] = 0

        if key == 27:  # Esc: clear query first, else close
            if pk["query"]:
                pk["query"] = ""
                pk["idx"] = 0
                self.status = "FILTER cleared"
            else:
                self._inst_picker = None
                self.status = "INSTRUMENT LIST cancelled"
            return

        if key in (curses.KEY_ENTER, 10, 13):
            if not items:
                self.status = "No matching instrument"
                return
            prog, _name = items[pk["idx"]]
            mode = pk["mode"]
            self._inst_picker = None
            if mode == "override":
                self.player.set_override(pk["ch"], prog)
                lbl = self._format_program_label(
                    pk["ch"], prog, is_override=True, compact=False
                )
                self.status = f"PRG OVERRIDE CH{pk['ch'] + 1} -> {prog} {lbl}"
            elif mode == "track_prg":
                self._set_track_program(pk["track_idx"], prog)
            elif mode == "ctrl_gsd_prg":
                self._ctrl_apply_gsd_part(pk["track_idx"], program=prog)
            elif mode == "ctrl_cm6_prg":
                self._ctrl_apply_cm6_part(pk["track_idx"], grp=prog // 64, num=prog % 64)
            else:
                if not (0 <= pk["track_idx"] < len(self.song.tracks)):
                    return
                track = self.song.tracks[pk["track_idx"]]
                if not track.measures:
                    track.measures.append([])
                mi = max(0, min(pk["measure_idx"], len(track.measures) - 1))
                measure = track.measures[mi]
                lbl = self._format_program_label(
                    pk["ch"], prog, is_override=False, compact=False
                )
                if mode == "event_edit" and 0 <= pk["event_idx"] < len(measure):
                    self._push_undo("edit PROGRAM")
                    model.set_event_field(self.song, track, mi, pk["event_idx"], "gt", prog)
                    self._after_edit(track)
                    self.status = f"PROGRAM -> {prog} {lbl}"
                else:
                    after = pk["event_idx"] if measure else -1
                    self._push_undo("insert PROGRAM")
                    at = model.insert_event_after(track, mi, after, (model.PROGRAM, 0, prog, 0))
                    self.sel_anchor = None
                    self._after_edit(track)
                    self.event_idx = at
                    self.field = "gt"
                    self.status = f"Inserted [PROGRAM {prog}] {lbl}"
            return

        if key == curses.KEY_DOWN and items:
            pk["idx"] = min(len(items) - 1, pk["idx"] + 1)
            return
        if key == curses.KEY_UP and items:
            pk["idx"] = max(0, pk["idx"] - 1)
            return
        if key == curses.KEY_RIGHT and items:
            pk["idx"] = min(len(items) - 1, pk["idx"] + list_h)
            return
        if key == curses.KEY_LEFT and items:
            pk["idx"] = max(0, pk["idx"] - list_h)
            return
        if key == curses.KEY_NPAGE and items:
            pk["idx"] = min(len(items) - 1, pk["idx"] + list_h * 2)
            return
        if key == curses.KEY_PPAGE and items:
            pk["idx"] = max(0, pk["idx"] - list_h * 2)
            return
        if key == curses.KEY_HOME and items:
            pk["idx"] = 0
            return
        if key == curses.KEY_END and items:
            pk["idx"] = len(items) - 1
            return
        if key == 9 or (key == 32 and not pk["query"]):  # Tab (or Space when filter empty)
            if items:
                prog, name = items[pk["idx"]]
                self._audition_program(
                    pk["ch"], prog, bank_mode=bank_mode, track_idx=pk["track_idx"]
                )
                self.status = f"AUDITION CH{pk['ch'] + 1}: {prog} {name}"
            return
        if pk["mode"] in ("override", "track_prg") and key == 15:  # Ctrl+O -> temp override
            if items:
                prog, _name = items[pk["idx"]]
                ovr_prog = (
                    mt32gm.map_program(pk["ch"], prog)
                    if bank_mode == "mt32_gm"
                    else prog
                )
                self.player.set_override(pk["ch"], ovr_prog)
                lbl = self._format_program_label(
                    pk["ch"], ovr_prog, is_override=True, compact=False
                )
                self._inst_picker = None
                self.status = f"PRG OVERRIDE CH{pk['ch'] + 1} -> {ovr_prog} {lbl}"
            return
        if pk["mode"] in ("override", "track_prg") and (
            key == curses.KEY_DC or (not pk["query"] and key in (ord("c"), ord("C")))
        ):
            self.player.set_override(pk["ch"], None)
            self._inst_picker = None
            self.status = f"PRG OVERRIDE CH{pk['ch'] + 1} cleared"
            return
        if not pk["query"] and key == ord("[") and items:
            if bank_mode == "drum":
                kits = sorted(GS_DRUM_KIT_NAMES.keys())
                cur_prog = items[pk["idx"]][0]
                prev_k = max((k for k in kits if k < cur_prog), default=kits[0])
                pk["idx"] = prev_k
            else:
                cur_cat = items[pk["idx"]][0] // 8
                pk["idx"] = max(0, (cur_cat - 1) * 8)
            return
        if not pk["query"] and key == ord("]") and items:
            if bank_mode == "drum":
                kits = sorted(GS_DRUM_KIT_NAMES.keys())
                cur_prog = items[pk["idx"]][0]
                next_k = min((k for k in kits if k > cur_prog), default=kits[-1])
                pk["idx"] = next_k
            else:
                cur_cat = items[pk["idx"]][0] // 8
                pk["idx"] = min(len(items) - 1, (cur_cat + 1) * 8)
            return
        if key in (curses.KEY_BACKSPACE, 127, 8):
            pk["query"] = pk["query"][:-1]
            pk["idx"] = 0
            return
        if isinstance(key, int) and 32 <= key < 127:
            c = chr(key)
            if len(pk["query"]) < 24:
                pk["query"] += c
                pk["idx"] = 0

    # -- file manager overlay (LOAD / SAVE AS / AUDIO / CTRL) -------------
    _FB_EXTS = (".rcp", ".r36", ".g36", ".mid", ".midi")
    _FB_CTRL_EXTS = (".gsd", ".cm6", ".mtd")
    _FB_AUDIO_EXTS = format_project.AUDIO_INPUT_EXTS

    def _open_file_browser(self, mode):
        src = self.song.source_path or ""
        if mode in ("ctrl_load", "ctrl_save") and self._ctrl is not None:
            ck = self._ctrl["kind"]
            cpath = self.song.ctrl_paths.get(ck, "")
            if cpath:
                start_dir = os.path.dirname(os.path.abspath(cpath))
                select_name = os.path.basename(cpath) if mode == "ctrl_load" else ""
            elif src:
                start_dir = os.path.dirname(os.path.abspath(src))
                select_name = ""
            else:
                start_dir = os.getcwd()
                select_name = ""
        elif src:
            start_dir = os.path.dirname(os.path.abspath(src))
            select_name = os.path.basename(src) if mode == "load" else ""
        else:
            start_dir = os.getcwd()
            select_name = ""
        if mode in ("audio_file", "audio_clip", "audio_dir"):
            cand_audio = os.path.join(start_dir, "Audio")
            if os.path.isdir(cand_audio):
                start_dir = cand_audio
            select_name = ""
        if not os.path.isdir(start_dir):
            start_dir = os.getcwd()
        if mode == "save":
            def_name = os.path.basename(self._default_save_path())
        elif mode == "ctrl_save" and self._ctrl is not None:
            ck = self._ctrl["kind"]
            raw_nm = self.song.ctrl_names.get(ck, b"")
            def_name = raw_nm.decode("cp932", errors="replace").strip() if raw_nm else f"UNTITLED.{ck}"
        else:
            def_name = ""
        self._fb = {
            "mode": mode,                   # "load" | "save" | "ctrl_load" | "ctrl_save" | "audio_*"
            "dir": start_dir,
            "entries": [],                  # [(name, is_dir, size)]
            "idx": 0,
            "filter": True,
            "focus": "name" if mode in ("save", "ctrl_save") else "list",
            "filename": def_name,
            "confirm_path": None,           # pending overwrite target
        }
        self._fb_refresh(select_name=select_name)
        if mode == "load":
            self.status = "LOAD: select file & Enter (BS:up, F:filter, Esc:cancel)"
        elif mode == "ctrl_load":
            self.status = "LOAD GSD/CM6: select file & Enter (BS:up, F:filter, Esc:cancel)"
        elif mode == "ctrl_save":
            self.status = "SAVE CTRL: type name (.gsd/.cm6) & Enter, or Tab to browse"
        elif mode == "save":
            self.status = "SAVE: type name & Enter, or Up/Down/Tab to browse dirs"
        elif mode == "audio_dir":
            self.status = "IMPORT STEMS: open dir & press I (imports all audio files in dir)"
        else:
            self.status = "AUDIO: select file & Enter (BS:up, F:filter, Esc:cancel)"

    def _fb_refresh(self, select_name=""):
        fb = self._fb
        if fb is None:
            return
        cur_dir = fb["dir"]
        dirs = []
        files = []
        try:
            with os.scandir(cur_dir) as it:
                for ent in it:
                    name = ent.name
                    if fb["filter"] and name.startswith("."):
                        continue
                    try:
                        is_dir = ent.is_dir()
                    except OSError:
                        continue
                    if is_dir:
                        dirs.append((name, True, 0))
                    else:
                        exts = (self._FB_AUDIO_EXTS
                                if fb["mode"] in ("audio_file", "audio_clip", "audio_dir")
                                else (self._FB_CTRL_EXTS
                                      if fb["mode"] in ("ctrl_load", "ctrl_save")
                                      else self._FB_EXTS))
                        if fb["filter"] and not name.lower().endswith(exts):
                            continue
                        try:
                            sz = ent.stat().st_size
                        except OSError:
                            sz = 0
                        files.append((name, False, sz))
        except OSError as exc:
            self.status = f"DIR ERROR: {exc}"
        dirs.sort(key=lambda e: e[0].lower())
        files.sort(key=lambda e: e[0].lower())
        entries = [("..", True, 0)] + dirs + files
        fb["entries"] = entries
        idx = 0
        if select_name:
            for i, (n, _d, _s) in enumerate(entries):
                if n == select_name:
                    idx = i
                    break
        fb["idx"] = max(0, min(idx, len(entries) - 1))

    @staticmethod
    def _fmt_size(sz):
        if sz >= 1024 * 1024:
            return f"{sz / (1024 * 1024):.1f}M"
        if sz >= 1024:
            return f"{sz / 1024:.1f}K"
        return str(sz)

    def _draw_file_browser(self, rows, cols):
        fb = self._fb
        mode = fb["mode"]
        tag_map = {
            "load": "LOAD FILE",
            "save": "SAVE AS",
            "ctrl_load": "LOAD GSD/CM6",
            "ctrl_save": "SAVE CTRL AS",
            "audio_file": "ADD AUDIO TRACK",
            "audio_clip": "ADD AUDIO CLIP",
            "audio_dir": "IMPORT STEM DIR",
            "import_midi": "IMPORT MIDI TRACKS",
        }
        tag = tag_map.get(mode, "FILE")
        flt = ("AUDIO" if mode in ("audio_file", "audio_clip", "audio_dir")
               else ("GSD/CM6" if mode in ("ctrl_load", "ctrl_save")
                     else "MIDI/RCP")) if fb["filter"] else "ALL"
        cur_dir = fb["dir"]
        max_dir_w = max(10, cols - len(tag) - len(flt) - 10)
        disp_dir = (cur_dir if len(cur_dir) <= max_dir_w
                    else "…" + cur_dir[-(max_dir_w - 1):])
        top_l = f" {tag}  [{disp_dir}]"
        top_r = f" [{flt}] "
        _put(self.win, 0, 0,
             top_l + " " * max(0, cols - len(top_l) - len(top_r)) + top_r,
             curses.A_REVERSE, rows, cols)
        _put(self.win, 1, 0,
             f" {'NAME':<54} {'SIZE':>8}  TYPE", curses.A_BOLD, rows, cols)

        list_top = 2
        is_save = mode in ("save", "ctrl_save")
        bottom_reserved = 3 if is_save else 2
        list_h = max(1, rows - bottom_reserved - list_top)
        entries = fb["entries"]
        idx = fb["idx"]
        start = 0
        if idx >= list_h:
            start = idx - list_h + 1
        name_w = max(20, cols - 18)
        for vi in range(list_h):
            ei = start + vi
            if ei >= len(entries):
                break
            name, is_dir, sz = entries[ei]
            disp = (name + "/") if is_dir else name
            if len(disp) > name_w:
                disp = disp[:name_w - 1] + "…"
            if is_dir:
                sz_s = "<DIR>"
                typ = "UP" if name == ".." else "DIR"
            else:
                sz_s = self._fmt_size(sz)
                ext = os.path.splitext(name)[1].lstrip(".").upper()
                typ = ext[:5] if ext else "FILE"
            line = f" {disp:<{name_w}} {sz_s:>8}  {typ}"
            if ei == idx and fb["focus"] == "list":
                attr = curses.A_REVERSE
            elif ei == idx:
                attr = curses.A_BOLD | (curses.color_pair(1) if curses.has_colors() else 0)
            elif is_dir:
                attr = curses.color_pair(1) if curses.has_colors() else curses.A_BOLD
            else:
                attr = 0
            _put(self.win, list_top + vi, 0, line, attr, rows, cols)

        if mode in ("save", "ctrl_save"):
            fy = rows - 3
            f_attr = (curses.A_REVERSE if fb["focus"] == "name"
                      else (curses.color_pair(3) if curses.has_colors() else curses.A_BOLD))
            cursor = "_" if fb["focus"] == "name" else ""
            _put(self.win, fy, 0, f" FILE: {fb['filename']}{cursor}",
                 f_attr, rows, cols)

        if mode in ("save", "ctrl_save"):
            help_txt = "Tab:LIST/NAME Up/Dn:SEL Enter:OPEN/SAVE F:FILTER H:HOME Esc:CANCEL"
        elif mode == "audio_dir":
            help_txt = "Up/Dn:SEL Enter:OPEN I:IMPORT-DIR BS:UP F:FILTER H:HOME Esc:CANCEL"
        else:
            help_txt = "Up/Dn:SEL Enter:OPEN/LOAD BS:UP F:FILTER H:HOME Esc:CANCEL"
        self._draw_status(rows, cols, help_txt)

    def _fb_do_save(self, dest):
        fb = self._fb
        self._fb = None
        if fb is not None and fb.get("mode") == "ctrl_save" and self._ctrl is not None:
            ck = self._ctrl["kind"]
            try:
                res = format_ctrl.save_ctrl_file(self.song, ck, dest)
                msg = f"SAVED {ck}: {os.path.basename(res['path'])} ({res['size']}B)"
                if res.get("warnings"):
                    msg += f" [WARN: {res['warnings'][0]}]"
                self.status = msg
            except (model.RcmError, OSError) as exc:
                self.status = f"CTRL SAVE FAILED: {exc}"
            return
        self._export_smf(dest_path=dest)

    def _handle_fb_key(self, key):
        fb = self._fb
        if fb["confirm_path"] is not None:
            dest = fb["confirm_path"]
            fb["confirm_path"] = None
            if key in (ord("y"), ord("Y")):
                self._fb_do_save(dest)
            else:
                self.status = "Overwrite cancelled"
            return

        if key == 27:  # Esc
            self._fb = None
            self.status = "LOAD cancelled" if fb["mode"] == "load" else "SAVE cancelled"
            return

        if fb["mode"] in ("save", "ctrl_save") and key == 9:  # Tab toggles list <-> filename
            fb["focus"] = "list" if fb["focus"] == "name" else "name"
            self.status = ("FILE BROWSER: browse directories (Tab=edit name)"
                           if fb["focus"] == "list"
                           else ("FILENAME: type name (.gsd/.cm6) & Enter"
                                 if fb["mode"] == "ctrl_save"
                                 else "FILENAME: type name (.mid/.rcp/.g36/.wav/.mp3/.flac/.ogg) & Enter"))
            return

        entries = fb["entries"]
        rows, _cols = self.win.getmaxyx()
        list_h = max(1, rows - (3 if fb["mode"] in ("save", "ctrl_save") else 2) - 2)

        # Navigation keys switch to list focus automatically in save mode.
        if key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE,
                   curses.KEY_NPAGE, curses.KEY_HOME, curses.KEY_END):
            fb["focus"] = "list"
            if not entries:
                return
            if key == curses.KEY_UP:
                fb["idx"] = max(0, fb["idx"] - 1)
            elif key == curses.KEY_DOWN:
                fb["idx"] = min(len(entries) - 1, fb["idx"] + 1)
            elif key == curses.KEY_PPAGE:
                fb["idx"] = max(0, fb["idx"] - list_h)
            elif key == curses.KEY_NPAGE:
                fb["idx"] = min(len(entries) - 1, fb["idx"] + list_h)
            elif key == curses.KEY_HOME:
                fb["idx"] = 0
            elif key == curses.KEY_END:
                fb["idx"] = len(entries) - 1
            return

        # Save mode filename input focus
        if fb["mode"] in ("save", "ctrl_save") and fb["focus"] == "name":
            if key in (curses.KEY_ENTER, 10, 13):
                raw = os.path.expanduser(fb["filename"].strip())
                if not raw:
                    self.status = "SAVE: enter a filename (.mid / .rcp / .g36)"
                    return
                dest = raw if os.path.isabs(raw) else os.path.join(fb["dir"], raw)
                if os.path.isdir(dest):
                    fb["dir"] = os.path.abspath(dest)
                    fb["filename"] = ""
                    self._fb_refresh()
                    return
                if os.path.exists(dest):
                    fb["confirm_path"] = dest
                    self.status = f"Overwrite {os.path.basename(dest)}? (y/N)"
                    return
                self._fb_do_save(dest)
                return
            if key in (curses.KEY_BACKSPACE, 127, 8):
                fb["filename"] = fb["filename"][:-1]
                return
            ch = key if isinstance(key, str) else (chr(key) if isinstance(key, int) and 32 <= key < 127 else None)
            if ch is not None and ch.isprintable() and len(fb["filename"]) < 240:
                fb["filename"] += ch
                return
            return

        # List focus (load mode, or save mode browsing)
        if key in (curses.KEY_BACKSPACE, 127, 8):
            parent = os.path.dirname(fb["dir"])
            if parent and parent != fb["dir"]:
                prev = os.path.basename(fb["dir"])
                fb["dir"] = parent
                self._fb_refresh(select_name=prev)
            return
        if key in (ord("f"), ord("F")):
            fb["filter"] = not fb["filter"]
            self._fb_refresh()
            lbl = ("AUDIO" if fb["mode"] in ("audio_file", "audio_clip", "audio_dir")
                   else ("GSD/CM6" if fb["mode"] in ("ctrl_load", "ctrl_save")
                         else "MIDI/RCP")) if fb["filter"] else "ALL FILES"
            self.status = f"FILTER: {lbl}"
            return
        if fb["mode"] == "audio_dir" and key in (ord("i"), ord("I")):
            target_dir = fb["dir"]
            if entries:
                ename, is_dir, _sz = entries[fb["idx"]]
                if is_dir and ename != "..":
                    cand = os.path.join(fb["dir"], ename)
                    if os.path.isdir(cand):
                        target_dir = cand
            files = sorted(
                os.path.join(target_dir, fn)
                for fn in os.listdir(target_dir)
                if fn.lower().endswith(self._FB_AUDIO_EXTS)
                and os.path.isfile(os.path.join(target_dir, fn))
            ) if os.path.isdir(target_dir) else []
            if not files:
                self.status = f"NO AUDIO FILES in {os.path.basename(target_dir)}"
                return
            self._push_undo(f"import {len(files)} stems")
            for fp in files:
                tname = os.path.splitext(os.path.basename(fp))[0]
                self.song.audio_tracks.append(
                    model.AudioTrack(name=tname, clips=[model.AudioClip(path=fp)])
                )
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.on_audio_track = True
            self.audio_track_idx = max(0, len(self.song.audio_tracks) - len(files))
            self._fb = None
            self.status = f"IMPORTED {len(files)} audio stems from {os.path.basename(target_dir)}"
            return
        if key in (ord("h"), ord("H")):
            fb["dir"] = os.path.expanduser("~")
            self._fb_refresh()
            self.status = f"DIR: {fb['dir']}"
            return
        if key in (curses.KEY_ENTER, 10, 13):
            if not entries:
                return
            name, is_dir, _sz = entries[fb["idx"]]
            if is_dir:
                if name == "..":
                    parent = os.path.dirname(fb["dir"])
                    prev = os.path.basename(fb["dir"])
                    if parent and parent != fb["dir"]:
                        fb["dir"] = parent
                        self._fb_refresh(select_name=prev)
                else:
                    nxt = os.path.join(fb["dir"], name)
                    if os.path.isdir(nxt):
                        fb["dir"] = nxt
                        self._fb_refresh()
                return
            full = os.path.join(fb["dir"], name)
            if fb["mode"] == "load":
                try:
                    if full.lower().endswith((".mid", ".midi")):
                        song = format_smf.load_file(full)
                    else:
                        song = format_rcp.load_file(full)
                except (model.RcmError, OSError) as exc:
                    self.status = f"LOAD FAILED: {exc}"
                    return
                self._fb = None
                self._load_new_song(song, f"LOADED: {full}")
            elif fb["mode"] == "ctrl_load":
                want = self._ctrl["kind"] if self._ctrl is not None else None
                self._push_undo(f"load {want or 'ctrl'}")
                try:
                    res = format_ctrl.load_ctrl_file(self.song, full, kind=want)
                except (model.RcmError, OSError) as exc:
                    self.undo_stack.undo(self.song)
                    self.status = f"CTRL LOAD FAILED: {exc}"
                    return
                if self._ctrl is not None:
                    self._ctrl["kind"] = res["kind"]
                    self._ctrl["row"] = 0
                    self._ctrl["col"] = 0
                    self._ctrl["scroll"] = 0
                self._sync_ctrl_state()
                self.dirty = True
                self._fb = None
                self.status = f"LOADED {res['kind']}: {os.path.basename(res['path'])} ({res['size']}B)"
            elif fb["mode"] == "audio_file":
                tname = os.path.splitext(name)[0]
                self._push_undo(f"add audio {tname}")
                self.song.audio_tracks.append(
                    model.AudioTrack(name=tname, clips=[model.AudioClip(path=full)])
                )
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                self.on_audio_track = True
                self.audio_track_idx = len(self.song.audio_tracks) - 1
                self._fb = None
                self.status = f"ADDED A{self.audio_track_idx + 1}: {tname}"
            elif fb["mode"] == "audio_clip":
                pair = self._cur_audio_track()
                if pair is not None:
                    ai, at = pair
                    self._push_undo(f"add clip A{ai + 1}")
                    at.clips.append(model.AudioClip(path=full, start_meas=self.audio_view_meas))
                    self.audio_clip_idx = len(at.clips) - 1
                    self.player.audio_engine.mark_dirty()
                    self.dirty = True
                    self.status = f"ADDED clip to A{ai + 1}: {name}"
                self._fb = None
            elif fb["mode"] == "import_midi":
                self._push_undo("import midi tracks")
                try:
                    res = audio_to_midi.import_midi_tracks(self.song, full)
                except (model.RcmError, OSError, RuntimeError, ValueError) as exc:
                    self.undo_stack.undo(self.song)
                    self.status = f"IMPORT MIDI FAILED: {exc}"
                    return
                self.player.refresh()
                self.dirty = True
                self._fb = None
                self.status = f"IMPORTED {res['count']} MIDI trk ({res['notes_total']} notes)"
            elif fb["mode"] == "audio_dir":
                # Enter on a file in audio_dir mode imports its parent directory.
                target_dir = fb["dir"]
                files = sorted(
                    os.path.join(target_dir, fn)
                    for fn in os.listdir(target_dir)
                    if fn.lower().endswith(self._FB_AUDIO_EXTS)
                    and os.path.isfile(os.path.join(target_dir, fn))
                )
                if files:
                    self._push_undo(f"import {len(files)} stems")
                    for fp in files:
                        tname = os.path.splitext(os.path.basename(fp))[0]
                        self.song.audio_tracks.append(
                            model.AudioTrack(name=tname, clips=[model.AudioClip(path=fp)])
                        )
                    self.player.audio_engine.mark_dirty()
                    self.dirty = True
                    self.on_audio_track = True
                    self.audio_track_idx = max(0, len(self.song.audio_tracks) - len(files))
                    self.status = f"IMPORTED {len(files)} audio stems"
                self._fb = None
            else:
                fb["filename"] = name
                fb["focus"] = "name"
                self.status = f"Selected {name} (Enter=save, or edit name)"
            return
        if fb["mode"] in ("save", "ctrl_save") and key in (ord("e"), ord("E")):
            fb["focus"] = "name"
            self.status = "FILENAME: edit name & Enter"

    def _draw_header(self, rows, cols):
        song = self.song
        title = song.title_text() or "(no title)"
        if self.dirty:
            title += " *"
        right = (f"TB:{song.time_base} TEMPO:{model.format_tempo(song.tempo)} "
                 f"KEY:{key_name(song.key)} {song.beat_n}/{song.beat_d}")
        _put(self.win, 0, 0, f" RCM98  {title}", curses.A_REVERSE, rows, cols)
        _put(self.win, 0, max(0, cols - len(right) - 1), right,
             curses.A_REVERSE, rows, cols)
        state = self.player.state.upper()
        tick = int(self.player.current_tick())
        out_name = self.player.synth_manager.active_short_label
        if not out_name or out_name == "null":
            raw_name = self.player.backend.name
            if "fluid" in raw_name.lower():
                out_name = "FluidSynth"
            elif "null" in raw_name.lower():
                out_name = "null"
            else:
                out_name = raw_name[:15] + "…" if len(raw_name) > 16 else raw_name
        info = (f" OUT:{out_name} {state} T:{tick}"
                f"/{self.player.total_ticks} M:{self.song.max_measures()}")
        if self.player.gm_translate:
            info += " GS-MAP" if self.player.song_kind == "gs" \
                else " GM-MAP"
            if self.player.bend_override is not None:
                info += f" BEND±{self.player.bend_override}*"
            elif self.song_is_mt32:
                info += f" BEND±{mt32gm.song_bend_range(self.song)}"
            elif self.player.song_kind == "gs" and self.song.gsd_part_bends:
                t = self.track
                if t is not None and 0 <= t.ch_no <= 15 and t.ch_no != mt32gm.DRUM_CHANNEL:
                    br = self.song.gsd_part_bends.get(t.ch_no, 2)
                else:
                    br = next((v for ch, v in sorted(self.song.gsd_part_bends.items())
                               if ch != mt32gm.DRUM_CHANNEL), 2)
                info += f" BEND±{br}"
            elif self.song.source_format in ("rcp", "g36"):
                info += f" BEND±{mt32gm.default_bend_range(self.song)}"
        elif self.player.bend_override is not None:
            info += f" BEND±{self.player.bend_override}*"
        if self.player.loop_range is not None:
            la, lb = self.player.loop_range
            info += f" LOOP:{la + 1}-{lb + 1}"
        if self.player.metronome:
            info += " CLICK"
        if self.ab_preview.active:
            lbl = {"audio": "AUD", "midi": "MID", "both": "A+B"}.get(self.ab_preview.mode, "ON")
            info += f" AB:{lbl}"
        _put(self.win, 1, 0, info, 0, rows, cols)

    def _draw_status(self, rows, cols, help_text):
        _put(self.win, rows - 2, 0, " " + (self.status or ""),
             curses.color_pair(3) if curses.has_colors() else 0, rows, cols)
        _put(self.win, rows - 1, 0, " " + help_text, curses.A_DIM, rows, cols)

    # -- Audio Track UI helpers (Phase A3) -------------------------------
    def _cur_audio_track(self):
        ats = self.song.audio_tracks
        if not ats:
            return None
        ai = max(0, min(self.audio_track_idx, len(ats) - 1))
        self.audio_track_idx = ai
        return ai, ats[ai]

    @staticmethod
    def _fmt_pan(pan: float) -> str:
        if abs(pan) < 0.02:
            return "C"
        pct = int(round(abs(pan) * 100))
        return f"L{pct}" if pan < 0 else f"R{pct}"

    def _audio_duration_str(self, at: model.AudioTrack) -> str:
        if not at.clips:
            return "   ---"
        resolved = format_project.resolve_audio_path(at.clips[0].path, self.song.source_path)
        if not resolved or not os.path.isfile(resolved):
            return "  MISS"
        if resolved not in self._audio_dur_cache:
            probed = format_project.probe_audio_file(resolved)
            self._audio_dur_cache[resolved] = probed.get("duration_sec")
        dur = self._audio_dur_cache[resolved]
        if dur is None:
            return "   ???"
        total = max(0, int(round(float(dur))))
        mm, ss = divmod(total, 60)
        return f"{mm:02d}:{ss:02d}"

    def _meas_to_sec(self, meas_idx: int) -> float:
        exp = self.player.expanded
        nominal = model.nominal_measure_ticks(self.song)
        offsets = exp.measure_offsets or [0]
        m = max(0, int(meas_idx))
        if m < len(offsets):
            tick = exp.start_time + offsets[m]
        else:
            tick = exp.start_time + offsets[-1] + (m - (len(offsets) - 1)) * nominal
        skip = bool(self.player.gm_translate and exp.start_time > 0)
        t_shift = exp.start_time if skip else 0
        return max(0.0, self.player.tick_to_seconds(max(0, tick - t_shift)))

    def _format_program_label(self, ch, prog, *, is_override=False, compact=False):
        prog = int(prog) & 0x7F
        if ch == mt32gm.DRUM_CHANNEL:
            return drum_kit_name(prog)
        if is_override:
            return (
                MT32_NAMES[prog]
                if (self.song_is_mt32 and not self.player.gm_translate)
                else GM_NAMES[prog]
            )
        if self.song_is_mt32:
            if self.player.gm_translate:
                mapped = mt32gm.map_program(ch, prog)
                if compact:
                    return f"{MT32_NAMES[prog]}->{GM_NAMES[mapped]}"
                return f"{MT32_NAMES[prog]} -> {mapped} {GM_NAMES[mapped]}"
            return MT32_NAMES[prog]
        return GM_NAMES[prog]

    def _track_initial_program_with_source(self, track):
        if track.measures:
            for ev in track.measures[0]:
                if ev[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L) and len(ev) > 2:
                    return ev[2] & 0x7F, "event"
        if track.ch_no >= 0:
            if self.song_is_mt32:
                p = (getattr(self.song, "cm6_part_params", None) or {}).get(track.ch_no)
                if p and p.get("program") is not None:
                    return int(p["program"]) & 0x7F, "cm6"
            else:
                p = (getattr(self.song, "gsd_part_params", None) or {}).get(track.ch_no)
                if p:
                    return int(p["program"]) & 0x7F, "gsd"
                t = (getattr(self.song, "gsd_part_tones", None) or {}).get(track.ch_no)
                if t is not None:
                    return int(t) & 0x7F, "gsd"
        for m in track.measures[1:]:
            for ev in m:
                if ev[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L) and len(ev) > 2:
                    return ev[2] & 0x7F, "event"
        return None, None

    def _track_initial_program(self, track):
        return self._track_initial_program_with_source(track)[0]

    def _track_prg_display(self, track):
        ovr = self.player.program_overrides.get(track.ch_no)
        if ovr is not None:
            lbl = self._format_program_label(
                track.ch_no, ovr, is_override=True, compact=True
            )
            return f"*{ovr:>3} {lbl}"
        prg, src = self._track_initial_program_with_source(track)
        if prg is None:
            return "DRUMS" if track.ch_no == mt32gm.DRUM_CHANNEL else "---"
        prefix = "g" if src == "gsd" else ("c" if src == "cm6" else "")
        lbl = self._format_program_label(
            track.ch_no, prg, is_override=False, compact=True
        )
        return f"{prefix}{prg:>3} {lbl}"

    def _set_track_program(self, track_idx, prog):
        if not (0 <= track_idx < len(self.song.tracks)):
            return
        track = self.song.tracks[track_idx]
        prog = max(0, min(127, int(prog)))
        self._push_undo(f"set TRK{track_idx + 1} PRG {prog}")
        found = None
        if track.measures:
            for ei, ev in enumerate(track.measures[0]):
                if ev[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L) and len(ev) > 2:
                    found = (0, ei)
                    break
        if found is None:
            _ip, src = self._track_initial_program_with_source(track)
            if src not in ("gsd", "cm6"):
                for mi, m in enumerate(track.measures[1:], start=1):
                    for ei, ev in enumerate(m):
                        if ev[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L) and len(ev) > 2:
                            found = (mi, ei)
                            break
                    if found is not None:
                        break
        if found is not None:
            model.set_event_field(self.song, track, found[0], found[1], "gt", prog)
        else:
            if not track.measures:
                track.measures.append([])
            model.insert_event_after(track, 0, -1, (model.PROGRAM, 0, prog, 0))
        if track.ch_no >= 0:
            self.player.set_override(track.ch_no, None)
        self._after_edit(track)
        lbl = self._format_program_label(
            track.ch_no, prog, is_override=False, compact=False
        )
        self.status = f"TRK{track_idx + 1} PRG -> {prog} {lbl}"

    # ------------------------------------------------------------------
    def _invalidate_chords(self):
        self._chord_rev += 1
        self._chord_cache = None

    def _get_chord_labels(self):
        if self._chord_cache is not None and self._chord_cache[0] == self._chord_rev:
            return self._chord_cache[1], self._chord_cache[2]
        res = theory.detect_song_chords(self.song)
        labels = [m["chord"] for m in res["measures"]]
        self._chord_cache = (self._chord_rev, res["key"], labels)
        return res["key"], labels

    def _draw_chord_lane(self, y, rows, cols):
        key_str, labels = self._get_chord_labels()
        prefix = f" CHORDS [{key_str}]: "
        if not labels:
            _put(self.win, y, 0, prefix + "(empty)", curses.A_BOLD, rows, cols)
            return
        max_m = len(labels)
        cur_m = None
        if self.player.state == "playing":
            exp = self.player.expanded
            offsets = getattr(exp, "measure_offsets", None) or []
            if offsets:
                rel = max(0.0, self.player.current_tick() - exp.start_time)
                idx = 0
                for i, off in enumerate(offsets):
                    if off <= rel:
                        idx = i
                    else:
                        break
                cur_m = min(idx, max_m - 1)
                start_m = max(0, (cur_m // 8) * 8)
            else:
                start_m = min(self.chord_view_meas, max(0, max_m - 1))
        else:
            self.chord_view_meas = max(0, min(self.chord_view_meas, max(0, max_m - 1)))
            start_m = self.chord_view_meas

        avail = max(8, cols - len(prefix) - 1)
        vis_slice = labels[start_m:min(max_m, start_m + 8)]
        has_split = any(" -> " in lbl for lbl in vis_slice)
        min_cell_w = 11 if has_split else 9
        n_bars = min(8, max_m - start_m, max(4, avail // min_cell_w))
        if cur_m is not None and n_bars > 0 and cur_m >= start_m + n_bars:
            start_m = max(0, min((cur_m // n_bars) * n_bars, max_m - n_bars))
        n_bars = max(1, min(n_bars, max_m - start_m))
        cell_w = max(min_cell_w, avail // n_bars)
        n_bars = min(n_bars, max(1, avail // cell_w))

        base_attr = curses.color_pair(1) if curses.has_colors() else curses.A_BOLD
        _put(self.win, y, 0, prefix, curses.A_BOLD | base_attr, rows, cols)
        x = len(prefix)
        for k in range(n_bars):
            mi = start_m + k
            disp_lbl = labels[mi].replace(" -> ", "→")
            txt = f"|{mi + 1}:{disp_lbl}"
            cell = _pad_cols(txt, cell_w)
            attr = (curses.A_REVERSE | curses.A_BOLD) if (cur_m is not None and mi == cur_m) else base_attr
            _put(self.win, y, x, cell, attr, rows, cols)
            x += cell_w
        if x < cols:
            _put(self.win, y, x, "|", base_attr, rows, cols)

    # -- Mixer screen (80x25 vertical list, audio-return meters) ----------
    def _mixer_total_channel_rows(self) -> int:
        return len(self.song.tracks) + len(self.song.audio_tracks)

    def _mixer_master_row(self) -> int:
        return self._mixer_total_channel_rows()

    def _mixer_row_kind(self, row_idx: int) -> tuple[str, int]:
        n_m = len(self.song.tracks)
        n_a = len(self.song.audio_tracks)
        if 0 <= row_idx < n_m:
            return ("midi", row_idx)
        if n_m <= row_idx < n_m + n_a:
            return ("audio", row_idx - n_m)
        return ("master", 0)

    def _mixer_valid_fields(self, kind: str) -> tuple[str, ...]:
        if kind == "midi":
            return ("vol", "pan", "low", "mid", "hi", "rev", "cho")
        if kind == "audio":
            return ("vol", "pan", "low", "mid", "hi")
        return ("vol", "low", "mid", "hi")

    def _mixer_fix_cursor(self) -> None:
        max_row = self._mixer_master_row()
        self.mixer_row = max(0, min(self.mixer_row, max_row))
        kind, _idx = self._mixer_row_kind(self.mixer_row)
        valid = self._mixer_valid_fields(kind)
        if self.mixer_field not in valid:
            self.mixer_field = valid[0]

    def _open_mixer_screen(self) -> None:
        n_m = len(self.song.tracks)
        if self.on_audio_track and self.song.audio_tracks:
            self.mixer_row = n_m + min(self.audio_track_idx, len(self.song.audio_tracks) - 1)
        elif n_m > 0:
            self.mixer_row = min(self.track_idx, n_m - 1)
        else:
            self.mixer_row = self._mixer_master_row()
        self._mixer_fix_cursor()
        self.screen = "mixer"
        self._mixer_status_until = 0.0

    def _draw_mixer_bar(self, y: int, x: int, rows: int, cols: int,
                        *, gain_db: float, is_playing: bool,
                        peak_db: float, measured: bool) -> None:
        """Draw 14-cell fader or meter bar with NO space runs (VTE/Ptyxis ECH-safe)."""
        w = 14
        has_c = curses.has_colors()
        dim = curses.A_DIM
        if not is_playing:
            # Fader mode: -60..+12 dB -> 0..14 cells, 0 dB tick at index 11
            norm = max(0.0, min(1.0, (float(gain_db) + 60.0) / 72.0))
            filled = int(round(norm * w))
            zero_pos = 11
            c_cyan = curses.color_pair(1) if has_c else curses.A_BOLD
            _put(self.win, y, x, "[", 0, rows, cols)
            for i in range(w):
                if i == zero_pos:
                    _put(self.win, y, x + 1 + i, "|", curses.A_BOLD, rows, cols)
                elif i < filled:
                    _put(self.win, y, x + 1 + i, "=", c_cyan, rows, cols)
                else:
                    _put(self.win, y, x + 1 + i, "·", dim, rows, cols)
            _put(self.win, y, x + 1 + w, "]", 0, rows, cols)
            return

        # Playing -> Peak meter mode: -60..0 dBFS -> 0..14 cells
        norm = max(0.0, min(1.0, (float(peak_db) + 60.0) / 60.0))
        filled = int(round(norm * w))
        if not measured:
            # Estimated MIDI meter (distinct brackets + dim ':' glyphs)
            _put(self.win, y, x, "~", dim, rows, cols)
            if filled > 0:
                _put(self.win, y, x + 1, ":" * filled, dim, rows, cols)
            if filled < w:
                _put(self.win, y, x + 1 + filled, "·" * (w - filled), dim, rows, cols)
            _put(self.win, y, x + 1 + w, "~", dim, rows, cols)
            return

        # Measured meter: green [0..9), yellow [9..12), red [12..14) as independent segments
        c_green = curses.color_pair(2) if has_c else curses.A_BOLD
        c_yellow = curses.color_pair(3) if has_c else curses.A_BOLD
        c_red = curses.color_pair(4) if has_c else curses.A_BOLD
        _put(self.win, y, x, "[", 0, rows, cols)
        g_end = min(filled, 9)
        if g_end > 0:
            _put(self.win, y, x + 1, "█" * g_end, c_green, rows, cols)
        if filled > 9:
            y_end = min(filled, 12)
            _put(self.win, y, x + 1 + 9, "█" * (y_end - 9), c_yellow, rows, cols)
        if filled > 12:
            _put(self.win, y, x + 1 + 12, "█" * (filled - 12), c_red, rows, cols)
        if filled < w:
            _put(self.win, y, x + 1 + filled, "·" * (w - filled), dim, rows, cols)
        _put(self.win, y, x + 1 + w, "]", 0, rows, cols)

    def _mixer_detail_line(self, kind: str, idx: int) -> str:
        if kind == "midi" and 0 <= idx < len(self.song.tracks):
            t = self.song.tracks[idx]
            tm = t.mix
            cc = model.extract_track_initial_cc(t)
            cc7_s = f"CC7={cc['cc7']}" if cc["cc7"] is not None else "CC7=--"
            cc10_s = f"CC10={cc['cc10']}" if cc["cc10"] is not None else "CC10=--"
            cc91_s = f"{tm.reverb_send}" if tm.reverb_send is not None else (
                f"{cc['cc91']}*" if cc["cc91"] is not None else "--"
            )
            cc93_s = f"{tm.chorus_send}" if tm.chorus_send is not None else (
                f"{cc['cc93']}*" if cc["cc93"] is not None else "--"
            )
            nm = t.memo_text()[:10]
            return (
                f"SEL TRK{idx + 1:>2} {nm} VOL {tm.gain_db:+.1f}dB({cc7_s}) "
                f"PAN {mixer_mod.fmt_pan(tm.pan)}({cc10_s}) "
                f"REV {cc91_s} CHO {cc93_s}"
            )
        if kind == "audio" and 0 <= idx < len(self.song.audio_tracks):
            at = self.song.audio_tracks[idx]
            nm = at.name[:12]
            return (
                f"SEL A{idx + 1} {nm} VOL {at.gain_db:+.1f}dB "
                f"PAN {mixer_mod.fmt_pan(at.pan)} "
                f"EQ {at.eq.low_db:+.1f}/{at.eq.mid_db:+.1f}/{at.eq.high_db:+.1f}dB "
                f"(REV/CHO --)"
            )
        mm = self.song.master_mix
        return (
            f"SEL MASTER  VOL {mm.gain_db:+.1f}dB  "
            f"EQ {mm.eq.low_db:+.1f}/{mm.eq.mid_db:+.1f}/{mm.eq.high_db:+.1f}dB "
            f"(200Hz/1kHz/4kHz)"
        )

    def _draw_mixer_row(self, y: int, rows: int, cols: int,
                        row_idx: int, kind: str, idx: int,
                        *, is_playing: bool, meters: dict, measured_midi: bool) -> None:
        sel = (row_idx == self.mixer_row)
        row_attr = curses.A_BOLD if sel else 0
        if kind == "midi":
            t = self.song.tracks[idx]
            tm = t.mix
            lbl = f"{idx + 1:>3}"
            name = _pad_cols(t.memo_text() or (f"CH{t.ch_no + 1}" if t.ch_no >= 0 else "---"), 9)
            if t.solo and t.muted:
                ms = "S-MT"
            elif t.solo:
                ms = "SOLO"
            elif t.muted:
                ms = "MUTE"
            else:
                ms = "PLAY"
            gain_db = float(tm.gain_db)
            pan_s = f"{mixer_mod.fmt_pan(float(tm.pan)):>4}"
            eq = tm.eq
            rev_s = f"{tm.reverb_send:>3}" if tm.reverb_send is not None else " --"
            cho_s = f"{tm.chorus_send:>3}" if tm.chorus_send is not None else " --"
            peak_db = float(meters["midi"].get(idx, mixer_mod.METER_FLOOR_DB))
            bar_meas = measured_midi
        elif kind == "audio":
            at = self.song.audio_tracks[idx]
            lbl = f"A{idx + 1}"
            lbl = f"{lbl:>3}"
            name = _pad_cols(at.name or f"Audio{idx + 1}", 9)
            if at.solo and at.muted:
                ms = "S-MT"
            elif at.solo:
                ms = "SOLO"
            elif at.muted:
                ms = "MUTE"
            else:
                ms = "PLAY"
            gain_db = float(at.gain_db)
            pan_s = f"{mixer_mod.fmt_pan(float(at.pan)):>4}"
            eq = at.eq
            rev_s = " --"
            cho_s = " --"
            peak_db = float(meters["audio"].get(idx, mixer_mod.METER_FLOOR_DB))
            bar_meas = True
        else:
            mm = self.song.master_mix
            lbl = "MST"
            name = _pad_cols("MASTER", 9)
            ms = "----"
            gain_db = float(mm.gain_db)
            pan_s = " ---"
            eq = mm.eq
            rev_s = " --"
            cho_s = " --"
            ml, mr = meters.get("master", (mixer_mod.METER_FLOOR_DB, mixer_mod.METER_FLOOR_DB))
            peak_db = float(max(ml, mr))
            bar_meas = True

        prefix = f" {lbl} {name} {ms:4}"
        _put(self.win, y, 0, prefix, (curses.A_REVERSE if sel else 0), rows, cols)
        self._draw_mixer_bar(
            y, 20, rows, cols,
            gain_db=gain_db, is_playing=is_playing,
            peak_db=peak_db, measured=bar_meas,
        )

        # Numeric columns aligned to header (cols 37..72)
        def _fld_attr(fname: str) -> int:
            if sel and self.mixer_field == fname:
                return curses.A_REVERSE | curses.A_BOLD
            return row_attr

        _put(self.win, y, 37, f"{gain_db:+5.1f}", _fld_attr("vol"), rows, cols)
        _put(self.win, y, 43, pan_s, _fld_attr("pan"), rows, cols)
        _put(self.win, y, 48, f"{float(eq.low_db):+5.1f}", _fld_attr("low"), rows, cols)
        _put(self.win, y, 54, f"{float(eq.mid_db):+5.1f}", _fld_attr("mid"), rows, cols)
        _put(self.win, y, 60, f"{float(eq.high_db):+5.1f}", _fld_attr("hi"), rows, cols)
        _put(self.win, y, 66, rev_s, _fld_attr("rev"), rows, cols)
        _put(self.win, y, 70, cho_s, _fld_attr("cho"), rows, cols)

    def _draw_mixer_screen(self, rows, cols):
        self._mixer_fix_cursor()
        song = self.song
        n_ch = self._mixer_total_channel_rows()
        list_top = 3
        list_h = max(1, rows - 7)  # y=3..rows-5 (18 rows on 80x25)
        total_pages = max(1, (n_ch + list_h - 1) // list_h)
        kind_cur, idx_cur = self._mixer_row_kind(self.mixer_row)
        if kind_cur != "master":
            self.mixer_page = self.mixer_row // list_h
        self.mixer_page = max(0, min(self.mixer_page, total_pages - 1))

        # Row 0: Reverse title bar with [M1/2]
        title = (song.title_text() or "(no title)") + (" *" if self.dirty else "")
        page_tag = f" [M{self.mixer_page + 1}/{total_pages}] "
        right = f"TB:{song.time_base} TEMPO:{model.format_tempo(song.tempo)}{page_tag}"
        _put(self.win, 0, 0, f" RCM98 MIXER  {title}", curses.A_REVERSE, rows, cols)
        _put(self.win, 0, max(0, cols - len(right) - 1), right, curses.A_REVERSE, rows, cols)

        # Row 1: Output / transport / meter mode
        has_ret = self.player.has_audio_return()
        out_name = self.player.synth_manager.active_short_label or "null"
        ret_tag = "RET" if has_ret else "EST"
        state = self.player.state.upper()
        is_playing = (self.player.state == "playing")
        mode_tag = (
            ("METER[MEAS]" if has_ret else "METER[EST]")
            if is_playing
            else "FADER"
        )
        info = f" OUT:{out_name}[{ret_tag}] {state} MODE:{mode_tag} EQ:200/1k/4k"
        _put(self.win, 1, 0, info, 0, rows, cols)

        # Row 2: Column header
        hdr = " TRK NAME      M/S  FADER / METER    VOL   PAN  LOW   MID   HI   REV CHO"
        _put(self.win, 2, 0, hdr, curses.A_BOLD, rows, cols)

        meters = self.player.audio_engine.get_meters() if is_playing else {
            "measured": has_ret, "midi": {}, "audio": {},
            "master": (mixer_mod.METER_FLOOR_DB, mixer_mod.METER_FLOOR_DB),
        }
        start = self.mixer_page * list_h
        for vi in range(list_h):
            ri = start + vi
            if ri >= n_ch:
                break
            rk, ridx = self._mixer_row_kind(ri)
            self._draw_mixer_row(
                list_top + vi, rows, cols, ri, rk, ridx,
                is_playing=is_playing, meters=meters, measured_midi=has_ret,
            )

        # Fixed MASTER section
        sep_y = rows - 4
        mst_y = rows - 3
        sep_lbl = "----MASTER"
        sep_fill = "-" * max(0, cols - len(sep_lbl) - 1)
        sep_attr = (curses.A_BOLD | curses.color_pair(1)) if curses.has_colors() else curses.A_BOLD
        _put(self.win, sep_y, 0, sep_lbl + sep_fill, sep_attr, rows, cols)
        self._draw_mixer_row(
            mst_y, rows, cols, self._mixer_master_row(), "master", 0,
            is_playing=is_playing, meters=meters, measured_midi=has_ret,
        )

        # Row rows-2: transient status or rich selected-row detail
        detail = (
            self.status
            if (self._input is not None or self._menu is not None or time.monotonic() < self._mixer_status_until)
            else self._mixer_detail_line(kind_cur, idx_cur)
        )
        _put(self.win, rows - 2, 0, " " + (detail or ""),
             curses.color_pair(3) if curses.has_colors() else 0, rows, cols)
        _put(self.win, rows - 1, 0, " " + HELP_MIXER, curses.A_DIM, rows, cols)

    def _mixer_nudge(self, sign: int, big: bool) -> None:
        kind, idx = self._mixer_row_kind(self.mixer_row)
        fld = self.mixer_field
        label = f"mixer {kind} {idx + 1} {fld}"
        self._push_undo(label)
        if kind == "midi":
            tr = self.song.tracks[idx]
            obj_gain, obj_pan, obj_eq = tr.mix, tr.mix, tr.mix.eq
            if fld == "vol":
                step = 3.0 if big else 0.5
                obj_gain.gain_db = round(max(-60.0, min(12.0, obj_gain.gain_db + sign * step)), 1)
                msg = f"TRK{idx + 1} VOL -> {obj_gain.gain_db:+.1f}dB"
            elif fld == "pan":
                step = 0.25 if big else 0.05
                obj_pan.pan = round(max(-1.0, min(1.0, obj_pan.pan + sign * step)), 2)
                msg = f"TRK{idx + 1} PAN -> {mixer_mod.fmt_pan(obj_pan.pan)}"
            elif fld in ("low", "mid", "hi"):
                attr = {"low": "low_db", "mid": "mid_db", "hi": "high_db"}[fld]
                step = 3.0 if big else 1.0
                nv = round(max(-12.0, min(12.0, getattr(obj_eq, attr) + sign * step)), 1)
                setattr(obj_eq, attr, nv)
                msg = f"TRK{idx + 1} {fld.upper()} -> {nv:+.1f}dB"
            elif fld == "rev":
                step = 24 if big else 8
                cur = 40 if tr.mix.reverb_send is None else tr.mix.reverb_send
                tr.mix.reverb_send = max(0, min(127, cur + sign * step))
                msg = f"TRK{idx + 1} REV -> {tr.mix.reverb_send}"
            elif fld == "cho":
                step = 24 if big else 8
                cur = 0 if tr.mix.chorus_send is None else tr.mix.chorus_send
                tr.mix.chorus_send = max(0, min(127, cur + sign * step))
                msg = f"TRK{idx + 1} CHO -> {tr.mix.chorus_send}"
            else:
                self.undo_stack.undo(self.song)
                return
        elif kind == "audio":
            at = self.song.audio_tracks[idx]
            if fld == "vol":
                step = 3.0 if big else 0.5
                at.gain_db = round(max(-60.0, min(12.0, at.gain_db + sign * step)), 1)
                msg = f"A{idx + 1} VOL -> {at.gain_db:+.1f}dB"
            elif fld == "pan":
                step = 0.25 if big else 0.05
                at.pan = round(max(-1.0, min(1.0, at.pan + sign * step)), 2)
                msg = f"A{idx + 1} PAN -> {mixer_mod.fmt_pan(at.pan)}"
            elif fld in ("low", "mid", "hi"):
                attr = {"low": "low_db", "mid": "mid_db", "hi": "high_db"}[fld]
                step = 3.0 if big else 1.0
                nv = round(max(-12.0, min(12.0, getattr(at.eq, attr) + sign * step)), 1)
                setattr(at.eq, attr, nv)
                msg = f"A{idx + 1} {fld.upper()} -> {nv:+.1f}dB"
            else:
                self.undo_stack.undo(self.song)
                return
        else:
            mm = self.song.master_mix
            if fld == "vol":
                step = 3.0 if big else 0.5
                mm.gain_db = round(max(-60.0, min(12.0, mm.gain_db + sign * step)), 1)
                msg = f"MASTER VOL -> {mm.gain_db:+.1f}dB"
            elif fld in ("low", "mid", "hi"):
                attr = {"low": "low_db", "mid": "mid_db", "hi": "high_db"}[fld]
                step = 3.0 if big else 1.0
                nv = round(max(-12.0, min(12.0, getattr(mm.eq, attr) + sign * step)), 1)
                setattr(mm.eq, attr, nv)
                msg = f"MASTER {fld.upper()} -> {nv:+.1f}dB"
            else:
                self.undo_stack.undo(self.song)
                return
        self.dirty = True
        self.status = msg
        self._mixer_status_until = time.monotonic() + 2.0

    def _mixer_reset(self, *, whole_channel: bool) -> None:
        kind, idx = self._mixer_row_kind(self.mixer_row)
        fld = self.mixer_field
        self._push_undo(f"mixer reset {kind}")
        if kind == "midi":
            tr = self.song.tracks[idx]
            if whole_channel:
                tr.mix = model.TrackMix()
                msg = f"TRK{idx + 1} MIX reset"
            elif fld == "vol":
                tr.mix.gain_db = 0.0
                msg = f"TRK{idx + 1} VOL -> +0.0dB"
            elif fld == "pan":
                tr.mix.pan = 0.0
                msg = f"TRK{idx + 1} PAN -> C"
            elif fld == "low":
                tr.mix.eq.low_db = 0.0
                msg = f"TRK{idx + 1} LOW -> +0.0dB"
            elif fld == "mid":
                tr.mix.eq.mid_db = 0.0
                msg = f"TRK{idx + 1} MID -> +0.0dB"
            elif fld == "hi":
                tr.mix.eq.high_db = 0.0
                msg = f"TRK{idx + 1} HI -> +0.0dB"
            elif fld == "rev":
                tr.mix.reverb_send = None
                msg = f"TRK{idx + 1} REV -> song"
            else:
                tr.mix.chorus_send = None
                msg = f"TRK{idx + 1} CHO -> song"
        elif kind == "audio":
            at = self.song.audio_tracks[idx]
            if whole_channel:
                at.gain_db = 0.0
                at.pan = 0.0
                at.eq = model.Eq3Band()
                msg = f"A{idx + 1} MIX reset"
            elif fld == "vol":
                at.gain_db = 0.0
                msg = f"A{idx + 1} VOL -> +0.0dB"
            elif fld == "pan":
                at.pan = 0.0
                msg = f"A{idx + 1} PAN -> C"
            elif fld == "low":
                at.eq.low_db = 0.0
                msg = f"A{idx + 1} LOW -> +0.0dB"
            elif fld == "mid":
                at.eq.mid_db = 0.0
                msg = f"A{idx + 1} MID -> +0.0dB"
            else:
                at.eq.high_db = 0.0
                msg = f"A{idx + 1} HI -> +0.0dB"
        else:
            mm = self.song.master_mix
            if whole_channel:
                self.song.master_mix = model.MasterMix()
                msg = "MASTER MIX reset"
            elif fld == "vol":
                mm.gain_db = 0.0
                msg = "MASTER VOL -> +0.0dB"
            elif fld == "low":
                mm.eq.low_db = 0.0
                msg = "MASTER LOW -> +0.0dB"
            elif fld == "mid":
                mm.eq.mid_db = 0.0
                msg = "MASTER MID -> +0.0dB"
            else:
                mm.eq.high_db = 0.0
                msg = "MASTER HI -> +0.0dB"
        self.dirty = True
        self.status = msg
        self._mixer_status_until = time.monotonic() + 2.0

    def _mixer_cur_field_str(self, kind: str, idx: int, fld: str) -> str:
        if kind == "midi":
            tm = self.song.tracks[idx].mix
            if fld == "vol":
                return f"{tm.gain_db:.1f}"
            if fld == "pan":
                return mixer_mod.fmt_pan(tm.pan)
            if fld == "low":
                return f"{tm.eq.low_db:.1f}"
            if fld == "mid":
                return f"{tm.eq.mid_db:.1f}"
            if fld == "hi":
                return f"{tm.eq.high_db:.1f}"
            if fld == "rev":
                return "" if tm.reverb_send is None else str(tm.reverb_send)
            return "" if tm.chorus_send is None else str(tm.chorus_send)
        if kind == "audio":
            at = self.song.audio_tracks[idx]
            if fld == "vol":
                return f"{at.gain_db:.1f}"
            if fld == "pan":
                return mixer_mod.fmt_pan(at.pan)
            if fld == "low":
                return f"{at.eq.low_db:.1f}"
            if fld == "mid":
                return f"{at.eq.mid_db:.1f}"
            return f"{at.eq.high_db:.1f}"
        mm = self.song.master_mix
        if fld == "vol":
            return f"{mm.gain_db:.1f}"
        if fld == "low":
            return f"{mm.eq.low_db:.1f}"
        if fld == "mid":
            return f"{mm.eq.mid_db:.1f}"
        return f"{mm.eq.high_db:.1f}"

    def _handle_mixer_key(self, key):
        rows, _cols = self.win.getmaxyx()
        list_h = max(1, rows - 7)
        n_ch = self._mixer_total_channel_rows()
        total_pages = max(1, (n_ch + list_h - 1) // list_h)
        max_row = self._mixer_master_row()
        if key in (ord("m"), ord("M")):
            self.player.play(0)
            self.status = "PLAY"
            self._mixer_status_until = time.monotonic() + 1.5
            return
        if key in (ord("p"), ord("P")):
            self._play_from_measure(self.measure_idx)
            self._mixer_status_until = time.monotonic() + 1.5
            return
        if key in (27, 9):  # Esc / Tab -> back to track screen
            self.screen = "track"
            self.status = "TRACK SCREEN"
            return
        if key == curses.KEY_DOWN:
            self.mixer_row = min(max_row, self.mixer_row + 1)
            self._mixer_fix_cursor()
            return
        if key == curses.KEY_UP:
            self.mixer_row = max(0, self.mixer_row - 1)
            self._mixer_fix_cursor()
            return
        if key in (curses.KEY_NPAGE, 14):  # PgDn / Ctrl+N
            self.mixer_page = min(total_pages - 1, self.mixer_page + 1)
            target = self.mixer_page * list_h
            if target < n_ch:
                self.mixer_row = target
                self._mixer_fix_cursor()
            return
        if key in (curses.KEY_PPAGE, 2):  # PgUp / Ctrl+B
            self.mixer_page = max(0, self.mixer_page - 1)
            target = self.mixer_page * list_h
            if target < n_ch:
                self.mixer_row = target
                self._mixer_fix_cursor()
            return
        kind, idx = self._mixer_row_kind(self.mixer_row)
        valid = self._mixer_valid_fields(kind)
        if key == curses.KEY_RIGHT:
            fi = valid.index(self.mixer_field) if self.mixer_field in valid else 0
            self.mixer_field = valid[(fi + 1) % len(valid)]
            return
        if key == curses.KEY_LEFT:
            fi = valid.index(self.mixer_field) if self.mixer_field in valid else 0
            self.mixer_field = valid[(fi - 1) % len(valid)]
            return
        if key in (ord("+"), ord("=")):
            self._mixer_nudge(1, False)
            return
        if key in (ord("-"), ord("_")):
            self._mixer_nudge(-1, False)
            return
        if key == ord(">"):
            self._mixer_nudge(1, True)
            return
        if key == ord("<"):
            self._mixer_nudge(-1, True)
            return
        if key == ord("r"):
            self._mixer_reset(whole_channel=False)
            return
        if key == ord("R"):
            self._mixer_reset(whole_channel=True)
            return
        if key in (ord("t"), ord("T")):
            if kind == "midi":
                t = self.song.tracks[idx]
                self._push_undo(f"mixer mute TRK{idx + 1}")
                t.mode ^= 1
                if self.player.state == "playing":
                    self.player.sync_mute_solo()
                self.dirty = True
                self.status = f"TRK{idx + 1} {'MUTE' if t.muted else 'PLAY'}"
                self._mixer_status_until = time.monotonic() + 2.0
            elif kind == "audio":
                at = self.song.audio_tracks[idx]
                self._push_undo(f"mixer mute A{idx + 1}")
                at.muted = not at.muted
                if self.player.state == "playing":
                    self.player.sync_mute_solo()
                self.dirty = True
                self.status = f"A{idx + 1} {'MUTE' if at.muted else 'PLAY'}"
                self._mixer_status_until = time.monotonic() + 2.0
            return
        if key == 32:  # Space -> SOLO
            if kind == "midi":
                t = self.song.tracks[idx]
                self._push_undo(f"mixer solo TRK{idx + 1}")
                t.solo = not t.solo
                if self.player.state == "playing":
                    self.player.sync_mute_solo()
                self.dirty = True
                self.status = f"TRK{idx + 1} {'SOLO ON' if t.solo else 'SOLO OFF'}"
                self._mixer_status_until = time.monotonic() + 2.0
            elif kind == "audio":
                at = self.song.audio_tracks[idx]
                self._push_undo(f"mixer solo A{idx + 1}")
                at.solo = not at.solo
                if self.player.state == "playing":
                    self.player.sync_mute_solo()
                self.dirty = True
                self.status = f"A{idx + 1} {'SOLO ON' if at.solo else 'SOLO OFF'}"
                self._mixer_status_until = time.monotonic() + 2.0
            return
        if key in (curses.KEY_ENTER, 10, 13):
            buf = self._mixer_cur_field_str(kind, idx, self.mixer_field)
            self._start_input("mix_val", buf=buf, mix_kind=kind, mix_idx=idx, mix_field=self.mixer_field)
            return
        if 32 <= key < 127 and chr(key) in "0123456789.lLrRcC":
            self._start_input("mix_val", buf=chr(key), mix_kind=kind, mix_idx=idx, mix_field=self.mixer_field)
            return

    # -- GSD / CM6 Control-File Editor (Option 1 + Bake-to-Track) ---------
    _GSD_PART_COLS = [
        ("rx_ch", "CH", 0, 16),
        ("bank_msb", "BNK", 0, 127),
        ("program", "PRG", 0, 127),
        ("volume", "VOL", 0, 127),
        ("pan", "PAN", 0, 127),
        ("reverb", "REV", 0, 127),
        ("chorus", "CHO", 0, 127),
        ("bend", "BND", 0, 24),
        ("voice_reserve", "RSV", 0, 24),
        ("rhythm_mode", "MODE", 0, 2),
    ]
    _GSD_DETAIL_FIELDS = [
        ("key_shift", "Key Shift (semis)", -24, 24),
        ("mono_poly", "Mono(0) / Poly(1)", 0, 1),
        ("assign_mode", "Assign Mode (0-2)", 0, 2),
        ("rhythm_mode", "Rhythm Mode (0:OFF 1:M1 2:M2)", 0, 2),
        ("vel_depth", "Velocity Sense Depth", 0, 127),
        ("vel_offset", "Velocity Sense Offset", 0, 127),
        ("key_low", "Key Range Low (0-127)", 0, 127),
        ("key_high", "Key Range High (0-127)", 0, 127),
        ("cc1", "CC1 Controller #", 0, 127),
        ("cc2", "CC2 Controller #", 0, 127),
        ("vib_rate", "Vibrato Rate (-50..+50)", -50, 50),
        ("vib_depth", "Vibrato Depth (-50..+50)", -50, 50),
        ("vib_delay", "Vibrato Delay (-50..+50)", -50, 50),
        ("tvf_cutoff", "TVF Cutoff (-50..+50)", -50, 50),
        ("tvf_res", "TVF Resonance (-50..+50)", -50, 50),
        ("env_attack", "Env Attack (-50..+50)", -50, 50),
        ("env_decay", "Env Decay (-50..+50)", -50, 50),
        ("env_release", "Env Release (-50..+50)", -50, 50),
    ]
    _GSD_SYS_FIELDS = [
        ("master_vol", "Master Volume", 0, 127),
        ("master_key", "Master Key Shift", -24, 24),
        ("master_pan", "Master Pan (64=C)", 1, 127),
        ("rev_macro", "Reverb Macro (0-7)", 0, 7),
        ("rev_char", "Reverb Character", 0, 7),
        ("rev_pre_lpf", "Reverb Pre-LPF", 0, 7),
        ("rev_level", "Reverb Level", 0, 127),
        ("rev_time", "Reverb Time", 0, 127),
        ("rev_delay_fb", "Reverb Delay FB", 0, 127),
        ("rev_send_cho", "Reverb Send->Chorus", 0, 127),
        ("cho_macro", "Chorus Macro (0-7)", 0, 7),
        ("cho_pre_lpf", "Chorus Pre-LPF", 0, 7),
        ("cho_level", "Chorus Level", 0, 127),
        ("cho_fb", "Chorus Feedback", 0, 127),
        ("cho_delay", "Chorus Delay", 0, 127),
        ("cho_rate", "Chorus Rate", 0, 127),
        ("cho_depth", "Chorus Depth", 0, 127),
        ("cho_send_rev", "Chorus Send->Reverb", 0, 127),
    ]
    _GSD_DRUM_COLS = [
        ("level", "LVL", 0, 127),
        ("pan", "PAN", 0, 127),
        ("reverb", "REV", 0, 127),
        ("chorus", "CHO", 0, 127),
    ]
    _CM6_PART_COLS = [
        ("midi_ch", "CH", 0, 16),
        ("grp", "GRP", 0, 3),
        ("num", "NUM", 0, 63),
        ("level", "LVL", 0, 100),
        ("pan", "PAN", 0, 14),
        ("bend", "BND", 0, 24),
        ("reverb_on", "REV", 0, 1),
        ("key_shift", "KEY", -24, 24),
        ("partial_reserve", "RSV", 0, 32),
    ]
    _CM6_SYS_FIELDS = [
        ("comment", "Comment (64B)", 0, 0),
        ("master_tune", "Master Tune (0-127)", 0, 127),
        ("master_vol", "Master Volume (0-100)", 0, 100),
        ("rev_mode", "Reverb Mode (0-3)", 0, 3),
        ("rev_time", "Reverb Time (0-7)", 0, 7),
        ("rev_level", "Reverb Level (0-7)", 0, 7),
    ]
    _CM6_RHY_COLS = [
        ("timbre", "TIM", 0, 127),
        ("level", "LVL", 0, 100),
        ("pan", "PAN", 0, 14),
        ("reverb_on", "REV", 0, 1),
    ]
    _CM6_PCM_COLS = [
        ("midi_ch", "CH", 0, 16),
        ("grp", "GRP", 0, 1),
        ("num", "NUM", 0, 127),
        ("level", "LVL", 0, 100),
        ("pan", "PAN", 0, 127),
        ("bend", "BND", 0, 24),
        ("reverb_on", "REV", 0, 1),
        ("key_shift", "KEY", -12, 12),
        ("partial_reserve", "RSV", 0, 32),
    ]

    def _sync_ctrl_state(self, refresh_player=True):
        format_ctrl.sync_ctrl_to_song(self.song)
        self.song_is_mt32 = bool(self.song.ctrl_sysex.get("CM6"))
        self.player.song_kind = mt32gm.song_kind(self.song)
        if refresh_player and self.player.state != "playing":
            self.player.refresh()

    def _open_ctrl_editor(self, kind):
        k = "CM6" if str(kind).upper() == "CM6" else "GSD"
        existed = k in self.song.ctrl_raw
        format_ctrl.ensure_ctrl_buffer(self.song, k)
        self._sync_ctrl_state(refresh_player=not existed)
        self._ctrl = {
            "kind": k,
            "tab": 0,
            "row": 0,
            "col": 0,
            "part_idx": 0,
            "scroll": 0,
            "drum_map": 0,
        }
        self.screen = "ctrl_edit"
        if existed:
            nm = self.song.ctrl_names.get(k, b"").decode("cp932", errors="replace").strip()
            self.status = f"{k} EDITOR: {nm or k} (B:Bake to Track, W:Save)"
        else:
            self.dirty = True
            self.status = f"Created Init {k} template (W:Save, F6:Save As, B:Bake)"

    def _ctrl_send_live_sysex(self, sx):
        if sx is None:
            return
        if self.player.has_audio_return():
            return
        try:
            self.player.backend.send_sysex(sx)
        except Exception:
            pass

    def _ctrl_apply_gsd_part(self, pi, **kwargs):
        raw = self.song.ctrl_raw.get("GSD")
        if raw is None:
            return
        self._push_undo(f"GSD P{pi + 1}")
        changed = format_ctrl.gsd_set_part(raw, pi, **kwargs)
        if not changed:
            self.undo_stack.undo(self.song)
            return
        self.song.ctrl_dirty["GSD"] = True
        self.dirty = True
        self._sync_ctrl_state()
        for f in changed:
            self._ctrl_send_live_sysex(format_ctrl.gsd_dt1_for_part(raw, pi, f))
        p = format_ctrl.gsd_get_part(raw, pi)
        summary = " ".join(f"{f}={p.get(f)}" for f in changed)
        self.status = f"GSD P{pi + 1}: {summary}"

    def _ctrl_apply_cm6_part(self, pi, **kwargs):
        raw = self.song.ctrl_raw.get("CM6")
        if raw is None:
            return
        self._push_undo(f"CM6 P{pi + 1}")
        changed = format_ctrl.cm6_set_part(raw, pi, **kwargs)
        if not changed:
            self.undo_stack.undo(self.song)
            return
        self.song.ctrl_dirty["CM6"] = True
        self.dirty = True
        self._sync_ctrl_state()
        self._ctrl_send_live_sysex(format_ctrl.cm6_dt1_for_part(raw, pi))
        if "midi_ch" in changed or "partial_reserve" in changed:
            self._ctrl_send_live_sysex(format_ctrl.cm6_dt1_for_system(raw))
        p = format_ctrl.cm6_get_part(raw, pi)
        summary = " ".join(f"{f}={p.get(f)}" for f in changed)
        self.status = f"CM6 {p['label']}: {summary}"

    @staticmethod
    def _fmt_gs_pan(pan):
        v = int(pan)
        if v == 0:
            return "RND"
        if v == 64:
            return " C "
        return f"L{64 - v:<2}" if v < 64 else f"R{v - 64:<2}"

    @staticmethod
    def _fmt_mt_pan(pan):
        v = int(pan)
        if v == 7:
            return " C "
        return f"R{7 - v:<2}" if v < 7 else f"L{v - 7:<2}"

    def _ctrl_audition(self):
        st = self._ctrl
        if st is None:
            return
        ck = st["kind"]
        raw = self.song.ctrl_raw.get(ck)
        if raw is None:
            return
        if ck == "GSD":
            pi = st["part_idx"] if st["tab"] == 1 else (st["row"] if st["tab"] == 0 else 0)
            p = format_ctrl.gsd_get_part(raw, pi)
            ch = format_ctrl.gsd_part_to_ch(pi)
            if st["tab"] == 3:
                note = 27 + max(0, min(81, st["row"]))
                self.player.play_note(mt32gm.DRUM_CHANNEL, note, 105, dur=0.3)
                self.status = f"AUDITION DRUM note={note} ({GM_DRUM_NAMES.get(note, '')})"
                return
            note = 36 if ch == mt32gm.DRUM_CHANNEL else 60
            self.player.play_note(ch, note, 100, dur=0.35, program=p["program"])
            self.status = f"AUDITION GSD P{pi + 1} CH{ch + 1} PRG:{p['program']}"
        else:
            pi = max(0, min(8, st["row"] if st["tab"] == 0 else st["part_idx"]))
            p = format_ctrl.cm6_get_part(raw, pi)
            ch = 9 if pi == 8 else (p["midi_ch"] if 0 <= p["midi_ch"] < 16 else pi)
            if st["tab"] == 2:
                note = 24 + st["row"]
                self.player.play_note(mt32gm.DRUM_CHANNEL, note, 100, dur=0.3)
                self.status = f"AUDITION CM6 RHY note={note}"
                return
            raw_prog = p["program"]
            send_prog = (
                mt32gm.map_program(ch, raw_prog)
                if (self.player.gm_translate and raw_prog is not None)
                else raw_prog
            )
            note = 36 if ch == mt32gm.DRUM_CHANNEL else 60
            self.player.play_note(ch, note, 100, dur=0.35, program=send_prog)
            self.status = f"AUDITION CM6 {p['label']} CH{ch + 1} {p['timbre_name']}"

    def _draw_ctrl_editor(self, rows, cols):
        st = self._ctrl
        if st is None:
            return
        ck = st["kind"]
        raw = self.song.ctrl_raw.get(ck)
        if raw is None:
            return
        nm = self.song.ctrl_names.get(ck, b"").decode("cp932", errors="replace").strip() or ck
        mark = "*" if self.song.ctrl_dirty.get(ck) else ""
        tab = st["tab"]
        if ck == "GSD":
            tabs = ["1:PARTS", "2:DETAIL", "3:SYS/FX", "4:DRUM"]
            rsv = format_ctrl.gsd_voice_reserve_total(raw)
            rsv_max = 24
        else:
            tabs = ["1:PARTS", "2:SYS", "3:RHY", "4:MEM", "5:PCM"]
            rsv = format_ctrl.cm6_partial_reserve_total(raw)
            rsv_max = 32

        tab_s = " ".join(f"[{t}]" if i == tab else f" {t} " for i, t in enumerate(tabs))
        top_l = f" {ck} [{nm}{mark}] {tab_s}"
        top_r = f" RSV:{rsv}/{rsv_max} "
        pad = max(0, cols - len(top_l) - len(top_r))
        _put(self.win, 0, 0, top_l + " " * pad + top_r,
             curses.A_REVERSE | (curses.color_pair(2) if (rsv > rsv_max and curses.has_colors()) else 0),
             rows, cols)

        body_top = 2
        body_h = max(1, rows - 2 - body_top)

        if ck == "GSD":
            if tab == 0:
                hdr = " PRT  CH BNK PRG INSTRUMENT         VOL PAN REV CHO BND RSV MODE"
                _put(self.win, 1, 0, hdr, curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(15, st["row"]))
                st["col"] = max(0, min(len(self._GSD_PART_COLS) - 1, st["col"]))
                st["part_idx"] = st["row"]
                for pi in range(min(16, body_h)):
                    p = format_ctrl.gsd_get_part(raw, pi)
                    y = body_top + pi
                    is_d = (pi == 9)
                    iname = drum_kit_name(p["program"]) if is_d else GM_NAMES[p["program"] & 0x7F]
                    ch_s = "OFF" if p["rx_ch"] >= 16 else f"{p['rx_ch'] + 1:>2}"
                    mode_s = format_ctrl.GSD_RHYTHM_MODES[p["rhythm_mode"]]
                    cells = [
                        f"{ch_s:>3}",
                        f"{p['bank_msb']:>3}",
                        f"{p['program']:>3}",
                        f"{p['volume']:>3}",
                        f"{self._fmt_gs_pan(p['pan']):>3}",
                        f"{p['reverb']:>3}",
                        f"{p['chorus']:>3}",
                        f"±{p['bend']:<2}",
                        f"{p['voice_reserve']:>3}",
                        f"{mode_s:<4}",
                    ]
                    x = 0
                    lbl = f" P{pi + 1:<2} "
                    row_attr = curses.A_BOLD if pi == st["row"] else 0
                    _put(self.win, y, x, lbl, row_attr, rows, cols)
                    x += len(lbl)
                    for ci, txt in enumerate(cells):
                        if ci == 3:
                            nm_txt = f"{_clip_cols(iname, 18):<18} "
                            _put(self.win, y, x, nm_txt, row_attr, rows, cols)
                            x += 19
                        c_attr = curses.A_REVERSE if (pi == st["row"] and ci == st["col"]) else row_attr
                        _put(self.win, y, x, txt, c_attr, rows, cols)
                        x += len(txt)
                        _put(self.win, y, x, " ", row_attr, rows, cols)
                        x += 1
            elif tab == 1:
                pi = max(0, min(15, st["part_idx"]))
                p = format_ctrl.gsd_get_part(raw, pi)
                iname = drum_kit_name(p["program"]) if pi == 9 else GM_NAMES[p["program"] & 0x7F]
                _put(self.win, 1, 0,
                     f" PART P{pi + 1} (CH{pi + 1}) [{iname[:24]}]  ([/]:prev/next part)",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(len(self._GSD_DETAIL_FIELDS) - 1, st["row"]))
                start = max(0, min(st["row"] - body_h + 1, len(self._GSD_DETAIL_FIELDS) - body_h))
                start = max(0, start)
                for vi in range(min(body_h, len(self._GSD_DETAIL_FIELDS) - start)):
                    fi = start + vi
                    key, label, _lo, _hi = self._GSD_DETAIL_FIELDS[fi]
                    val = p[key]
                    if key == "mono_poly":
                        disp = f"{val} ({'POLY' if val else 'MONO'})"
                    elif key == "rhythm_mode":
                        disp = f"{val} ({format_ctrl.GSD_RHYTHM_MODES[val]})"
                    elif key == "assign_mode":
                        disp = f"{val} ({format_ctrl.GSD_ASSIGN_MODES[val]})"
                    else:
                        disp = f"{val:+d}" if _lo < 0 else str(val)
                    attr = curses.A_REVERSE if fi == st["row"] else 0
                    _put(self.win, body_top + vi, 0, f"  {label:<32} : {disp:<16}", attr, rows, cols)
            elif tab == 2:
                sys_p = format_ctrl.gsd_get_system(raw)
                rev_nm = format_ctrl.GSD_REVERB_MACROS[sys_p["rev_macro"]]
                cho_nm = format_ctrl.GSD_CHORUS_MACROS[sys_p["cho_macro"]]
                _put(self.win, 1, 0,
                     f" SYSTEM / MASTER / FX   Rev:{rev_nm}  Cho:{cho_nm}",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(len(self._GSD_SYS_FIELDS) - 1, st["row"]))
                for vi in range(min(body_h, len(self._GSD_SYS_FIELDS))):
                    key, label, lo, _hi = self._GSD_SYS_FIELDS[vi]
                    val = sys_p[key]
                    extra = ""
                    if key == "rev_macro":
                        extra = f" ({format_ctrl.GSD_REVERB_MACROS[val]})"
                    elif key == "cho_macro":
                        extra = f" ({format_ctrl.GSD_CHORUS_MACROS[val]})"
                    disp = (f"{val:+d}" if lo < 0 else str(val)) + extra
                    attr = curses.A_REVERSE if vi == st["row"] else 0
                    _put(self.win, body_top + vi, 0, f"  {label:<28} : {disp:<22}", attr, rows, cols)
            else:
                mi = st["drum_map"] & 1
                _put(self.win, 1, 0,
                     f" DRUM MAP {mi + 1} ([/]:MAP1/2)   NOTE  NAME                     LVL  PAN  REV  CHO",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(81, st["row"]))
                st["col"] = max(0, min(3, st["col"]))
                start = max(0, min(st["row"] - body_h + 1, 82 - body_h))
                start = max(0, start)
                for vi in range(min(body_h, 82 - start)):
                    ni = start + vi
                    nn = 27 + ni
                    d = format_ctrl.gsd_get_drum(raw, mi, nn)
                    nm_d = GM_DRUM_NAMES.get(nn, note_name(nn))
                    row_attr = curses.A_BOLD if ni == st["row"] else 0
                    y = body_top + vi
                    _put(self.win, y, 0, f"   {nn:>3} ({note_name(nn):<3}) {_clip_cols(nm_d, 22):<22} ",
                         row_attr, rows, cols)
                    x = 34
                    cells = [
                        f"{d['level']:>3}",
                        f"{self._fmt_gs_pan(d['pan']):>3}",
                        f"{d['reverb']:>3}",
                        f"{d['chorus']:>3}",
                    ]
                    for ci, txt in enumerate(cells):
                        c_attr = curses.A_REVERSE if (ni == st["row"] and ci == st["col"]) else row_attr
                        _put(self.win, y, x, txt, c_attr, rows, cols)
                        x += 5
        else:
            # CM6 / MTD
            ck_sub = format_ctrl.detect_cm6_kind(raw) or "CM6"
            if tab == 0:
                hdr = " PRT  CH GRP NUM TIMBRE     GM-MAP           LVL PAN BND REV KEY RSV"
                _put(self.win, 1, 0, hdr, curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(8, st["row"]))
                st["col"] = max(0, min(len(self._CM6_PART_COLS) - 1, st["col"]))
                st["part_idx"] = st["row"]
                for pi in range(min(9, body_h)):
                    p = format_ctrl.cm6_get_part(raw, pi, ck_sub)
                    y = body_top + pi
                    ch_s = "OFF" if p["midi_ch"] >= 16 else f"{p['midi_ch'] + 1:>2}"
                    grp_s = format_ctrl.CM6_TIMBRE_GROUPS[p["grp"]]
                    gm_s = (
                        GM_NAMES[p["gm_program"] & 0x7F]
                        if (pi < 8 and p["gm_program"] is not None)
                        else ("Drum Kit" if pi == 8 else "(user/rhy)")
                    )
                    row_attr = curses.A_BOLD if pi == st["row"] else 0
                    _put(self.win, y, 0, f" {p['label']:<3} ", row_attr, rows, cols)
                    x = 5
                    pre_cells = [f"{ch_s:>3}", f"{grp_s:<3}", f"{p['num']:>3}"]
                    for ci, txt in enumerate(pre_cells):
                        c_attr = curses.A_REVERSE if (pi == st["row"] and ci == st["col"]) else row_attr
                        _put(self.win, y, x, txt, c_attr, rows, cols)
                        x += len(txt) + 1
                    _put(self.win, y, x, f"{_clip_cols(p['timbre_name'], 10):<10} ", row_attr, rows, cols)
                    x += 11
                    _put(self.win, y, x, f"{_clip_cols(gm_s, 16):<16} ", row_attr, rows, cols)
                    x += 17
                    post_cells = [
                        f"{p['level']:>3}",
                        f"{self._fmt_mt_pan(p['pan']):>3}",
                        f"±{p['bend']:<2}",
                        f"{'ON ' if p['reverb_on'] else 'OFF'}",
                        f"{p['key_shift']:+3d}",
                        f"{p['partial_reserve']:>3}",
                    ]
                    for j, txt in enumerate(post_cells):
                        ci = 3 + j
                        c_attr = curses.A_REVERSE if (pi == st["row"] and ci == st["col"]) else row_attr
                        _put(self.win, y, x, txt, c_attr, rows, cols)
                        x += len(txt) + 1
            elif tab == 1:
                sys_p = format_ctrl.cm6_get_system(raw, ck_sub)
                rev_nm = format_ctrl.CM6_REVERB_MODES[sys_p["rev_mode"]]
                _put(self.win, 1, 0,
                     f" {ck_sub} LA SYSTEM   Rev:{rev_nm}  PartialReserve:{rsv}/32",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(len(self._CM6_SYS_FIELDS) - 1, st["row"]))
                for vi, (key, label, _lo, _hi) in enumerate(self._CM6_SYS_FIELDS):
                    if key == "comment":
                        disp = sys_p["comment"] or "(empty)"
                    elif key == "rev_mode":
                        disp = f"{sys_p['rev_mode']} ({rev_nm})"
                    else:
                        disp = str(sys_p[key])
                    attr = curses.A_REVERSE if vi == st["row"] else 0
                    _put(self.win, body_top + vi, 0, f"  {label:<24} : {_clip_cols(disp, 48)}", attr, rows, cols)
            elif tab == 2:
                n_rhy = format_ctrl.cm6_rhythm_count(raw, ck_sub)
                _put(self.win, 1, 0,
                     f" LA RHYTHM ({n_rhy:>2}k)  {'NOTE':<16}TIM  LVL  PAN  REV",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(n_rhy - 1, st["row"]))
                st["col"] = max(0, min(3, st["col"]))
                start = max(0, min(st["row"] - body_h + 1, n_rhy - body_h))
                start = max(0, start)
                for vi in range(min(body_h, n_rhy - start)):
                    ki = start + vi
                    r = format_ctrl.cm6_get_rhythm(raw, ki, ck_sub)
                    nn = r["note"]
                    nm_d = GM_DRUM_NAMES.get(nn, "")
                    row_attr = curses.A_BOLD if ki == st["row"] else 0
                    y = body_top + vi
                    _put(self.win, y, 0,
                         f"  {nn:>3} ({note_name(nn):<3}) {_clip_cols(nm_d, 21):<21} ",
                         row_attr, rows, cols)
                    x = 34
                    cells = [
                        f"{r['timbre']:>3}",
                        f"{r['level']:>3}",
                        f"{self._fmt_mt_pan(r['pan']):>3}",
                        f"{'ON ' if r['reverb_on'] else 'OFF'}",
                    ]
                    for ci, txt in enumerate(cells):
                        c_attr = curses.A_REVERSE if (ki == st["row"] and ci == st["col"]) else row_attr
                        _put(self.win, y, x, txt, c_attr, rows, cols)
                        x += 5
            elif tab == 3:
                _put(self.win, 1, 0,
                     " LA TIMBRE MEMORY (64 User RAM Slots, Enter=Edit 10-char Name)",
                     curses.A_BOLD, rows, cols)
                st["row"] = max(0, min(63, st["row"]))
                start = max(0, min(st["row"] - body_h + 1, 64 - body_h))
                start = max(0, start)
                for vi in range(min(body_h, 64 - start)):
                    mi = start + vi
                    tnm = format_ctrl.cm6_get_timbre_name(raw, mi, ck_sub)
                    attr = curses.A_REVERSE if mi == st["row"] else 0
                    _put(self.win, body_top + vi, 0, f"  MEM {mi:>2} ({128 + mi:>3}) : [{tnm}]", attr, rows, cols)
            else:
                if ck_sub != "CM6":
                    _put(self.win, 1, 0, " PCM (CM-32P)", curses.A_BOLD, rows, cols)
                    _put(self.win, body_top + 1, 2, "MTD (MT-32) file has no PCM section.", 0, rows, cols)
                else:
                    _put(self.win, 1, 0,
                         " CM-32P PCM PARTS   CH GRP NUM LVL PAN BND REV KEY RSV",
                         curses.A_BOLD, rows, cols)
                    st["row"] = max(0, min(5, st["row"]))
                    st["col"] = max(0, min(len(self._CM6_PCM_COLS) - 1, st["col"]))
                    for pi in range(min(6, body_h)):
                        p = format_ctrl.cm6_get_pcm_part(raw, pi)
                        row_attr = curses.A_BOLD if pi == st["row"] else 0
                        y = body_top + pi
                        ch_s = "OFF" if p["midi_ch"] >= 16 else f"{p['midi_ch'] + 1:>2}"
                        cells = [
                            f"{ch_s:>3}",
                            f"{'CRD' if p['grp'] else 'INT'}",
                            f"{p['num']:>3}",
                            f"{p['level']:>3}",
                            f"{self._fmt_gs_pan(p['pan']):>3}",
                            f"±{p['bend']:<2}",
                            f"{'ON ' if p['reverb_on'] else 'OFF'}",
                            f"{p['key_shift']:+3d}",
                            f"{p['partial_reserve']:>3}",
                        ]
                        _put(self.win, y, 0, f"  PCM{pi + 1:<2}            ", row_attr, rows, cols)
                        x = 19
                        for ci, txt in enumerate(cells):
                            c_attr = curses.A_REVERSE if (pi == st["row"] and ci == st["col"]) else row_attr
                            _put(self.win, y, x, txt, c_attr, rows, cols)
                            x += 4
        self._draw_status(rows, cols, HELP_CTRL)

    def _ctrl_adjust(self, delta):
        st = self._ctrl
        if st is None:
            return
        ck = st["kind"]
        raw = self.song.ctrl_raw.get(ck)
        if raw is None:
            return
        tab = st["tab"]
        if ck == "GSD":
            if tab == 0:
                pi = st["row"]
                field, _lbl, lo, hi = self._GSD_PART_COLS[st["col"]]
                cur = format_ctrl.gsd_get_part(raw, pi)[field]
                self._ctrl_apply_gsd_part(pi, **{field: max(lo, min(hi, cur + delta))})
            elif tab == 1:
                pi = st["part_idx"]
                field, _lbl, lo, hi = self._GSD_DETAIL_FIELDS[st["row"]]
                cur = format_ctrl.gsd_get_part(raw, pi)[field]
                self._ctrl_apply_gsd_part(pi, **{field: max(lo, min(hi, cur + delta))})
            elif tab == 2:
                field, _lbl, lo, hi = self._GSD_SYS_FIELDS[st["row"]]
                cur = format_ctrl.gsd_get_system(raw)[field]
                nv = max(lo, min(hi, cur + delta))
                self._push_undo(f"GSD {field}")
                changed = format_ctrl.gsd_set_system(raw, **{field: nv})
                if not changed:
                    self.undo_stack.undo(self.song)
                    return
                self.song.ctrl_dirty["GSD"] = True
                self.dirty = True
                self._sync_ctrl_state()
                self._ctrl_send_live_sysex(format_ctrl.gsd_dt1_for_system(raw, field))
                self.status = f"GSD SYS {field}={nv}"
            else:
                mi = st["drum_map"] & 1
                nn = 27 + st["row"]
                field, _lbl, lo, hi = self._GSD_DRUM_COLS[st["col"]]
                cur = format_ctrl.gsd_get_drum(raw, mi, nn)[field]
                nv = max(lo, min(hi, cur + delta))
                self._push_undo(f"GSD DRUM {nn}")
                changed = format_ctrl.gsd_set_drum(raw, mi, nn, **{field: nv})
                if not changed:
                    self.undo_stack.undo(self.song)
                    return
                self.song.ctrl_dirty["GSD"] = True
                self.dirty = True
                self._ctrl_send_live_sysex(format_ctrl.gsd_dt1_for_drum(raw, mi, nn, field))
                self.status = f"GSD DRUM M{mi + 1} N{nn} {field}={nv}"
        else:
            ck_sub = format_ctrl.detect_cm6_kind(raw) or "CM6"
            if tab == 0:
                pi = st["row"]
                field, _lbl, lo, hi = self._CM6_PART_COLS[st["col"]]
                cur = format_ctrl.cm6_get_part(raw, pi, ck_sub)[field]
                self._ctrl_apply_cm6_part(pi, **{field: max(lo, min(hi, cur + delta))})
            elif tab == 1:
                field, _lbl, lo, hi = self._CM6_SYS_FIELDS[st["row"]]
                if field == "comment":
                    return
                cur = format_ctrl.cm6_get_system(raw, ck_sub)[field]
                nv = max(lo, min(hi, cur + delta))
                self._push_undo(f"CM6 {field}")
                changed = format_ctrl.cm6_set_system(raw, ck_sub, **{field: nv})
                if not changed:
                    self.undo_stack.undo(self.song)
                    return
                self.song.ctrl_dirty["CM6"] = True
                self.dirty = True
                self._sync_ctrl_state()
                self._ctrl_send_live_sysex(format_ctrl.cm6_dt1_for_system(raw, ck_sub))
                self.status = f"CM6 SYS {field}={nv}"
            elif tab == 2:
                ki = st["row"]
                field, _lbl, lo, hi = self._CM6_RHY_COLS[st["col"]]
                cur = format_ctrl.cm6_get_rhythm(raw, ki, ck_sub)[field]
                nv = max(lo, min(hi, cur + delta))
                self._push_undo(f"CM6 RHY {ki}")
                changed = format_ctrl.cm6_set_rhythm(raw, ki, ck_sub, **{field: nv})
                if not changed:
                    self.undo_stack.undo(self.song)
                    return
                self.song.ctrl_dirty["CM6"] = True
                self.dirty = True
                self._ctrl_send_live_sysex(format_ctrl.cm6_dt1_for_rhythm(raw, ki, ck_sub))
                self.status = f"CM6 RHY N{24 + ki} {field}={nv}"
            elif tab == 4 and ck_sub == "CM6":
                pi = st["row"]
                field, _lbl, lo, hi = self._CM6_PCM_COLS[st["col"]]
                cur = format_ctrl.cm6_get_pcm_part(raw, pi)[field]
                nv = max(lo, min(hi, cur + delta))
                self._push_undo(f"CM6 PCM{pi + 1}")
                changed = format_ctrl.cm6_set_pcm_part(raw, pi, **{field: nv})
                if not changed:
                    self.undo_stack.undo(self.song)
                    return
                self.song.ctrl_dirty["CM6"] = True
                self.dirty = True
                self.status = f"CM6 PCM{pi + 1} {field}={nv}"

    def _ctrl_commit_value(self, inp, val):
        st = self._ctrl
        if st is None:
            return
        nv = max(inp["lo"], min(inp["hi"], int(val)))
        cur = int(inp["cur"])
        self._ctrl_adjust(nv - cur)

    def _ctrl_commit_text(self, inp, text):
        raw = self.song.ctrl_raw.get("CM6")
        if raw is None:
            return
        ck_sub = format_ctrl.detect_cm6_kind(raw) or "CM6"
        if inp["target"] == "comment":
            self._push_undo("CM6 comment")
            format_ctrl.cm6_set_system(raw, ck_sub, comment=text)
            self.song.ctrl_dirty["CM6"] = True
            self.dirty = True
            self.status = f"CM6 comment updated"
        elif inp["target"] == "timbre_name":
            mi = inp["mem_idx"]
            self._push_undo(f"CM6 MEM {mi}")
            nm = format_ctrl.cm6_set_timbre_name(raw, mi, text, ck_sub)
            self.song.ctrl_dirty["CM6"] = True
            self.dirty = True
            self.status = f"CM6 MEM {mi} -> [{nm}]"

    def _ctrl_enter(self):
        st = self._ctrl
        if st is None:
            return
        ck = st["kind"]
        raw = self.song.ctrl_raw.get(ck)
        if raw is None:
            return
        tab = st["tab"]
        if ck == "GSD":
            if tab == 0:
                pi = st["row"]
                field, lbl, lo, hi = self._GSD_PART_COLS[st["col"]]
                p = format_ctrl.gsd_get_part(raw, pi)
                if field == "program":
                    self._open_inst_picker(
                        "ctrl_gsd_prg", ch=format_ctrl.gsd_part_to_ch(pi),
                        initial_prog=p["program"], track_idx=pi,
                    )
                    return
                self._start_input("ctrl_val", buf=str(p[field]), label=f"GSD P{pi + 1} {lbl}",
                                  lo=lo, hi=hi, cur=p[field])
            elif tab == 1:
                pi = st["part_idx"]
                field, lbl, lo, hi = self._GSD_DETAIL_FIELDS[st["row"]]
                val = format_ctrl.gsd_get_part(raw, pi)[field]
                self._start_input("ctrl_val", buf=str(val), label=f"GSD P{pi + 1} {lbl}",
                                  lo=lo, hi=hi, cur=val)
            elif tab == 2:
                field, lbl, lo, hi = self._GSD_SYS_FIELDS[st["row"]]
                val = format_ctrl.gsd_get_system(raw)[field]
                self._start_input("ctrl_val", buf=str(val), label=f"GSD {lbl}",
                                  lo=lo, hi=hi, cur=val)
            else:
                mi = st["drum_map"] & 1
                nn = 27 + st["row"]
                field, lbl, lo, hi = self._GSD_DRUM_COLS[st["col"]]
                val = format_ctrl.gsd_get_drum(raw, mi, nn)[field]
                self._start_input("ctrl_val", buf=str(val), label=f"DRUM M{mi + 1} N{nn} {lbl}",
                                  lo=lo, hi=hi, cur=val)
        else:
            ck_sub = format_ctrl.detect_cm6_kind(raw) or "CM6"
            if tab == 0:
                pi = st["row"]
                field, lbl, lo, hi = self._CM6_PART_COLS[st["col"]]
                p = format_ctrl.cm6_get_part(raw, pi, ck_sub)
                if field == "num" and pi < 8 and p["grp"] in (0, 1):
                    self._open_inst_picker(
                        "ctrl_cm6_prg", ch=9 if pi == 8 else pi,
                        initial_prog=p["program"] or 0, track_idx=pi,
                    )
                    return
                self._start_input("ctrl_val", buf=str(p[field]), label=f"CM6 {p['label']} {lbl}",
                                  lo=lo, hi=hi, cur=p[field])
            elif tab == 1:
                field, lbl, lo, hi = self._CM6_SYS_FIELDS[st["row"]]
                sys_p = format_ctrl.cm6_get_system(raw, ck_sub)
                if field == "comment":
                    self._start_input("ctrl_text", buf=sys_p["comment"], label="CM6 COMMENT",
                                      target="comment", max_len=64)
                    return
                val = sys_p[field]
                self._start_input("ctrl_val", buf=str(val), label=f"CM6 {lbl}",
                                  lo=lo, hi=hi, cur=val)
            elif tab == 2:
                ki = st["row"]
                field, lbl, lo, hi = self._CM6_RHY_COLS[st["col"]]
                val = format_ctrl.cm6_get_rhythm(raw, ki, ck_sub)[field]
                self._start_input("ctrl_val", buf=str(val), label=f"CM6 RHY N{24 + ki} {lbl}",
                                  lo=lo, hi=hi, cur=val)
            elif tab == 3:
                mi = st["row"]
                nm = format_ctrl.cm6_get_timbre_name(raw, mi, ck_sub).strip()
                self._start_input("ctrl_text", buf=nm, label=f"CM6 MEM {mi} NAME (10ch)",
                                  target="timbre_name", mem_idx=mi, max_len=10)
            elif tab == 4 and ck_sub == "CM6":
                pi = st["row"]
                field, lbl, lo, hi = self._CM6_PCM_COLS[st["col"]]
                val = format_ctrl.cm6_get_pcm_part(raw, pi)[field]
                self._start_input("ctrl_val", buf=str(val), label=f"CM6 PCM{pi + 1} {lbl}",
                                  lo=lo, hi=hi, cur=val)

    def _handle_ctrl_key(self, key):
        st = self._ctrl
        if st is None:
            self.screen = "track"
            return
        ck = st["kind"]
        n_tabs = 4 if ck == "GSD" else 5
        if key == 27:
            self.screen = "track"
            self.status = f"Returned from {ck} editor"
            return
        if key == 9:
            st["tab"] = (st["tab"] + 1) % n_tabs
            st["row"] = 0
            st["col"] = 0
            return
        if ord("1") <= key <= ord("0") + n_tabs:
            st["tab"] = key - ord("1")
            st["row"] = 0
            st["col"] = 0
            return
        if key == curses.KEY_UP:
            st["row"] = max(0, st["row"] - 1)
            return
        if key == curses.KEY_DOWN:
            st["row"] += 1
            return
        if key == curses.KEY_LEFT:
            st["col"] = max(0, st["col"] - 1)
            return
        if key == curses.KEY_RIGHT:
            st["col"] += 1
            return
        if key == ord("["):
            if ck == "GSD" and st["tab"] == 1:
                st["part_idx"] = max(0, st["part_idx"] - 1)
            elif ck == "GSD" and st["tab"] == 3:
                st["drum_map"] = 0
            return
        if key == ord("]"):
            if ck == "GSD" and st["tab"] == 1:
                st["part_idx"] = min(15, st["part_idx"] + 1)
            elif ck == "GSD" and st["tab"] == 3:
                st["drum_map"] = 1
            return
        if key in (ord("+"), ord("=")):
            self._ctrl_adjust(1)
            return
        if key in (ord("-"), ord("_")):
            self._ctrl_adjust(-1)
            return
        if key == ord(">"):
            self._ctrl_adjust(10)
            return
        if key == ord("<"):
            self._ctrl_adjust(-10)
            return
        if key in (curses.KEY_ENTER, 10, 13):
            self._ctrl_enter()
            return
        if key in (ord("n"), ord("N"), 32):
            self._ctrl_audition()
            return
        if key in (ord("w"), ord("W")):
            if ck in self.song.ctrl_paths:
                try:
                    res = format_ctrl.save_ctrl_file(self.song, ck)
                    self.status = f"SAVED {ck}: {os.path.basename(res['path'])} ({res['size']}B)"
                except (model.RcmError, OSError) as exc:
                    self.status = f"CTRL SAVE FAILED: {exc}"
            else:
                self._open_file_browser("ctrl_save")
            return
        if key == curses.KEY_F6:
            self._open_file_browser("ctrl_save")
            return
        if key in (ord("l"), ord("L")):
            self._open_file_browser("ctrl_load")
            return
        if key in (ord("i"), ord("I")):
            self._open_menu("confirm_ctrl_init")
            return
        if key in (ord("b"), ord("B")):
            self._open_menu("confirm_ctrl_bake")
            return

    def _draw_track_screen(self, rows, cols):
        self._draw_header(rows, cols)
        hdr_y = 2
        if self.show_chords:
            self._draw_chord_lane(2, rows, cols)
            hdr_y = 3
        memo_w = 22 if cols <= 84 else min(30, cols - 58)
        prg_w = max(6, cols - (39 + memo_w))
        header = (f" {'TRK':>3} {'MODE':4} {'CH':>3} {'ST+':>4} {'KEY':>4}  "
                  f"{'MEMO':<{memo_w}} {'SIZE':>6} {'MEAS':>4} {'PRG':<{prg_w}}")
        _put(self.win, hdr_y, 0, header, curses.A_BOLD, rows, cols)
        list_top = hdr_y + 1
        list_h = max(0, rows - 2 - list_top)
        tracks = self.song.tracks
        atracks = self.song.audio_tracks

        # Build unified display rows; pure MIDI songs render identically.
        disp_rows = [("midi", ti) for ti in range(len(tracks))]
        cur_row = min(self.track_idx, max(0, len(tracks) - 1))
        if atracks:
            disp_rows.append(("sep", None))
            aud_start_row = len(disp_rows)
            for ai in range(len(atracks)):
                disp_rows.append(("audio", ai))
            if self.on_audio_track:
                cur_row = aud_start_row + min(self.audio_track_idx, len(atracks) - 1)

        start = 0
        if cur_row >= list_h and list_h > 0:
            start = cur_row - list_h + 1
        for vi in range(list_h):
            ri = start + vi
            if ri >= len(disp_rows):
                break
            kind, idx = disp_rows[ri]
            if kind == "midi":
                t = tracks[idx]
                if t.solo and t.muted:
                    mode = "S-MT"
                elif t.solo:
                    mode = "SOLO"
                elif t.muted:
                    mode = "MUTE"
                else:
                    mode = "PLAY"
                ch = "OFF" if t.midi_ch < 0 else str(t.midi_ch + 1)
                ks = t.key_shift
                ks_disp = ks - 0x80 if 0x40 <= ks < 0x80 else (0 if ks >= 0x80 else ks)
                memo_s = _pad_cols(t.memo_text(), memo_w)
                prg_s = _clip_cols(self._track_prg_display(t), prg_w)
                line = (f" {idx + 1:>3} {mode:4} {ch:>3} {t.st_shift:>4} "
                        f"{ks_disp:>4}  {memo_s} {t.size_bytes:>6} "
                        f"{t.measure_count():>4} {prg_s}")
                sel = (not self.on_audio_track) and (idx == self.track_idx)
                attr = curses.A_REVERSE if sel else 0
                _put(self.win, list_top + vi, 0, line, attr, rows, cols)
            elif kind == "sep":
                sep = (f" --- AUDIO TRACKS "
                       f"(OFF:{self.song.audio_offset_ms:+.0f}ms "
                       f"LAT:{self.song.audio_latency_ms:+.0f}ms) ")
                sep += "-" * max(0, cols - len(sep) - 1)
                attr = (curses.A_BOLD | curses.color_pair(1)
                        if curses.has_colors() else curses.A_BOLD)
                _put(self.win, list_top + vi, 0, sep, attr, rows, cols)
            else:
                at = atracks[idx]
                if at.solo and at.muted:
                    mode = "S-MT"
                elif at.solo:
                    mode = "SOLO"
                elif at.muted:
                    mode = "MUTE"
                else:
                    mode = "PLAY"
                c0 = at.clips[0] if at.clips else None
                off_s = f"{int(round(c0.offset_ms)):>4}" if c0 is not None else " ---"
                gain_s = f"{at.gain_db:+.0f}dB" if abs(at.gain_db) < 10 else f"{at.gain_db:+.0f}d"
                dur_s = self._audio_duration_str(at)
                meas_s = f"M{c0.start_meas + 1:02d}" if c0 is not None else " ---"
                pan_s = self._fmt_pan(at.pan)
                trk_lbl = f"A{idx + 1}"
                memo_s = _pad_cols(at.name, memo_w)
                line = (f" {trk_lbl:>3} {mode:4} {'AUD':>3} {off_s:>4} "
                        f"{gain_s:>4}  {memo_s} {dur_s:>6} "
                        f"{meas_s:>4} {pan_s}")
                sel = self.on_audio_track and (idx == self.audio_track_idx)
                attr = curses.A_REVERSE if sel else 0
                _put(self.win, list_top + vi, 0, line, attr, rows, cols)
        if self.song.warnings:
            self.status = self.status or self.song.warnings[0]
        self._draw_status(rows, cols, HELP_TRACK)

    # -- Audio Track waveform + clip editor (Phase A3) --------------------
    def _draw_audio_edit_screen(self, rows, cols):
        self._draw_header(rows, cols)
        pair = self._cur_audio_track()
        if pair is None:
            self.screen = "track"
            self._draw_track_screen(rows, cols)
            return
        ai, at = pair
        clips = at.clips
        self.audio_clip_idx = max(0, min(self.audio_clip_idx, max(0, len(clips) - 1)))
        if at.solo and at.muted:
            mode = "S-MT"
        elif at.solo:
            mode = "SOLO"
        elif at.muted:
            mode = "MUTE"
        else:
            mode = "PLAY"
        auto_cnt = len(getattr(at, "gain_automation", None) or [])
        auto_txt = f" AUTO:{auto_cnt}" if auto_cnt else ""
        head = (f" A{ai + 1} [{at.name[:20]}] {mode} "
                f"GAIN:{at.gain_db:+.1f}dB PAN:{self._fmt_pan(at.pan)} "
                f"OFF:{self.song.audio_offset_ms:+.0f}ms ZOOM:{self.audio_zoom_meas}M{auto_txt}")
        _put(self.win, 2, 0, head, curses.A_BOLD, rows, cols)

        body_top = 3
        body_bottom = rows - 2
        body_h = max(2, body_bottom - body_top)
        list_h = 2 if self.wide else max(3, body_h // 2)
        wave_h = max(1, body_h - list_h - 1)
        axis_y = body_top + wave_h
        list_top = axis_y + 1

        label_w = 6
        gw = max(8, cols - label_w - 1)
        m0 = max(0, self.audio_view_meas)
        m1 = m0 + self.audio_zoom_meas
        win_start = self._meas_to_sec(m0)
        win_end = max(win_start + 0.05, self._meas_to_sec(m1))
        win_dur = win_end - win_start

        # Aggregate per-column peak magnitude across all clips in this track.
        col_amp = [0.0] * gw
        cache = self.player.audio_engine.cache
        g_off_sec = float(self.song.audio_offset_ms) / 1000.0
        has_any_wave = False
        for c in clips:
            resolved = format_project.resolve_audio_path(c.path, self.song.source_path)
            if not resolved or not os.path.isfile(resolved):
                continue
            try:
                peaks = cache.get_peaks(resolved, bucket_ms=10.0)
            except Exception:
                peaks = None
            if peaks is None or len(peaks) == 0:
                continue
            has_any_wave = True
            c_base = self._meas_to_sec(c.start_meas)
            tick_sec = 0.0
            if c.start_tick > 0:
                t_m0 = self.player.seconds_to_tick(c_base)
                tick_sec = max(0.0, self.player.tick_to_seconds(t_m0 + c.start_tick) - c_base)
            raw_sec = c_base + tick_sec + g_off_sec + float(c.offset_ms) / 1000.0
            trim_in = max(0.0, float(c.trim_in_sec))
            if raw_sec < 0.0:
                eff_trim_in = trim_in + (-raw_sec)
                tl_start = 0.0
            else:
                eff_trim_in = trim_in
                tl_start = raw_sec
            src_dur = len(peaks) * 0.01
            trim_out = src_dur if c.trim_out_sec is None else min(src_dur, max(0.0, float(c.trim_out_sec)))
            if trim_out <= eff_trim_in:
                continue
            tl_end = tl_start + (trim_out - eff_trim_in)
            if tl_end <= win_start or tl_start >= win_end:
                continue
            gain_lin = 10.0 ** (max(-60.0, min(12.0, at.gain_db + c.gain_db)) / 20.0)
            for col in range(gw):
                t_lo = win_start + (col / float(gw)) * win_dur
                t_hi = win_start + ((col + 1) / float(gw)) * win_dur
                if t_hi <= tl_start or t_lo >= tl_end:
                    continue
                s_lo = eff_trim_in + max(0.0, t_lo - tl_start)
                s_hi = eff_trim_in + min(trim_out - eff_trim_in, t_hi - tl_start)
                b_lo = max(0, min(len(peaks) - 1, int(s_lo / 0.01)))
                b_hi = max(b_lo + 1, min(len(peaks), int(s_hi / 0.01) + 1))
                seg = peaks[b_lo:b_hi]
                amp = float(max(abs(float(seg.min())), abs(float(seg.max())))) * gain_lin
                if amp > col_amp[col]:
                    col_amp[col] = min(1.0, amp)

        # Playhead column (if playing within current window)
        ph_col = None
        if self.player.state == "playing":
            exp = self.player.expanded
            skip = bool(self.player.gm_translate and exp.start_time > 0)
            t_shift = exp.start_time if skip else 0
            cur_sec = max(0.0, self.player.tick_to_seconds(
                max(0.0, self.player.current_tick() - t_shift)))
            if win_start <= cur_sec <= win_end:
                ph_col = min(gw - 1, int((cur_sec - win_start) / win_dur * gw))

        mid_r = wave_h // 2
        half_h = max(1, mid_r)
        wave_attr = curses.color_pair(2) if curses.has_colors() else 0
        for r in range(wave_h):
            y = body_top + r
            if r == 0:
                lbl = " +1.0|"
            elif r == mid_r:
                lbl = "  0.0|"
            elif r == wave_h - 1:
                lbl = " -1.0|"
            else:
                lbl = "     |"
            _put(self.win, y, 0, lbl, curses.A_DIM, rows, cols)
            dist = abs(r - mid_r)
            row_chars = []
            for c in range(gw):
                if ph_col is not None and c == ph_col:
                    row_chars.append("│")
                    continue
                amp = col_amp[c]
                bar = amp * half_h
                if amp <= 0.005:
                    row_chars.append("─" if r == mid_r else " ")
                elif dist == 0:
                    row_chars.append("█" if amp >= 0.25 else "▓")
                elif bar >= dist:
                    row_chars.append("█")
                elif bar >= dist - 0.5:
                    row_chars.append("▒")
                else:
                    row_chars.append(" ")
            _put(self.win, y, label_w, "".join(row_chars), wave_attr, rows, cols)

        if not has_any_wave and wave_h >= 1:
            msg = "(no waveform - add/check audio clip)"
            _put(self.win, body_top + mid_r, label_w + max(0, (gw - len(msg)) // 2),
                 msg, curses.A_DIM, rows, cols)

        # Measure axis
        sec_starts = {s.meas: s.name for s in (getattr(self.song, "sections", None) or [])}
        axis = ["-"] * gw
        for m in range(m0, m1 + 1):
            t = self._meas_to_sec(m)
            pos = int(round((t - win_start) / win_dur * gw))
            if 0 <= pos < gw:
                axis[pos] = "|"
                tag = f"M{m + 1}:{sec_starts[m][:6]}" if m in sec_starts else f"M{m + 1}"
                for k, ch in enumerate(tag):
                    if pos + 1 + k < gw:
                        axis[pos + 1 + k] = ch
        if ph_col is not None:
            axis[ph_col] = "▲"
        _put(self.win, axis_y, 0, "     +" + "".join(axis), curses.A_BOLD, rows, cols)

        # Numeric clip list
        lhdr = f" {'NO':>2} {'MEAS':>4} {'TICK':>4} {'OFFms':>6} {'IN(s)':>6} {'OUT(s)':>6} {'GAIN':>5} {'FI/FO':>9}  FILE"
        _put(self.win, list_top, 0, lhdr, curses.A_BOLD, rows, cols)
        rows_avail = max(0, body_bottom - (list_top + 1))
        start_c = 0
        if self.wide:
            start_c = self.audio_clip_idx
        elif self.audio_clip_idx >= rows_avail and rows_avail > 0:
            start_c = self.audio_clip_idx - rows_avail + 1

        if not clips:
            _put(self.win, list_top + 1, 0, " (no clips - press A to add an audio file)",
                 curses.A_DIM, rows, cols)
        else:
            for vi in range(rows_avail):
                ci = start_c + vi
                if ci >= len(clips):
                    break
                c = clips[ci]
                y = list_top + 1 + vi
                is_cur = (ci == self.audio_clip_idx)
                base_attr = curses.A_REVERSE if is_cur else 0
                out_s = "  EOF" if c.trim_out_sec is None else f"{c.trim_out_sec:6.2f}"
                fifo_s = f"{c.fade_in_sec:.1f}/{c.fade_out_sec:.1f}"
                fname = os.path.basename(c.path)
                cols_def = [
                    ("start_meas", 4, 4, f"{c.start_meas + 1:>4}"),
                    ("start_tick", 9, 4, f"{c.start_tick:>4}"),
                    ("offset_ms", 14, 6, f"{c.offset_ms:>6.1f}"),
                    ("trim_in_sec", 21, 6, f"{c.trim_in_sec:>6.2f}"),
                    ("trim_out_sec", 28, 6, f"{out_s:>6}"),
                    ("gain_db", 35, 5, f"{c.gain_db:>+5.1f}"),
                    ("fade_in_sec", 41, 4, f"{c.fade_in_sec:>4.1f}"),
                    ("fade_out_sec", 46, 4, f"{c.fade_out_sec:>4.1f}"),
                ]
                line = (f" {ci + 1:>2} {c.start_meas + 1:>4} {c.start_tick:>4} "
                        f"{c.offset_ms:>6.1f} {c.trim_in_sec:>6.2f} {out_s:>6} "
                        f"{c.gain_db:>+5.1f} {fifo_s:>9}  {fname}")
                _put(self.win, y, 0, line, base_attr, rows, cols)
                if is_cur:
                    for fname_id, fx, fw, ftxt in cols_def:
                        if fname_id == self.audio_field:
                            hl = curses.A_BOLD | (curses.color_pair(3) if curses.has_colors() else curses.A_UNDERLINE)
                            _put(self.win, y, fx, ftxt, hl, rows, cols)
                            break
        self._draw_status(rows, cols, HELP_AUDIO)

    # ------------------------------------------------------------------
    def _draw_edit_screen(self, rows, cols):
        self._draw_header(rows, cols)
        track = self.track
        if track is None:
            self._draw_status(rows, cols, HELP_EDIT)
            return
        measures = track.measures
        self.measure_idx = max(0, min(self.measure_idx, max(0, len(measures) - 1)))
        measure = measures[self.measure_idx] if measures else []
        self.event_idx = max(0, min(self.event_idx, max(0, len(measure) - 1)))

        ks = _key_shift_display(track, self.song)
        # Measure ST total, RCM98-style: shown in the header and at the
        # end of the event list so the user can check the measure's
        # ticks add up to the nominal measure length.
        total_st = model.measure_ticks(measure)
        nominal = (self.song.beat_n * self.song.time_base * 4
                   // max(1, self.song.beat_d))
        sum_txt = (f"ΣST:{total_st}" if total_st == nominal
                   else f"ΣST:{total_st}/{nominal}")
        step_txt = f" STEP:{self.step_preset[0]}" if self.step_preset else ""
        aud_txt = " AUD" if self.auto_audition else ""
        chord_txt = ""
        if self.show_chords:
            _ck, _cl = self._get_chord_labels()
            if 0 <= self.measure_idx < len(_cl):
                chord_txt = f" [{_cl[self.measure_idx]}]"
        sec = model.section_at_measure(self.song, self.measure_idx)
        sec_txt = f" §{sec.name[:10]}" if sec is not None else ""
        head = (f" TRK {self.track_idx + 1} [{track.memo_text()}] "
                f"CH:{'OFF' if track.midi_ch < 0 else track.midi_ch + 1} "
                f"KEY+:{ks}  MEAS {self.measure_idx + 1:>3}/{len(measures):<3}"
                f"  {sum_txt}{step_txt}{aud_txt}{chord_txt}{sec_txt}")
        _put(self.win, 2, 0, head, curses.A_BOLD, rows, cols)

        # Layout: roll gets the upper half, list the lower half.
        body_top = 3
        body_bottom = rows - 2
        body_h = max(2, body_bottom - body_top)
        # Wide view (Z): the list shrinks to its header + the cursor
        # row, and the roll / matrix / lane gets the freed height.
        list_h = 2 if self.wide else max(3, body_h // 2)
        roll_h = max(1, body_h - list_h - 1)
        roll_top = body_top
        axis_y = roll_top + roll_h
        list_top = axis_y + 1

        # The controller lane (V key) replaces the roll/matrix area;
        # the rhythm map (matrix) replaces the roll for drum tracks.
        matrix = self._matrix_view(track)
        if self.lane_param is not None:
            self._draw_lane(track, measure, roll_top, roll_h,
                            axis_y, rows, cols)
        elif matrix is not None:
            self._ensure_cell(track, matrix)
            self._draw_matrix(matrix, measure, roll_top, roll_h,
                              axis_y, rows, cols)
        else:
            # X scale is the nominal measure length from the time signature
            # (ST sums may be shorter when the measure ends in rests).
            nominal = (self.song.beat_n * self.song.time_base * 4
                       // max(1, self.song.beat_d))
            mticks = max(nominal, model.measure_ticks(measure))
            roll_x = 5
            roll_w = max(4, cols - roll_x - 1)

            notes = []  # (pos, pitch, gt, event_index); pitch is the written
            # note number (no key shift), matching the numeric list below.
            pos = 0
            for i, ev in enumerate(measure):
                if ev[0] < 0x80:
                    notes.append((pos, ev[0], ev[2], i))
                pos += model.effective_st(ev)
            pitches = sorted({p for _pos, p, _gt, _i in notes}, reverse=True)

            # Pitch window (center on the cursor event's pitch when possible).
            win_start = 0
            if len(pitches) > roll_h:
                cur_pitch = None
                if measure and measure[self.event_idx][0] < 0x80:
                    cur_pitch = measure[self.event_idx][0]
                if cur_pitch in pitches:
                    ci = pitches.index(cur_pitch)
                    win_start = max(0, min(ci - roll_h // 2, len(pitches) - roll_h))
                pitches = pitches[win_start:win_start + roll_h]

            bar_attr = curses.color_pair(2) if curses.has_colors() else curses.A_BOLD
            for ri, pitch in enumerate(pitches):
                y = roll_top + ri
                _put(self.win, y, 0,
                     f"{theory.pitch_label(pitch, key_name(self.song.key)):>4}|",
                     0, rows, cols)
                # Draw each bar as its own segment with no trailing spaces:
                # a long space run makes ncurses emit ECH (CSI n X), which
                # some VTE versions render incorrectly and lose the bar.
                for npos, npitch, ngt, _ei in notes:
                    if npitch != pitch:
                        continue
                    c0 = npos * roll_w // mticks
                    c1 = max(c0 + 1, (npos + ngt) * roll_w // mticks)
                    c1 = min(c1, roll_w)
                    if c1 > c0:
                        _put(self.win, y, roll_x + c0, "█" * (c1 - c0),
                             bar_attr, rows, cols)
                # Cursor event highlight on the roll.
                if measure and measure[self.event_idx][0] < 0x80:
                    cev = measure[self.event_idx]
                    if cev[0] == pitch:
                        cpos = sum(model.effective_st(e)
                                   for e in measure[:self.event_idx])
                        c0 = cpos * roll_w // mticks
                        c1 = max(c0 + 1, (cpos + cev[2]) * roll_w // mticks)
                        seg = "".join("█" if 0 <= c < roll_w else ""
                                      for c in range(c0, min(c1, roll_w)))
                        _put(self.win, y, roll_x + c0, seg, curses.A_REVERSE,
                             rows, cols)
            if not pitches:
                _put(self.win, roll_top, roll_x, "(no notes in this measure)",
                     curses.A_DIM, rows, cols)

            # Beat axis
            axis = ["-"] * roll_w
            beat_ticks = self.song.time_base * 4 // max(1, self.song.beat_d)
            for b in range(self.song.beat_n + 1):
                c = b * beat_ticks * roll_w // mticks
                if 0 <= c < roll_w:
                    axis[c] = "|"
            # Playback cursor vertical line on piano roll (Phase 7)
            ph = self._playhead_pos_in_measure()
            if ph is not None:
                pc = min(roll_w - 1, max(0, int(ph * roll_w // max(1, mticks))))
                ph_attr = curses.color_pair(1) if curses.has_colors() else curses.A_BOLD
                for yy in range(roll_top, axis_y):
                    _put(self.win, yy, roll_x + pc, "│", ph_attr, rows, cols)
                axis[pc] = "▲"
            _put(self.win, axis_y, 0, "    +", 0, rows, cols)
            _put(self.win, axis_y, roll_x, "".join(axis), curses.A_DIM, rows, cols)

        # Numeric event list
        _put(self.win, list_top, 0,
             f" {'NO.':>4} {'NOTE':12} {'ST':>5} {'GT':>5} {'VEL':>4}  INFO",
             curses.A_BOLD, rows, cols)
        visible = max(0, rows - 2 - (list_top + 1))
        start = 0
        if self.event_idx >= visible and visible > 0:
            start = self.event_idx - visible + 1
        pos = 0
        positions = []
        for ev in measure:
            positions.append(pos)
            pos += model.effective_st(ev)
        rpn = lane.rpn_labels(measure)
        for vi in range(visible):
            ei = start + vi
            if ei >= len(measure):
                break
            ev = measure[ei]
            label = _event_label(ev, key_name(self.song.key))
            if ev[0] < 0x80:
                info = f"POS:{positions[ei]}"
                st, gt, vel = ev[1], ev[2], ev[3]
            elif ev[0] in (MEAS_END, TRACK_END):
                st, gt, vel, info = 0, 0, 0, ""
            else:
                st = ev[1] if len(ev) > 1 else 0
                gt = ev[2] if len(ev) > 2 else 0
                vel = ev[3] if len(ev) > 3 else 0
                info = self._event_info(ev, track.ch_no, rpn.get(ei))
            if ei == self.event_idx:
                self._draw_selected_row(list_top + 1 + vi, ei, ev, label,
                                        st, gt, vel, info, rows, cols)
            else:
                line = (f" {ei + 1:>4} {label:12} {st:>5} {gt:>5} "
                        f"{vel:>4}  {info}")
                row_attr = 0
                if self.sel_anchor is not None:
                    lo, hi = sorted((self.sel_anchor, self.event_idx))
                    if lo <= ei <= hi:
                        row_attr = (curses.color_pair(1) | curses.A_REVERSE
                                    if curses.has_colors()
                                    else curses.A_UNDERLINE)
                _put(self.win, list_top + 1 + vi, 0, line, row_attr,
                     rows, cols)
        # ST total at the end of the measure's list (RCM98 spec), when
        # the last event is on screen and a row is free for it.
        if measure and start + visible >= len(measure):
            ty = list_top + 1 + (len(measure) - start)
            if ty <= rows - 3:
                tline = f" {'':>4} {'TOTAL':12} {total_st:>5}"
                if total_st != nominal:
                    tline += f"  (measure = {nominal})"
                _put(self.win, ty, 0, tline, curses.A_BOLD, rows, cols)
        self._draw_status(rows, cols,
                          HELP_MATRIX if matrix is not None else HELP_EDIT)

    def _draw_selected_row(self, y, ei, ev, label, st, gt, vel, info,
                           rows, cols):
        """Draw the cursor row in segments so the active edit field can
        be highlighted on its own (the rest of the row stays reversed).
        Each segment is short, so no single addstr carries a long space
        run (the VTE/ECH rendering hazard).  For a PITCH event the GT
        field spans the GT and VEL columns (one 14-bit value)."""
        base = curses.A_REVERSE
        active = curses.A_BOLD
        if curses.has_colors():
            active |= curses.color_pair(3)
        field = self.field
        segs = [
            (f" {ei + 1:>4} ", base),
            (f"{label:12}", active if field == "note" else base),
            (f" {st:>5}", active if field == "st" else base),
            (f" {gt:>5}", active if field == "gt" else base),
            (f" {vel:>4}", active if field == "vel"
             or (field == "gt" and ev[0] == model.PITCH) else base),
            (f"  {info}", base),
        ]
        x = 0
        for text, attr in segs:
            _put(self.win, y, x, text, attr, rows, cols)
            x += len(text)

    def _playhead_pos_in_measure(self):
        """Current playback tick offset inside self.measure_idx, or None."""
        if self.player.state != "playing":
            return None
        exp = self.player._play_expanded
        music_tick = self.player.current_tick() - exp.start_time
        offsets = exp.measure_offsets
        if not offsets or self.measure_idx >= len(offsets):
            return None
        start = offsets[self.measure_idx]
        end = (offsets[self.measure_idx + 1]
               if self.measure_idx + 1 < len(offsets)
               else max(exp.total_ticks - exp.start_time,
                        start + model.nominal_measure_ticks(self.song)))
        if start <= music_tick < end:
            return music_tick - start
        return None

    def _rhythm_effective(self, track):
        """Whether the edit screen shows the rhythm map for this track:
        the R key's manual override wins; default is drum channel only."""
        if self.rhythm_override is not None:
            return self.rhythm_override
        return track is not None and track.ch_no == mt32gm.DRUM_CHANNEL

    @staticmethod
    def _matrix_fits(m, cols):
        label_w = 13
        width = label_w + m["steps"] * 2 + m["steps"] // 4
        return width <= cols - 1

    def _draw_matrix(self, m, measure, roll_top, roll_h, axis_y,
                     rows, cols):
        label_w = 13
        title = " RHYTHM MAP 1/16"
        if self.player.gm_translate:
            title += "  (GM drums)"
        if m["offgrid"]:
            title += f"  off-grid:{m['offgrid']}"
        _put(self.win, roll_top, 0, title, curses.A_BOLD, rows, cols)
        # Instrument rows, windowed around the cell cursor's row.
        avail = max(1, roll_h - 1)
        mrows = m["rows"]
        sel_note, sel_step = self.cell_note, self.cell_step
        start = 0
        if len(mrows) > avail:
            if sel_note in mrows:
                ci = mrows.index(sel_note)
                start = max(0, min(ci - avail // 2, len(mrows) - avail))
            mrows = mrows[start:start + avail]
        strong = (curses.color_pair(2) if curses.has_colors()
                  else curses.A_BOLD)
        for ri, note in enumerate(mrows):
            y = roll_top + 1 + ri
            if y >= axis_y:
                break
            _put(self.win, y, 0, f"{m['names'][note][:12]:>12}|",
                 0, rows, cols)
            for s in range(m["steps"]):
                cell = m["cells"].get((note, s))
                if cell is None:
                    sil = m["silent"].get((note, s))
                    if sil is None:
                        txt, attr = "· ", curses.A_DIM
                    else:
                        cnt, off = sil
                        mark = ("*" if off and cnt > 1 else "~" if off
                                else "+" if cnt > 1 else " ")
                        txt, attr = "×" + mark, curses.A_DIM
                else:
                    vel, cnt, off = cell
                    g = "●" if vel >= 90 else "◎" if vel >= 50 else "○"
                    mark = ("*" if off and cnt > 1 else "~" if off
                            else "+" if cnt > 1 else " ")
                    txt, attr = g + mark, strong
                if note == sel_note and s == sel_step:
                    attr = curses.A_REVERSE
                _put(self.win, y, label_w + s * 2 + s // 4, txt,
                     attr, rows, cols)
        # Step axis: the starting step number of each 4-step group.
        _put(self.win, axis_y, 12, "+", curses.A_DIM, rows, cols)
        ph = self._playhead_pos_in_measure()
        ph_step = (int(ph // m["step"])
                   if ph is not None and m["step"] > 0 else None)
        for s in range(0, m["steps"], 4):
            _put(self.win, axis_y, label_w + s * 2 + s // 4,
                 str(s + 1), curses.A_DIM, rows, cols)
        if ph_step is not None and 0 <= ph_step < m["steps"]:
            ph_attr = curses.color_pair(1) | curses.A_BOLD if curses.has_colors() else curses.A_REVERSE
            _put(self.win, axis_y, label_w + ph_step * 2 + ph_step // 4,
                 "▲", ph_attr, rows, cols)

    # -- controller lane (Phase 4) --------------------------------------
    def _cycle_lane(self, track):
        params = lane.params_in_track(track)
        if not params:
            self.status = "LANE: no controller data in this track"
            return
        if self.lane_param in params:
            i = params.index(self.lane_param)
            self.lane_param = (params[i + 1] if i + 1 < len(params)
                               else None)
        else:
            self.lane_param = params[0]
        if self.lane_param is None:
            self.status = "LANE: OFF"
        else:
            rng = lane.track_bend_range(self.song, track,
                                        self.player.bend_override)
            self.status = (f"LANE: "
                           f"{lane.param_label(self.lane_param, rng)}")

    def _draw_lane(self, track, measure, roll_top, roll_h, axis_y,
                   rows, cols):
        """Controller lane: the shape of one performance parameter
        over the measure -- VEL stems, a CC step curve, or the pitch
        bend around its center line.  Drawn per column in short
        segments (no long space runs; see the ECH note in the roll)."""
        param = self.lane_param
        rng = lane.track_bend_range(self.song, track,
                                    self.player.bend_override)
        label = lane.param_label(param, rng)
        nominal = (self.song.beat_n * self.song.time_base * 4
                   // max(1, self.song.beat_d))
        mticks = max(nominal, model.measure_ticks(measure))
        roll_x = 5
        roll_w = max(4, cols - roll_x - 1)
        vals = lane.series(self.song, track, self.measure_idx, param,
                           mticks, roll_w)
        _put(self.win, roll_top, 0, f" LANE {label}", curses.A_BOLD,
             rows, cols)
        plot_top = roll_top + 1
        plot_h = max(1, axis_y - plot_top)
        plot_bottom = axis_y - 1
        strong = (curses.color_pair(2) if curses.has_colors()
                  else curses.A_BOLD)
        cur_c = None
        if measure:
            cpos = sum(model.effective_st(e)
                       for e in measure[:self.event_idx])
            cur_c = min(roll_w - 1, cpos * roll_w // max(1, mticks))
        if param[0] == "pitch":
            center_y = plot_top + plot_h // 2
            _put(self.win, center_y, roll_x, "─" * roll_w,
                 curses.A_DIM, rows, cols)
            for c, v in enumerate(vals):
                if v is None:
                    continue
                y = center_y - int(round(v * max(1, plot_h // 2)))
                y = max(plot_top, min(plot_bottom, y))
                attr = curses.A_REVERSE if c == cur_c else strong
                _put(self.win, y, roll_x + c, "█", attr, rows, cols)
                lo, hi = (y, center_y) if y < center_y \
                    else (center_y, y)
                for yy in range(lo + 1, hi):
                    _put(self.win, yy, roll_x + c, "░",
                         curses.A_DIM, rows, cols)
        else:
            for c, v in enumerate(vals):
                if v is None:
                    continue
                y = plot_bottom - int(round(v * max(1, plot_h - 1)))
                attr = curses.A_REVERSE if c == cur_c else strong
                _put(self.win, y, roll_x + c, "█", attr, rows, cols)
                for yy in range(y + 1, plot_bottom + 1):
                    _put(self.win, yy, roll_x + c, "░",
                         curses.A_DIM, rows, cols)
        # Beat axis (same as the piano roll's).
        axis = ["-"] * roll_w
        beat_ticks = self.song.time_base * 4 // max(1, self.song.beat_d)
        for b in range(self.song.beat_n + 1):
            c = b * beat_ticks * roll_w // max(1, mticks)
            if 0 <= c < roll_w:
                axis[c] = "|"
        ph = self._playhead_pos_in_measure()
        if ph is not None:
            pc = min(roll_w - 1, max(0, int(ph * roll_w // max(1, mticks))))
            ph_attr = curses.color_pair(1) if curses.has_colors() else curses.A_BOLD
            for yy in range(plot_top, axis_y):
                _put(self.win, yy, roll_x + pc, "│", ph_attr, rows, cols)
            axis[pc] = "▲"
        _put(self.win, axis_y, 0, "    +", 0, rows, cols)
        _put(self.win, axis_y, roll_x, "".join(axis), curses.A_DIM,
             rows, cols)

    # -- rhythm matrix: shared view + editing (Phase 3b) ---------------
    def _matrix_view(self, track):
        """The rhythm matrix for the current measure, or None when the
        piano roll applies (not a rhythm track, no 16th grid, or the
        matrix is wider than the last drawn screen).  The controller
        lane takes precedence while it is active."""
        if self.lane_param is not None:
            return None
        if track is None or not self._rhythm_effective(track):
            return None
        if not track.measures:
            return None
        mi = max(0, min(self.measure_idx, len(track.measures) - 1))
        rows, _names = rhythm.track_instruments(
            self.song, track, self.player.gm_translate)
        if self.extra_drum_notes:
            rows = sorted(set(rows) | self.extra_drum_notes, reverse=True)
        m = rhythm.build_matrix(self.song, track.measures[mi],
                                self.player.gm_translate, rows=rows)
        if m is None or not self._matrix_fits(m, self._cols):
            return None
        return m

    def _ensure_cell(self, track, m):
        """Keep the cell cursor on a valid row/step: derive it from the
        selected event when it points outside the track's rows."""
        rows = m["rows"]
        if not rows:
            self.cell_note = None
            return
        if self.cell_note not in rows:
            ev = self._cur_event()
            if ev is not None and ev[0] < 0x80 and ev[0] in rows:
                self.cell_note = ev[0]
                measure = track.measures[self.measure_idx]
                pos = sum(model.effective_st(e)
                          for e in measure[:self.event_idx])
                self.cell_step = pos // m["step"]
            else:
                self.cell_note = rows[0]
                self.cell_step = 0
        self.cell_step = max(0, min(self.cell_step, m["steps"] - 1))

    def _sync_event_to_cell(self, measure, step):
        """Point the list cursor at the cell cursor's event: the hit in
        the cell when there is one, else the last event at or before
        the cell's tick (the insertion anchor)."""
        if self.cell_note is None:
            return
        on, off = rhythm.cell_events(measure, step, self.cell_note,
                                     self.cell_step)
        son, soff = rhythm.cell_silent(measure, step, self.cell_note,
                                       self.cell_step)
        if on or off:
            self.event_idx = (on + off)[0]
        elif son or soff:
            self.event_idx = (son + soff)[0]
        else:
            tick = self.cell_step * step
            pos = 0
            anchor = 0
            for i, ev in enumerate(measure):
                if pos > tick:
                    break
                anchor = i
                pos += model.effective_st(ev)
            self.event_idx = anchor if measure else 0
        self._fix_field()

    def _after_matrix_edit(self, track):
        model.rebuild_extracted(track)
        self.player.refresh()
        self.dirty = True

    def _matrix_cell_events(self, measure, m):
        return rhythm.cell_events(measure, m["step"], self.cell_note,
                                  self.cell_step)

    def _matrix_cell_silent(self, measure, m):
        return rhythm.cell_silent(measure, m["step"], self.cell_note,
                                  self.cell_step)

    def _matrix_gate(self, note, step):
        """Gate time for a matrix-created or revived hit: the rhythm
        assign's gate_time when the song defines one, else one step."""
        for a in self.song.rhythm_assigns:
            if a["note_no"] == note and a["gate_time"]:
                return a["gate_time"]
        return step

    def _matrix_revive(self, track, measure, indices, vel, step):
        """Make silent events sound: set the velocity, and repair a
        GT=0 rest event's gate (a GT=0 event never sounds, whatever
        its velocity -- the expansion rule)."""
        for ei in indices:
            gt0 = measure[ei][2]
            model.set_event_field(self.song, track, self.measure_idx,
                                  ei, "vel", vel)
            if gt0 == 0:
                model.set_event_field(
                    self.song, track, self.measure_idx, ei, "gt",
                    self._matrix_gate(self.cell_note, step))

    def _matrix_toggle(self, track, measure, m):
        on, off = self._matrix_cell_events(measure, m)
        son, soff = self._matrix_cell_silent(measure, m)
        name = m["names"].get(self.cell_note, "?")
        if off or soff:
            self.status = "OFF-GRID CELL: edit it in the list"
            return
        if on:
            self._push_undo("matrix off")
            for ei in sorted(on, reverse=True):
                model.delete_event(self.song, track, self.measure_idx, ei)
            self._after_matrix_edit(track)
            self._sync_event_to_cell(measure, m["step"])
            self.status = f"OFF {name} step {self.cell_step + 1}"
        elif son:
            # Silent cell: revive the silent event(s) in place instead
            # of inserting a second event at the same tick.
            self._push_undo("matrix revive")
            self._matrix_revive(track, measure, son,
                                rhythm.VEL_TIERS[1], m["step"])
            self._after_matrix_edit(track)
            self.event_idx = son[0]
            self.status = f"ON {name} step {self.cell_step + 1} (revived)"
        else:
            gt = self._matrix_gate(self.cell_note, m["step"])
            self._push_undo("matrix on")
            try:
                idx = model.insert_note_at(
                    self.song, track, self.measure_idx,
                    self.cell_step * m["step"], self.cell_note, gt,
                    rhythm.VEL_TIERS[1], m["step"])
            except ValueError:
                self.undo_stack.undo(self.song)
                self.status = ("BEYOND MEASURE END: extend the last "
                               "event's ST in the list")
                return
            self._after_matrix_edit(track)
            self.event_idx = idx
            self.status = f"ON {name} step {self.cell_step + 1}"

    def _matrix_delete(self, track, measure, m):
        on, off = self._matrix_cell_events(measure, m)
        son, soff = self._matrix_cell_silent(measure, m)
        if off or soff:
            self.status = "OFF-GRID CELL: edit it in the list"
            return
        victims = on if on else son
        if not victims:
            return
        self._push_undo("matrix delete")
        for ei in sorted(victims, reverse=True):
            model.delete_event(self.song, track, self.measure_idx, ei)
        self._after_matrix_edit(track)
        self._sync_event_to_cell(measure, m["step"])
        self.status = (f"DEL {m['names'].get(self.cell_note, '?')} "
                       f"step {self.cell_step + 1}")

    def _matrix_tier(self, track, measure, m, delta=0, target=None):
        on, off = self._matrix_cell_events(measure, m)
        son, soff = self._matrix_cell_silent(measure, m)
        if off or soff:
            self.status = "OFF-GRID CELL: edit it in the list"
            return
        if on:
            self._push_undo("matrix vel")
            for ei in on:
                ev = measure[ei]
                t = rhythm.tier_of(ev[3])
                t = target if target is not None \
                    else max(0, min(2, t + delta))
                model.set_event_field(self.song, track,
                                      self.measure_idx, ei, "vel",
                                      rhythm.VEL_TIERS[t])
            self._after_matrix_edit(track)
            self.status = (f"VEL {m['names'].get(self.cell_note, '?')} "
                           f"-> {rhythm.VEL_TIERS[t]}")
        elif son:
            # Silent sits one step below the weakest tier: '+' or a
            # digit revives it at that tier, '-' leaves it silent.
            t = target if target is not None else delta - 1
            if t < 0:
                return
            t = min(2, t)
            self._push_undo("matrix revive")
            self._matrix_revive(track, measure, son,
                                rhythm.VEL_TIERS[t], m["step"])
            self._after_matrix_edit(track)
            self.status = (f"VEL {m['names'].get(self.cell_note, '?')} "
                           f"-> {rhythm.VEL_TIERS[t]} (revived)")

    def _handle_matrix_key(self, key):
        """Cell-cursor keys while the rhythm matrix is shown.  Returns
        True when the key was consumed."""
        track = self.track
        m = self._matrix_view(track)
        if m is None:
            return False
        measure = track.measures[self.measure_idx]
        self._ensure_cell(track, m)
        rows = m["rows"]
        if key == curses.KEY_UP:
            if self.cell_note in rows:
                i = rows.index(self.cell_note)
                if i > 0:
                    self.cell_note = rows[i - 1]
            self._sync_event_to_cell(measure, m["step"])
            return True
        if key == curses.KEY_DOWN:
            if self.cell_note in rows:
                i = rows.index(self.cell_note)
                if i < len(rows) - 1:
                    self.cell_note = rows[i + 1]
            self._sync_event_to_cell(measure, m["step"])
            return True
        if key == curses.KEY_LEFT:
            self.cell_step = max(0, self.cell_step - 1)
            self._sync_event_to_cell(measure, m["step"])
            return True
        if key == curses.KEY_RIGHT:
            self.cell_step = min(m["steps"] - 1, self.cell_step + 1)
            self._sync_event_to_cell(measure, m["step"])
            return True
        if key in (32, 10, 13, curses.KEY_ENTER):
            self._matrix_toggle(track, measure, m)
            return True
        if key in (ord("+"), ord("=")):
            self._matrix_tier(track, measure, m, delta=1)
            return True
        if key in (ord("-"), ord("_")):
            self._matrix_tier(track, measure, m, delta=-1)
            return True
        if ord("1") <= key <= ord("3"):
            self._matrix_tier(track, measure, m, target=key - ord("1"))
            return True
        if key in (ord("x"), ord("X"), curses.KEY_DC,
                   curses.KEY_BACKSPACE, 127):
            self._matrix_delete(track, measure, m)
            return True
        if key in (ord("a"), ord("A")):
            self._start_input("add_drum")
            return True
        return False

    def _event_info(self, ev, ch=-1, rpn=None):
        cmd = ev[0]
        if cmd == model.CONTROL and len(ev) > 3:
            if rpn:
                return rpn
            name = lane.cc_name(ev[2])
            if name:
                return f"{name} {ev[3]}"
            return f"CC#{ev[2]}={ev[3]}"
        if cmd == model.PROGRAM and len(ev) > 2:
            return self._program_info(ch, ev[2])
        if cmd in (model.BANK_PRG, model.BANK_PRG_L) and len(ev) > 3:
            bkind = "LSB" if cmd == model.BANK_PRG_L else "MSB"
            return f"BANK({bkind}) {ev[3]} {self._program_info(ch, ev[2])}"
        if cmd == model.TEMPO and len(ev) > 3:
            bpm = self.song.tempo * ev[2] / 64.0
            return f"{bpm:.1f} BPM" + (f" grad={ev[3]}" if ev[3] else "")
        if cmd == model.MIDI_CH and len(ev) > 2:
            return "CH->OFF" if ev[2] == 0 else f"CH->{ev[2]}"
        if cmd == model.AFTER_C and len(ev) > 2:
            return f"CH-PRESS {ev[2]}"
        if cmd == model.AFTER_K and len(ev) > 3:
            return f"POLY {theory.pitch_label(ev[2], key_name(self.song.key))} {ev[3]}"
        if cmd == model.MUSIC_KEY and len(ev) > 2:
            return f"KEY {key_name(ev[2])}"
        if cmd == model.SAME_MEAS and len(ev) > 1:
            return f"-> MEAS {ev[1] + 1}"
        if cmd == model.LOOP_START:
            return "LOOP START"
        if cmd == model.LOOP_END and len(ev) > 1:
            return f"LOOP x{ev[1]}" if ev[1] > 0 else "LOOP xINF"
        if cmd == model.COMMENT and len(ev) > 1:
            txt = bytes(b & 0xFF for b in ev[1:]).decode(
                "cp932", errors="replace").strip()
            return f'"{txt}"' if txt else ""
        if cmd == model.PITCH and len(ev) > 3:
            raw = (ev[2] | (ev[3] << 7)) - 8192
            rng = (lane.track_bend_range(self.song, self.track,
                                         self.player.bend_override)
                   if self.track is not None else 2)
            return f"BEND {lane.bend_semitones(raw, rng):+.2f}"
        if len(ev) > 4:
            return " ".join(f"{b:02X}" for b in ev[1:9])
        return ""

    def _program_info(self, ch, prog):
        """INFO text for a program change: number plus the instrument
        name that applies (override > GM translation > native map)."""
        prog = int(prog) & 0x7F
        ovr = self.player.program_overrides.get(ch)
        if ovr is not None:
            ovr_lbl = self._format_program_label(
                ch, ovr, is_override=True, compact=False
            )
            return f"PRG {prog} -> OVR {ovr} {ovr_lbl}"
        lbl = self._format_program_label(
            ch, prog, is_override=False, compact=False
        )
        return f"PRG {prog} {lbl}"

    # ------------------------------------------------------------------
    def _play_from_measure(self, measure_idx):
        exp = self.player.expanded
        if measure_idx < len(exp.measure_offsets):
            tick = exp.start_time + exp.measure_offsets[measure_idx]
        else:
            tick = 0
        self.player.play(tick)
        self.status = f"POINT PLAY from measure {measure_idx + 1}"

    # -- Phase 5: undo/redo & song reload ---------------------------------
    def _push_undo(self, label=""):
        self.undo_stack.push(self.song, label)
        self._invalidate_chords()

    def _clamp_cursors(self):
        if not self.song.tracks:
            self.track_idx = self.measure_idx = self.event_idx = 0
        else:
            self.track_idx = max(0, min(self.track_idx, len(self.song.tracks) - 1))
            track = self.track
            if not track.measures:
                self.measure_idx = self.event_idx = 0
            else:
                self.measure_idx = max(0, min(self.measure_idx, len(track.measures) - 1))
                measure = track.measures[self.measure_idx]
                self.event_idx = max(0, min(self.event_idx, max(0, len(measure) - 1)))
                self._fix_field()
        if not self.song.audio_tracks:
            self.on_audio_track = False
            self.audio_track_idx = 0
            self.audio_clip_idx = 0
            if self.screen == "audio_edit":
                self.screen = "track"
        else:
            self.audio_track_idx = max(0, min(self.audio_track_idx, len(self.song.audio_tracks) - 1))
            at = self.song.audio_tracks[self.audio_track_idx]
            self.audio_clip_idx = max(0, min(self.audio_clip_idx, max(0, len(at.clips) - 1)))

    def _do_undo(self):
        label = self.undo_stack.undo(self.song)
        if label is None:
            self.status = "Nothing to undo"
            return
        self.edit_buf = ""
        self.sel_anchor = None
        self._sync_ctrl_state(refresh_player=False)
        if not (self.player.state == "playing" and str(label).startswith("mixer")):
            self.player.refresh()
        elif self.player.state == "playing":
            self.player.sync_mute_solo()
        self.dirty = True
        self._clamp_cursors()
        self.status = f"UNDO: {label}" if label else "UNDO"
        self._mixer_status_until = time.monotonic() + 2.0

    def _do_redo(self):
        label = self.undo_stack.redo(self.song)
        if label is None:
            self.status = "Nothing to redo"
            return
        self.edit_buf = ""
        self.sel_anchor = None
        self._sync_ctrl_state(refresh_player=False)
        if not (self.player.state == "playing" and str(label).startswith("mixer")):
            self.player.refresh()
        elif self.player.state == "playing":
            self.player.sync_mute_solo()
        self.dirty = True
        self._clamp_cursors()
        self.status = f"REDO: {label}" if label else "REDO"
        self._mixer_status_until = time.monotonic() + 2.0

    def _load_new_song(self, song, status_msg):
        self.song = song
        self.ab_preview.reset()
        self.chord_view_meas = 0
        self._invalidate_chords()
        self.song_is_mt32 = bool(song.ctrl_sysex.get("CM6"))
        self.player.load_song(song)
        saved_synth = synth_plugin_mod.get_song_synth(song)
        if saved_synth:
            try:
                plug, preset, cfg, _caps = self.player.synth_manager.resolve_selection(song)
                self.player.switch_synth(
                    plug.id, preset.id if preset else None, cfg, save_to_song=False
                )
            except synth_plugin_mod.SynthPluginError:
                pass
        self.screen = "track"
        self.track_idx = 0
        self.measure_idx = 0
        self.event_idx = 0
        self.on_audio_track = False
        self.audio_track_idx = 0
        self.audio_clip_idx = 0
        self.audio_view_meas = 0
        self._audio_dur_cache.clear()
        self.field = "note"
        self.edit_buf = ""
        self.sel_anchor = None
        self.rhythm_override = None
        self.lane_param = None
        self.wide = False
        self.extra_drum_notes.clear()
        self.dirty = False
        self.undo_stack.clear()
        self.status = status_msg

    # -- 1-key submenus (CONF / MEAS OP / INS EVT / STEP / XFORM / TRK) ---
    def _port_menu_prompt(self):
        parts = ["0:null"]
        for i, name in enumerate(self._port_choices[:9], 1):
            short = name[:14]
            parts.append(f"{i}:{short}")
        parts.append("s:SYNTH")
        return "PORT: " + " ".join(parts) + " (Esc)"

    def _open_menu(self, kind):
        self._menu = kind
        prompts = {
            "conf": "CONF: 1:TITLE 2:TEMPO 3:BEAT 4:KEY 5:TB480 6:BIAS 7:AUTO-KEY 8:SEC (Esc)",
            "sec_menu": "SEC: 1:SET 2:DEL 3:IMP-SUNO 4:CLR (Esc)",
            "meas_op": "MEAS OP: i:INS I:BEF d:DEL c:CLR y:CPY p:PST s:SAME x:EXP k:MARK (Esc)",
            "ins_evt": "INS: p:PRG c:CC b:PIT t:TMP k:BNK m:CH a:AFT [:LPS ]:LPE /:CMT",
            "step_preset": "STEP: 1:1/1 2:1/2 4:1/4 8:1/8 6:1/16 3:1/32 d:1/4. e:1/8. t:8T s:16T 0:INH",
            "transform": "XFORM: t:TRN v:VEL r:RMP g:GT% q:QNT s:SCL-RM a:SCL-SN m:MRG l:MIN (Esc)",
            "trk_op": "TRK OP: y:CPY p:PST c:CLR s/S:SWP m:MRG k:CLEAN q:QUAL x:COMP (Esc)",
            "aud_add": "AUDIO: 1:ADD-FILE 2:IMPORT-DIR 3:GLOBAL-OFF 4:LATENCY 5:FIT-BPM (Esc)",
            "aud_op": "AUD OP: d:DEL c:CLIP m:MIDI f:FIT g:AUTO x:COMP o:OFF l:LAT (Esc)",
            "aud_auto": "GAIN AUTO: 1:ADD-REG 2:SUNO-BOOST 3:SUNO-DUCK 4:CLR (Esc)",
            "aud_to_midi": "AUDIO->MIDI: 1:AUTO 2:BASIC-PITCH 3:MONO(YIN) 4:DRUMS 5:IMP-MID (Esc)",
            "tables": "RCM TABLES: 1:RHYTHM-ASSIGN 2:USER-SYSEX 3:GSD-EDIT 4:CM6-EDIT (Esc)",
            "ai_menu": (f"AI[{ai_assist.active_backend_label()}]: "
                        "1:ACC 2:REH 3:CNT 4:CST 5:EXP-PRM 6:IMP-JSON"),
            "ai_busy": f"AI busy ({int(time.monotonic() - self._ai_started)}s): c:CANCEL (Esc:keep waiting)",
            "port_sel": self._port_menu_prompt(),
            "confirm_quit": "Unsaved changes! Quit anyway? (y/N)",
            "confirm_load": "Unsaved changes! Load another file? (y/N)",
            "confirm_new": "Unsaved changes! Create new blank song? (y/N)",
            "confirm_ctrl_init": (
                f"Reset {self._ctrl['kind']} to factory Init template? (y/N)"
                if self._ctrl is not None else "Reset control file? (y/N)"
            ),
            "confirm_ctrl_bake": (
                f"Bake {self._ctrl['kind']} to Track (DT1 SysEx + PC/CC & detach)? (y/N)"
                if self._ctrl is not None else "Bake control file to track? (y/N)"
            ),
            "confirm_fit_tempo": self._fit_confirm_prompt(),
        }
        self.status = prompts.get(kind, "")

    def _fit_confirm_prompt(self):
        p = self._fit_pending
        if not p:
            return "Apply fitted tempo/offset? (y/N)"
        return (
            f"FIT [{p.get('source_name', '')[:12]}]: "
            f"{model.format_tempo(p['estimated_bpm'])} BPM "
            f"OFF:{p['recommended_offset_ms']:+.1f}ms "
            f"(c={p['confidence']:.2f} e={p['mean_onset_err_ms']:.1f}ms) Apply? (y/N)"
        )

    def _handle_menu_key(self, key):
        menu = self._menu
        self._menu = None
        if key == 27:
            self.status = "Cancelled"
            return
        if menu == "confirm_quit":
            if key in (ord("y"), ord("Y")):
                self.running = False
            else:
                self.status = "Quit cancelled"
            return
        if menu == "confirm_load":
            if key in (ord("y"), ord("Y")):
                self._open_file_browser("load")
            else:
                self.status = "Load cancelled"
            return
        if menu == "confirm_new":
            if key in (ord("y"), ord("Y")):
                self._load_new_song(model.new_song(), "NEW SONG created")
            else:
                self.status = "New song cancelled"
            return
        if menu == "confirm_ctrl_init":
            if self._ctrl is not None and key in (ord("y"), ord("Y")):
                ck = self._ctrl["kind"]
                self._push_undo(f"init {ck}")
                self.song.ctrl_raw[ck] = (
                    format_ctrl.new_cm6_bytes() if ck == "CM6" else format_ctrl.new_gsd_bytes()
                )
                self.song.ctrl_dirty[ck] = True
                self._sync_ctrl_state()
                self.dirty = True
                self.status = f"{ck} reset to factory Init template"
            else:
                self.status = "CTRL INIT cancelled"
            return
        if menu == "confirm_ctrl_bake":
            if self._ctrl is not None and key in (ord("y"), ord("Y")):
                ck = self._ctrl["kind"]
                self._push_undo(f"bake {ck}")
                try:
                    res = format_ctrl.bake_ctrl_to_song(
                        self.song, ck, track_idx=self.track_idx,
                        include_pc_cc=True, detach_ctrl=True,
                    )
                except model.RcmError as exc:
                    self.undo_stack.undo(self.song)
                    self.status = f"BAKE FAILED: {exc}"
                    return
                self._sync_ctrl_state()
                self.dirty = True
                self.screen = "track"
                self._ctrl = None
                self.status = (
                    f"BAKED {ck} -> TRK{res['track']}: "
                    f"{res['sysex_count']} SysEx, {res['cc_pc_count']} PC/CC (detached)"
                )
            else:
                self.status = "CTRL BAKE cancelled"
            return
        if menu == "confirm_fit_tempo":
            pend = self._fit_pending
            self._fit_pending = None
            if pend and key in (ord("y"), ord("Y")):
                self._push_undo("fit tempo/offset")
                model.set_song_tempo(self.song, pend["estimated_bpm"])
                self.song.audio_offset_ms = float(pend["recommended_offset_ms"])
                self.player.audio_engine.mark_dirty()
                self.player.refresh()
                self.dirty = True
                self.status = (
                    f"APPLIED FIT: {model.format_tempo(self.song.tempo)} BPM "
                    f"OFF:{self.song.audio_offset_ms:+.1f}ms"
                )
            else:
                self.status = "FIT TEMPO cancelled"
            return
        if menu == "aud_add":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "1":
                self._open_file_browser("audio_file")
            elif c == "2":
                self._open_file_browser("audio_dir")
            elif c == "3":
                self._start_input("aud_global_off", buf=f"{self.song.audio_offset_ms:.1f}")
            elif c == "4":
                self._start_input("aud_latency", buf=f"{self.song.audio_latency_ms:.1f}")
            elif c == "5":
                self._start_fit_tempo_job(audio_idx=None)
            else:
                self.status = "AUDIO menu cancelled"
            return
        if menu == "aud_op":
            c = chr(key) if 32 <= key < 127 else ""
            pair = self._cur_audio_track()
            if c == "d" and pair is not None:
                ai, at = pair
                self._push_undo(f"remove A{ai + 1}")
                del self.song.audio_tracks[ai]
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                self._clamp_cursors()
                self.status = f"Removed audio track A{ai + 1} ({at.name})"
            elif c == "c" and pair is not None:
                self._open_file_browser("audio_clip")
            elif c == "m" and pair is not None:
                self._open_menu("aud_to_midi")
            elif c == "f" and pair is not None:
                ai, _at = pair
                ci = self.audio_clip_idx if self.screen == "audio_edit" else 0
                self._start_fit_tempo_job(audio_idx=ai, clip_idx=ci)
            elif c == "g" and pair is not None:
                self._open_menu("aud_auto")
            elif c == "x" and pair is not None:
                ai, _at = pair
                self._start_input("aud_comp", buf="", audio_idx=ai)
            elif c == "o":
                self._start_input("aud_global_off", buf=f"{self.song.audio_offset_ms:.1f}")
            elif c == "l":
                self._start_input("aud_latency", buf=f"{self.song.audio_latency_ms:.1f}")
            else:
                self.status = "AUD OP cancelled"
            return
        if menu == "aud_auto":
            c = chr(key) if 32 <= key < 127 else ""
            pair = self._cur_audio_track()
            if pair is None:
                self.status = "No audio track selected"
                return
            ai, at = pair
            if c == "1":
                self._start_input("aud_auto_reg", buf="", audio_idx=ai)
            elif c in ("2", "3"):
                mode = "auto_boost" if c == "2" else "duck"
                try:
                    res = audio_analysis.analyze_suno_rhythm_patch(
                        self.song, ai, mode=mode, cache=self.player.audio_engine.cache
                    )
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    self.status = f"SUNO PATCH FAILED: {exc}"
                    return
                regs = res.get("region_objects") or []
                self._push_undo(f"suno {mode} A{ai + 1}")
                at.gain_automation = list(regs)
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                if mode == "duck":
                    self.status = f"A{ai + 1} SUNO-DUCK from M{res['start_meas']} (AUTO:{len(regs)})"
                else:
                    msg = res.get("note") or f"{len(regs)} reg, drop={res['drop_db']:+.1f}dB"
                    self.status = f"A{ai + 1} SUNO-BOOST ({msg})"
            elif c == "4":
                cnt = len(at.gain_automation)
                self._push_undo(f"clear gain auto A{ai + 1}")
                at.gain_automation.clear()
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                self.status = f"A{ai + 1} GAIN AUTO cleared ({cnt})"
            else:
                self.status = "GAIN AUTO cancelled"
            return
        if menu == "sec_menu":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "1":
                self._start_input("sec_set", buf="")
            elif c == "2":
                self._start_input("sec_del", buf="")
            elif c == "3":
                self._start_input("sec_suno", buf="")
            elif c == "4":
                cnt = len(self.song.sections)
                self._push_undo("clear sections")
                self.song.sections.clear()
                self.dirty = True
                self.status = f"Cleared {cnt} section markers"
            else:
                self.status = "SEC menu cancelled"
            return
        if menu == "aud_to_midi":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "5":
                self._open_file_browser("import_midi")
                return
            pair = self._cur_audio_track()
            mode_map = {"1": "auto", "2": "basic_pitch", "3": "mono", "4": "drums"}
            if c in mode_map and pair is not None:
                ai, _at = pair
                ci = self.audio_clip_idx if self.screen == "audio_edit" else 0
                self._start_a2m_job(ai, clip_idx=ci, mode=mode_map[c])
            else:
                self.status = "AUDIO->MIDI cancelled"
            return
        if menu == "conf":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "1":
                self._start_input("title", buf=self.song.title_text())
            elif c == "2":
                self._start_input("tempo", buf=model.format_tempo(self.song.tempo))
            elif c == "3":
                self._start_input("beat", buf=f"{self.song.beat_n}/{self.song.beat_d}")
            elif c == "4":
                self._start_input("song_key", buf=key_name(self.song.key))
            elif c == "5":
                self.status = f"TIME BASE is fixed to {model.INTERNAL_TIME_BASE} (TB480)"
            elif c == "6":
                self._start_input("play_bias", buf=str(self.song.play_bias))
            elif c == "7":
                res = theory.detect_song_key(self.song)
                if res is None:
                    self.status = "AUTO-KEY: need at least 3 melodic notes"
                else:
                    detected, score = res
                    self._push_undo("auto detect key")
                    self.song.key = model.parse_key_name(detected)
                    self.dirty = True
                    self.status = f"AUTO-KEY -> {detected} (r={score:.2f})"
            elif c == "8":
                self._open_menu("sec_menu")
            else:
                self.status = "CONF cancelled"
            return
        track = self.track
        if track is None:
            return
        if menu == "meas_op":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "i":
                self._push_undo("insert measure")
                self.measure_idx = model.insert_measure(track, self.measure_idx, before=False)
                self.event_idx = 0
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"Inserted measure {self.measure_idx + 1}"
            elif c == "I":
                self._push_undo("insert measure before")
                self.measure_idx = model.insert_measure(track, self.measure_idx, before=True)
                self.event_idx = 0
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"Inserted measure {self.measure_idx + 1}"
            elif c == "d":
                self._push_undo("delete measure")
                self.measure_idx = model.delete_measure(track, self.measure_idx)
                self.event_idx = 0
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"Deleted measure (now at {self.measure_idx + 1}/{len(track.measures)})"
            elif c == "c":
                self._push_undo("clear measure")
                model.clear_measure(track, self.measure_idx)
                self.event_idx = 0
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"Cleared measure {self.measure_idx + 1}"
            elif c == "y":
                self.meas_clip = model.copy_measure(track, self.measure_idx)
                self.status = f"Copied measure {self.measure_idx + 1} ({len(self.meas_clip)} events)"
            elif c == "p":
                if self.meas_clip is None:
                    self.status = "Measure clipboard is empty"
                    return
                self._push_undo("paste measure")
                model.paste_measure(track, self.measure_idx, self.meas_clip)
                self.event_idx = 0
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"Pasted {len(self.meas_clip)} events into measure {self.measure_idx + 1}"
            elif c == "s":
                self._start_input("same_meas", max_m=len(track.measures))
            elif c == "x":
                self._push_undo("expand same measure")
                if model.expand_same_measure(track, self.measure_idx):
                    self.event_idx = 0
                    self.sel_anchor = None
                    self._after_edit(track)
                    self._fix_field()
                    self.status = f"Expanded SameMeas at measure {self.measure_idx + 1}"
                else:
                    self.undo_stack.undo(self.song)
                    self.status = "Current measure is not a SameMeas"
            elif c == "k":
                cur_sec = next((s for s in self.song.sections if s.meas == self.measure_idx), None)
                self._start_input("sec_mark", buf=(cur_sec.name if cur_sec else ""))
            else:
                self.status = "MEAS OP cancelled"
            return
        if menu == "ins_evt":
            c = chr(key) if 32 <= key < 127 else ""
            for shortcut, name, template in model.SPECIAL_EVENT_SPECS:
                if c == shortcut:
                    if not track.measures:
                        track.measures.append([])
                    measure = track.measures[self.measure_idx]
                    self._push_undo(f"insert {name}")
                    at = model.insert_event_after(
                        track, self.measure_idx,
                        self.event_idx if measure else -1, template)
                    self.sel_anchor = None
                    self._after_edit(track)
                    self.event_idx = at
                    fields = model.event_fields(track.measures[self.measure_idx][at])
                    self.field = "gt" if "gt" in fields else (fields[0] if fields else "note")
                    self.status = f"Inserted [{name}]"
                    return
            self.status = "INS EVT cancelled"
            return
        if menu == "step_preset":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "0":
                self.step_preset = None
                self.status = "STEP PRESET: INHERIT (previous note ST/GT)"
                return
            for shortcut, label, st, gt in model.note_step_presets(self.song.time_base):
                if c == shortcut:
                    self.step_preset = (label, st, gt)
                    self.status = f"STEP PRESET: {label} (ST={st}, GT={gt})"
                    return
            self.status = "STEP PRESET cancelled"
            return
        if menu == "transform":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "t":
                self._start_input("x_trans")
            elif c == "v":
                self._start_input("x_vel")
            elif c == "r":
                self._start_input("x_ramp", buf="40-110")
            elif c == "g":
                self._start_input("x_gate", buf="90")
            elif c == "q":
                grid = max(1, self.song.time_base // 4)
                self._start_input("x_quant", buf=str(grid))
            elif c in ("s", "a"):
                measure = track.measures[self.measure_idx] if track.measures else []
                if not measure:
                    self.status = "Empty measure: nothing to filter"
                    return
                lo, hi = (sorted((self.sel_anchor, self.event_idx))
                          if self.sel_anchor is not None else (0, len(measure) - 1))
                mode = "remove" if c == "s" else "snap"
                self._push_undo(f"scale {mode}")
                res = model.transform_scale_filter(
                    self.song, track, self.measure_idx, lo, hi,
                    key_name(self.song.key), mode=mode,
                )
                self._after_edit(track)
                if res["skipped_drums"]:
                    self.status = "SCALE FILTER skipped (drum channel)"
                else:
                    self.status = f"SCALE {mode.upper()} ({res['changed']} changed, key={key_name(self.song.key)})"
            elif c == "m":
                self._start_input("x_merge", buf=str(max(1, self.song.time_base // 8)))
            elif c == "l":
                self._start_input("x_minlen", buf=str(max(1, self.song.time_base // 8)))
            else:
                self.status = "XFORM cancelled"
            return
        if menu == "trk_op":
            c = chr(key) if 32 <= key < 127 else ""
            ti = self.track_idx
            if c == "y":
                self.track_clip = model.copy_track_data(track)
                self.status = f"Copied TRK{ti + 1} ({len(track.measures)} measures)"
            elif c == "p":
                if self.track_clip is None:
                    self.status = "Track clipboard is empty"
                    return
                self._push_undo(f"paste TRK{ti + 1}")
                model.paste_track_data(track, self.track_clip)
                self.player.refresh()
                self.dirty = True
                self.status = f"Pasted into TRK{ti + 1}"
            elif c == "c":
                self._push_undo(f"clear TRK{ti + 1}")
                model.clear_track(track)
                self.player.refresh()
                self.dirty = True
                self.status = f"Cleared TRK{ti + 1}"
            elif c == "s":
                if ti + 1 < len(self.song.tracks):
                    self._push_undo(f"swap TRK{ti + 1}/{ti + 2}")
                    model.swap_tracks(self.song, ti, ti + 1)
                    self.track_idx = ti + 1
                    self.player.refresh()
                    self.dirty = True
                    self.status = f"Swapped TRK{ti + 1} <-> TRK{ti + 2}"
            elif c == "S":
                if ti > 0:
                    self._push_undo(f"swap TRK{ti}/{ti + 1}")
                    model.swap_tracks(self.song, ti, ti - 1)
                    self.track_idx = ti - 1
                    self.player.refresh()
                    self.dirty = True
                    self.status = f"Swapped TRK{ti + 1} <-> TRK{ti}"
            elif c == "m":
                if self.track_clip is None:
                    self.status = "Track clipboard is empty (copy a track first)"
                    return
                self._push_undo(f"merge into TRK{ti + 1}")
                model.merge_tracks(self.song, track, self.track_clip["measures"])
                self.player.refresh()
                self.dirty = True
                self.status = f"Merged clipboard into TRK{ti + 1}"
            elif c == "k":
                self._push_undo(f"cleanup TRK{ti + 1}")
                stats = model.cleanup_track(self.song, track, key_sig=key_name(self.song.key))
                self.player.refresh()
                self.dirty = True
                if stats["skipped_drums"]:
                    self.status = (
                        f"CLEANUP TRK{ti + 1} (drums kept): "
                        f"merged={stats['merged_splits']} ({stats['notes_before']}->{stats['notes_after']}n)"
                    )
                else:
                    self.status = (
                        f"CLEANUP TRK{ti + 1} [{stats['key']}]: "
                        f"{stats['notes_before']}->{stats['notes_after']}n "
                        f"(rm={stats['removed_out_of_scale']}, mrg={stats['merged_splits']})"
                    )
            elif c == "q":
                rep = theory.analyze_track_quality(self.song, ti)
                self.status = f"TRK{ti + 1} QUAL: {self._format_quality_short(rep)}"
            elif c == "x":
                self._start_input("trk_comp", buf="", track_idx=ti)
            else:
                self.status = "TRK OP cancelled"
            return
        if menu == "port_sel":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "0":
                self.status = self.player.switch_output("null")
            elif c in ("s", "S"):
                self._open_synth_picker()
            elif c.isdigit():
                idx = int(c) - 1
                if 0 <= idx < len(self._port_choices):
                    self.status = self.player.switch_output(self._port_choices[idx])
                else:
                    self.status = "PORT: invalid index"
            else:
                self.status = "PORT cancelled"
            return
        if menu == "tables":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "1":
                self._start_input("rhythm_tbl")
            elif c == "2":
                self._start_input("sysex_tbl")
            elif c == "3":
                self._open_ctrl_editor("GSD")
            elif c == "4":
                self._open_ctrl_editor("CM6")
            else:
                self.status = "TABLES cancelled"
            return
        if menu == "ai_busy":
            if key in (ord("c"), ord("C"), ord("y"), ord("Y")):
                self._cancel_ai_job()
            else:
                self.status = f"AI generating ({self._ai_label})... [Ctrl+E: cancel]"
            return
        if menu == "ai_menu":
            c = chr(key) if 32 <= key < 127 else ""
            if c == "6":
                base_dir = (os.path.dirname(self.song.source_path)
                            if self.song.source_path else os.getcwd())
                default_json = os.path.join(
                    base_dir or os.getcwd(), ai_assist.DEFAULT_RESULT_FILE)
                self._start_input("ai_import", buf=default_json)
                return
            modes = {
                "1": ("accompaniment", "walking bass line"),
                "2": ("reharmonize", "jazzy 7th/9th tensions"),
                "3": ("continue", "resolve cleanly to tonic"),
                "4": ("custom", "bright synth arpeggio"),
                "5": ("export_prompt", "walking bass line"),
            }
            if c not in modes:
                self.status = "AI menu cancelled"
                return
            mode, def_style = modes[c]
            max_m = max(1, self.song.max_measures())
            a = min(self.measure_idx, max_m - 1)
            b = min(max_m - 1, a + 3)
            self._start_input("ai_prompt", buf=f"{a + 1}-{b + 1}|{def_style}",
                              ai_mode=mode)

    # -- inline input prompts ---------------------------------------------
    def _start_input(self, kind, buf="", **kw):
        self._input = {"kind": kind, "buf": buf, **kw}
        self.status = self._input_prompt()

    def _input_prompt(self):
        inp = self._input
        kind, buf = inp["kind"], inp["buf"]
        if kind == "override":
            return (f"PRG OVERRIDE CH{inp['ch'] + 1}: {buf}_ "
                    "(Enter=OK, empty/c=clear, Esc=cancel)")
        if kind == "bend_ovr":
            cur = (f"±{self.player.bend_override}"
                   if self.player.bend_override is not None else "AUTO")
            return (f"BEND RANGE [{cur}] (1-24, empty/a=AUTO): {buf}_ "
                    "(Enter=OK, Esc=cancel)")
        if kind == "ch":
            return (f"CH SET TRK{inp['track_idx'] + 1} (0=OFF, 1-16): "
                    f"{buf}_ (Enter=OK, Esc=cancel)")
        if kind == "key":
            return (f"KEY SHIFT TRK{inp['track_idx'] + 1} (-63..63): "
                    f"{buf}_ (Enter=OK, Esc=cancel)")
        if kind == "st":
            return (f"ST+ TRK{inp['track_idx'] + 1} (-480..480): "
                    f"{buf}_ (Enter=OK, Esc=cancel)")
        if kind == "memo":
            return (f"MEMO TRK{inp['track_idx'] + 1}: {buf}_ "
                    "(Enter=OK, Esc=cancel)")
        if kind == "title":
            return f"TITLE: {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "tempo":
            return f"TEMPO (20-300, e.g. 117.5): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "beat":
            return f"TIME SIG (e.g. 4/4, 3/4, 6/8): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "song_key":
            return f"SONG KEY (e.g. C, F#m, Bb): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "time_base":
            return f"TIME BASE is fixed to {model.INTERNAL_TIME_BASE} (TB480)"
        if kind == "play_bias":
            return f"PLAY BIAS (-63..63): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "load":
            return f"LOAD FILE: {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "save_as":
            return f"SAVE AS (.g36/.mid/.rcp): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "jump":
            return f"JUMP MEAS or SECTION (1-{inp['max_m']} / name): {buf}_ (Enter/Esc)"
        if kind == "sec_mark":
            return f"SECTION M{self.measure_idx + 1} (empty=DEL): {buf}_ (Enter/Esc)"
        if kind == "sec_set":
            return f"SEC SET meas,name (e.g. 17,Chorus): {buf}_ (Enter/Esc)"
        if kind == "sec_del":
            return f"SEC DEL meas (1-based): {buf}_ (Enter/Esc)"
        if kind == "sec_suno":
            return f"SUNO LYRICS file or [Intro] text: {buf}_ (Enter/Esc)"
        if kind == "aud_auto_reg":
            return f"GAIN AUTO start[-end],dB[,ramp]: {buf}_ (Enter/Esc)"
        if kind == "aud_comp":
            return f"AUDIO COMP A{inp['audio_idx'] + 1} vs B [auto|1-4:A,5-8:B]: {buf}_ (Enter/Esc)"
        if kind == "trk_comp":
            return f"MIDI COMP T{inp['track_idx'] + 1} vs B [auto|1-4:A,5-8:B]: {buf}_ (Enter/Esc)"
        if kind == "same_meas":
            return f"SAME MEAS TARGET (1-{inp['max_m']}): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "rhythm_tbl":
            return f"RHYTHM idx,name,note,gate (e.g. 1,Kick,36,1): {buf}_ (Enter/Esc)"
        if kind == "sysex_tbl":
            return f"USR-EXC idx,memo|hex (e.g. 0,Rst|7E 7F 09 01 F7): {buf}_ (Enter/Esc)"
        if kind == "ai_prompt":
            lbl = inp.get("ai_mode", "ai").upper()
            return f"AI {lbl} meas|style: {buf}_ (Enter=RUN, Esc)"
        if kind == "ai_import":
            return f"AI IMPORT JSON: {buf}_ (Enter=PREVIEW, Esc)"
        if kind == "x_trans":
            return f"TRANSPOSE semitones (-48..48): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "x_vel":
            return f"VEL OFFSET (-127..127): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "x_ramp":
            return f"VEL RAMP start-end (e.g. 40-110): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "x_gate":
            return f"GATE RATIO % (1-400): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "x_quant":
            return f"QUANTIZE grid ticks (e.g. {max(1, self.song.time_base // 4)}): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "x_merge":
            return f"MERGE SPLIT max gap ticks (e.g. {max(1, self.song.time_base // 8)}): {buf}_ (Enter=OK, Esc)"
        if kind == "x_minlen":
            return f"MIN NOTE GT ticks (e.g. {max(1, self.song.time_base // 8)}): {buf}_ (Enter=OK, Esc)"
        if kind == "loop_range":
            return f"LOOP MEAS (e.g. 1-4, empty=OFF): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "add_drum":
            return f"ADD DRUM NOTE (0-127, GM 35-81): {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "aud_name":
            return f"AUDIO A{inp['audio_idx'] + 1} NAME: {buf}_ (Enter=OK, Esc=cancel)"
        if kind == "aud_gain":
            return f"AUDIO A{inp['audio_idx'] + 1} GAIN dB (-60..+12): {buf}_ (Enter/Esc)"
        if kind == "aud_pan":
            return f"AUDIO A{inp['audio_idx'] + 1} PAN (-1.0..+1.0): {buf}_ (Enter/Esc)"
        if kind == "aud_clip_off":
            return f"AUDIO A{inp['audio_idx'] + 1} OFFSET ms: {buf}_ (Enter/Esc)"
        if kind == "aud_global_off":
            return f"GLOBAL AUDIO OFFSET ms (neg trims head): {buf}_ (Enter/Esc)"
        if kind == "aud_latency":
            return f"AUDIO LATENCY COMP ms (-500..+500): {buf}_ (Enter/Esc)"
        if kind == "aud_clip_field":
            lbl = inp["field"].upper()
            hint = " (empty=EOF)" if inp["field"] == "trim_out_sec" else ""
            return f"A{inp['audio_idx'] + 1} C{inp['clip_idx'] + 1} {lbl}{hint}: {buf}_ (Enter/Esc)"
        if kind == "mix_val":
            mk = inp["mix_kind"]
            mi = inp["mix_idx"]
            mf = inp["mix_field"].upper()
            who = "MASTER" if mk == "master" else (f"A{mi + 1}" if mk == "audio" else f"TRK{mi + 1}")
            hint = " (L/R/C/-1..1)" if mf == "PAN" else (" (0-127,empty=song)" if mf in ("REV", "CHO") else "")
            return f"MIX {who} {mf}{hint}: {buf}_ (Enter/Esc)"
        if kind == "ctrl_val":
            return f"{inp['label']} ({inp['lo']}..{inp['hi']}): {buf}_ (Enter/Esc)"
        if kind == "ctrl_text":
            return f"{inp['label']}: {buf}_ (Enter/Esc)"
        return buf

    def _handle_input_key(self, key):
        inp = self._input
        kind = inp["kind"]
        if key == 27:  # Esc
            self._input = None
            self.status = ("PRG OVERRIDE cancelled" if kind == "override"
                           else f"{kind.upper()} cancelled")
            return
        if key in (curses.KEY_ENTER, 10, 13):
            self._commit_input()
            return
        if key in (curses.KEY_BACKSPACE, 127, 8):
            inp["buf"] = inp["buf"][:-1]
        else:
            c = key if isinstance(key, str) else (chr(key) if isinstance(key, int) and 32 <= key < 127 else None)
            if c is not None and c.isprintable():
                is_ascii = len(c) == 1 and ord(c) < 128
                if kind == "title":
                    if len((inp["buf"] + c).encode("cp932", "replace")) <= 64:
                        inp["buf"] += c
                elif kind == "memo":
                    if len((inp["buf"] + c).encode("cp932", "replace")) <= 36:
                        inp["buf"] += c
                elif kind == "aud_name":
                    if len(inp["buf"]) < 48:
                        inp["buf"] += c
                elif kind in ("load", "save_as", "rhythm_tbl", "sysex_tbl",
                              "ai_prompt", "ai_import", "sec_suno",
                              "sec_mark", "sec_set", "aud_auto_reg",
                              "aud_comp", "trk_comp", "jump", "ctrl_text"):
                    max_l = inp.get("max_len", 240) if kind == "ctrl_text" else 240
                    if len(inp["buf"]) < max_l:
                        inp["buf"] += c
                elif is_ascii:
                    if kind in ("override", "bend_ovr"):
                        if len(inp["buf"]) < 4:
                            inp["buf"] += c
                    elif kind in ("aud_gain", "aud_pan", "aud_clip_off",
                                  "aud_global_off", "aud_latency", "aud_clip_field"):
                        if (c.isdigit() or c in ".-+") and len(inp["buf"]) < 12:
                            inp["buf"] += c
                    elif kind in ("beat", "song_key", "x_ramp", "loop_range"):
                        if len(inp["buf"]) < 12:
                            inp["buf"] += c
                    elif kind == "tempo":
                        if (c.isdigit() or (c == "." and "." not in inp["buf"])) and len(inp["buf"]) < 7:
                            inp["buf"] += c
                    elif kind in ("ch", "time_base", "same_meas", "sec_del",
                                  "x_gate", "x_quant", "x_merge", "x_minlen", "add_drum"):
                        if c.isdigit() and len(inp["buf"]) < 4:
                            inp["buf"] += c
                    else:  # key / st / play_bias / x_trans / x_vel: digits + leading minus
                        if c.isdigit() and len(inp["buf"]) < 4:
                            inp["buf"] += c
                        elif c == "-" and not inp["buf"]:
                            inp["buf"] += c
        self.status = self._input_prompt()

    def _commit_input(self):
        inp = self._input
        kind, buf = inp["kind"], inp["buf"]
        self._input = None
        if kind == "override":
            ch = inp["ch"]
            b = buf.strip().lower()
            if b in ("", "c"):
                self.player.set_override(ch, None)
                self.status = f"PRG OVERRIDE CH{ch + 1} cleared"
            elif b.isdigit() and 0 <= int(b) <= 127:
                prog = int(b)
                self.player.set_override(ch, prog)
                lbl = self._format_program_label(
                    ch, prog, is_override=True, compact=False
                )
                self.status = f"PRG OVERRIDE CH{ch + 1} -> {prog} {lbl}"
            else:
                self.status = "PRG OVERRIDE: enter a number 0-127"
            return
        if kind == "bend_ovr":
            b = buf.strip().lower()
            if b in ("", "a", "auto", "c"):
                self.player.set_bend_override(None)
                self.status = "BEND RANGE -> AUTO"
            elif b.isdigit() and 1 <= int(b) <= 24:
                val = int(b)
                self.player.set_bend_override(val)
                self.status = f"BEND RANGE -> ±{val} (override)"
            else:
                self.status = "BEND RANGE: enter 1-24 or empty/a for AUTO"
            return
        if kind == "load":
            path = os.path.expanduser(buf.strip())
            if not path:
                self.status = "LOAD cancelled"
                return
            try:
                if path.lower().endswith((".mid", ".midi")):
                    song = format_smf.load_file(path)
                else:
                    song = format_rcp.load_file(path)
            except (model.RcmError, OSError) as exc:
                self.status = f"LOAD FAILED: {exc}"
                return
            self._load_new_song(song, f"LOADED: {path}")
            return
        if kind == "save_as":
            path = os.path.expanduser(buf.strip())
            if not path:
                self.status = "SAVE cancelled"
                return
            self._export_smf(dest_path=path)
            return
        if kind == "jump":
            s = buf.strip()
            try:
                m = int(s)
            except ValueError:
                q = s.lower()
                if not q:
                    self.status = "JUMP cancelled"
                    return
                secs = getattr(self.song, "sections", None) or []
                hit = next((sec for sec in secs if sec.name.lower().startswith(q)), None)
                if hit is None:
                    hit = next((sec for sec in secs if q in sec.name.lower()), None)
                if hit is None:
                    self.status = f"JUMP: no measure or section {buf!r}"
                    return
                m = max(1, min(inp["max_m"], hit.meas + 1))
                self.measure_idx = m - 1
                self.event_idx = 0
                self.sel_anchor = None
                self.edit_buf = ""
                self._fix_field()
                self.status = f"JUMP §{hit.name} -> M{m}/{inp['max_m']}"
                return
            if not 1 <= m <= inp["max_m"]:
                self.status = f"JUMP: enter 1-{inp['max_m']}"
                return
            self.measure_idx = m - 1
            self.event_idx = 0
            self.sel_anchor = None
            self.edit_buf = ""
            self._fix_field()
            self.status = f"MEAS {m}/{inp['max_m']}"
            return
        if kind == "sec_mark":
            nm = buf.strip()
            self._push_undo(f"section M{self.measure_idx + 1}")
            if not nm:
                model.remove_section_marker(self.song, self.measure_idx)
                self.dirty = True
                self.status = f"Removed section marker at M{self.measure_idx + 1}"
            else:
                model.set_section_marker(self.song, self.measure_idx, nm)
                self.dirty = True
                self.status = f"SEC M{self.measure_idx + 1} -> §{nm}"
            return
        if kind == "sec_set":
            parts = [p.strip() for p in buf.split(",", 1)]
            if len(parts) != 2 or not parts[1]:
                self.status = "SEC SET: use meas,name (e.g. 17,Chorus)"
                return
            try:
                m1 = int(parts[0])
            except ValueError:
                self.status = f"SEC SET: invalid meas {parts[0]!r}"
                return
            if m1 < 1:
                self.status = "SEC SET: meas must be >= 1"
                return
            self._push_undo(f"section M{m1}")
            model.set_section_marker(self.song, m1 - 1, parts[1])
            self.dirty = True
            self.status = f"SEC M{m1} -> §{parts[1]}"
            return
        if kind == "sec_del":
            try:
                m1 = int(buf.strip())
            except ValueError:
                self.status = f"SEC DEL: invalid meas {buf!r}"
                return
            self._push_undo(f"del section M{m1}")
            ok = model.remove_section_marker(self.song, m1 - 1)
            self.dirty = True
            self.status = f"SEC M{m1} removed" if ok else f"No section at M{m1}"
            return
        if kind == "sec_suno":
            raw = buf.strip()
            if not raw:
                self.status = "SUNO LYRICS cancelled"
                return
            cand = os.path.expanduser(raw)
            if os.path.isfile(cand):
                try:
                    with open(cand, "r", encoding="utf-8") as fh:
                        text = fh.read()
                except OSError as exc:
                    self.status = f"SUNO LYRICS read failed: {exc}"
                    return
            else:
                text = raw.replace("\\n", "\n")
            self._push_undo("import suno sections")
            imported = model.import_suno_sections(self.song, text, replace=True)
            if not imported:
                self.undo_stack.undo(self.song)
                self.status = "SUNO LYRICS: no [Section] tags found"
                return
            self.dirty = True
            self.status = f"Imported {len(imported)} section markers"
            return
        if kind == "aud_auto_reg":
            ai = inp["audio_idx"]
            if not (0 <= ai < len(self.song.audio_tracks)):
                return
            parts = [p.strip() for p in buf.split(",")]
            if len(parts) < 2:
                self.status = "GAIN AUTO: use start[-end],dB[,ramp]"
                return
            try:
                rng = parts[0]
                if "-" in rng:
                    a_s, b_s = rng.split("-", 1)
                    sm1, em1 = int(a_s.strip()), int(b_s.strip())
                else:
                    sm1, em1 = int(rng), None
                gdb = max(-60.0, min(12.0, float(parts[1])))
                rsec = float(parts[2]) if len(parts) >= 3 and parts[2] else 0.15
            except ValueError:
                self.status = f"GAIN AUTO: invalid {buf!r}"
                return
            if sm1 < 1 or (em1 is not None and em1 < sm1):
                self.status = "GAIN AUTO: invalid measure range"
                return
            at = self.song.audio_tracks[ai]
            self._push_undo(f"gain auto A{ai + 1}")
            at.gain_automation.append(
                model.AudioGainRegion(
                    start_meas=sm1 - 1, end_meas=em1, gain_db=gdb, ramp_sec=max(0.0, rsec),
                )
            )
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            span = f"M{sm1}-M{em1}" if em1 is not None else f"M{sm1}+"
            self.status = f"A{ai + 1} AUTO {span} {gdb:+.1f}dB"
            return
        if kind == "aud_comp":
            ai = inp["audio_idx"]
            parts = buf.strip().split(None, 1)
            if not parts:
                self.status = "AUDIO COMP cancelled"
                return
            try:
                bi = int(parts[0]) - 1
            except ValueError:
                self.status = f"AUDIO COMP: invalid take B {parts[0]!r}"
                return
            ch = parts[1].strip() if len(parts) > 1 else "auto"
            try:
                self._push_undo(f"comp A{ai + 1}+A{bi + 1}")
                res = audio_analysis.comp_audio_takes(
                    self.song, ai, bi, choices=ch, cache=self.player.audio_engine.cache
                )
            except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                self.undo_stack.undo(self.song)
                self.status = f"AUDIO COMP failed: {exc}"
                return
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"COMP A{ai + 1}+A{bi + 1} -> A{res['target_audio_track']} ({res['clips_created']}c)"
            return
        if kind == "trk_comp":
            ti = inp["track_idx"]
            parts = buf.strip().split(None, 1)
            if not parts:
                self.status = "MIDI COMP cancelled"
                return
            try:
                bi = int(parts[0]) - 1
            except ValueError:
                self.status = f"MIDI COMP: invalid take B {parts[0]!r}"
                return
            ch = parts[1].strip() if len(parts) > 1 else "auto"
            try:
                if ch.lower() == "auto":
                    cmp = theory.compare_midi_takes(self.song, ti, bi)
                    cmap = {
                        m["meas"] - 1: ("A" if m["recommended"] in ("A", "tie") else "B")
                        for m in cmp["measures"]
                    }
                else:
                    cmap = model.parse_comp_choices(ch)
                self._push_undo(f"comp TRK{ti + 1}+TRK{bi + 1}")
                res = model.comp_midi_takes(self.song, ti, bi, cmap)
            except ValueError as exc:
                self.status = f"MIDI COMP failed: {exc}"
                return
            self.player.refresh()
            self.dirty = True
            self.status = f"COMP T{ti + 1}+T{bi + 1} -> TRK{res['dest_track']} (A:{res['from_a']} B:{res['from_b']})"
            return
        if kind == "same_meas":
            track = self.track
            if track is None:
                return
            try:
                m = int(buf)
            except ValueError:
                self.status = f"SAME MEAS: invalid measure {buf!r}"
                return
            self._push_undo("set same measure")
            try:
                model.set_same_measure(track, self.measure_idx, m - 1)
            except ValueError as exc:
                self.undo_stack.undo(self.song)
                self.status = f"SAME MEAS: {exc}"
                return
            self.event_idx = 0
            self.sel_anchor = None
            self._after_edit(track)
            self._fix_field()
            self.status = f"MEAS {self.measure_idx + 1} -> SameMeas {m}"
            return
        if kind == "rhythm_tbl":
            parts = [p.strip() for p in buf.split(",")]
            if len(parts) != 4:
                self.status = "RHYTHM: use idx,name,note,gate (e.g. 1,Kick,36,1)"
                return
            try:
                idx = int(parts[0]) - 1
                note = int(parts[2])
                gate = int(parts[3])
            except ValueError:
                self.status = f"RHYTHM: invalid numbers in {buf!r}"
                return
            if not (0 <= idx < 32 and 0 <= note <= 127 and 0 <= gate <= 255):
                self.status = "RHYTHM: idx=1..32, note=0..127, gate=0..255"
                return
            self._push_undo("edit rhythm assign")
            while len(self.song.rhythm_assigns) <= idx:
                self.song.rhythm_assigns.append(
                    {"name": b"", "note_no": 0, "gate_time": 0})
            self.song.rhythm_assigns[idx] = {
                "name": parts[1].encode("cp932", "replace")[:14],
                "note_no": note,
                "gate_time": gate,
            }
            self.dirty = True
            self.status = f"RHYTHM #{idx + 1}: {parts[1]} note={note} gt={gate}"
            return
        if kind == "ctrl_val":
            try:
                v = int(buf.strip())
            except ValueError:
                self.status = f"{inp['label']}: invalid number {buf!r}"
                return
            self._ctrl_commit_value(inp, v)
            return
        if kind == "ctrl_text":
            self._ctrl_commit_text(inp, buf)
            return
        if kind == "sysex_tbl":
            if "," not in buf or "|" not in buf:
                self.status = "USR-EXC: use idx,memo|hex (e.g. 0,Rst|7E 7F 09 01 F7)"
                return
            left, hex_part = buf.split("|", 1)
            idx_s, memo_s = left.split(",", 1)
            try:
                idx = int(idx_s.strip())
                raw_bytes = bytes(int(tok, 16) for tok in hex_part.strip().split())
            except ValueError:
                self.status = f"USR-EXC: invalid format {buf!r}"
                return
            if not 0 <= idx <= 7:
                self.status = "USR-EXC: idx must be 0..7"
                return
            self._push_undo(f"edit user sysex {idx}")
            while len(self.song.user_sysex) <= idx:
                self.song.user_sysex.append((b"", b""))
            self.song.user_sysex[idx] = (
                memo_s.strip().encode("cp932", "replace")[:24],
                raw_bytes[:24],
            )
            self.player.refresh()
            self.dirty = True
            self.status = f"USR-EXC #{idx}: {memo_s.strip()} ({len(raw_bytes[:24])}B)"
            return
        if kind == "ai_prompt":
            mode = inp.get("ai_mode", "accompaniment")
            if "|" in buf:
                rng_s, style = buf.split("|", 1)
            else:
                rng_s, style = buf, ""
            rng_s = rng_s.strip()
            parts = [p.strip() for p in rng_s.split("-")]
            max_m = max(1, self.song.max_measures())
            try:
                if len(parts) == 1:
                    a = b = int(parts[0])
                elif len(parts) == 2:
                    a, b = int(parts[0]), int(parts[1])
                else:
                    raise ValueError
            except ValueError:
                self.status = f"AI: invalid measure range {rng_s!r}"
                return
            a = max(1, min(a, max_m)) - 1
            b = max(1, min(b, max_m)) - 1
            if a > b:
                a, b = b, a
            if mode == "export_prompt":
                prompt = ai_assist.build_context_prompt(
                    self.song, "accompaniment", a, b, self.track_idx, style.strip())
                base_dir = (os.path.dirname(self.song.source_path)
                            if self.song.source_path else os.getcwd())
                dest = os.path.join(base_dir or os.getcwd(), "rcm98_ai_prompt.txt")
                try:
                    ai_assist.save_prompt(prompt, dest)
                except OSError as exc:
                    self.status = f"AI PROMPT EXPORT FAILED: {exc}"
                    return
                self.status = (f"AI PROMPT SAVED: {os.path.basename(dest)} "
                               "(reply JSON -> Ctrl+E -> 6:IMP-JSON)")
                return
            self._start_ai_job(mode, a, b, style.strip())
            return
        if kind == "ai_import":
            path = os.path.expanduser(buf.strip())
            if not path:
                self.status = "AI IMPORT cancelled"
                return
            try:
                rev = ai_assist.load_revision_json(path, self.song)
            except (OSError, ValueError) as exc:
                self.status = f"AI IMPORT FAILED: {exc}"
                return
            self._ai_preview = {
                "mode": "import",
                "target_idx": self.track_idx,
                "revision": rev,
            }
            self.status = "AI PREVIEW: Enter=new track, O=overwrite TRK, Esc=discard"
            return
        if kind == "loop_range":
            s = buf.strip()
            if not s:
                self.player.set_loop(None, None)
                self.status = "LOOP: OFF"
                return
            sep = "-" if "-" in s else ","
            parts = [p.strip() for p in s.split(sep)]
            try:
                if len(parts) == 1:
                    a = b = int(parts[0])
                elif len(parts) == 2:
                    a, b = int(parts[0]), int(parts[1])
                else:
                    raise ValueError
            except ValueError:
                self.status = f"LOOP: invalid range {buf!r}"
                return
            max_m = max(1, self.song.max_measures())
            if not (1 <= a <= max_m and 1 <= b <= max_m):
                self.status = f"LOOP: enter 1-{max_m}"
                return
            self.player.set_loop(a - 1, b - 1)
            la, lb = self.player.loop_range
            self.status = f"LOOP: MEAS {la + 1}-{lb + 1}"
            return
        if kind == "add_drum":
            try:
                note = int(buf)
            except ValueError:
                self.status = f"ADD DRUM: invalid note {buf!r}"
                return
            if not 0 <= note <= 127:
                self.status = "ADD DRUM: enter 0-127"
                return
            self.extra_drum_notes.add(note)
            self.cell_note = note
            dname = rhythm.drum_name(self.song, note, self.player.gm_translate)
            self.status = f"DRUM ROW ADDED: {note} ({dname})"
            return
        if kind == "aud_name":
            ai = inp["audio_idx"]
            if 0 <= ai < len(self.song.audio_tracks):
                self._push_undo(f"rename A{ai + 1}")
                self.song.audio_tracks[ai].name = buf.strip() or f"Audio{ai + 1}"
                self.dirty = True
                self.status = f"A{ai + 1} NAME -> {self.song.audio_tracks[ai].name}"
            return
        if kind == "aud_gain":
            ai = inp["audio_idx"]
            try:
                val = max(-60.0, min(12.0, float(buf.strip())))
            except ValueError:
                self.status = f"AUDIO GAIN: invalid {buf!r}"
                return
            if 0 <= ai < len(self.song.audio_tracks):
                self._push_undo(f"gain A{ai + 1}")
                self.song.audio_tracks[ai].gain_db = val
                self.dirty = True
                self.status = f"A{ai + 1} GAIN -> {val:+.1f}dB"
            return
        if kind == "aud_pan":
            ai = inp["audio_idx"]
            try:
                val = max(-1.0, min(1.0, float(buf.strip())))
            except ValueError:
                self.status = f"AUDIO PAN: invalid {buf!r}"
                return
            if 0 <= ai < len(self.song.audio_tracks):
                self._push_undo(f"pan A{ai + 1}")
                self.song.audio_tracks[ai].pan = val
                self.dirty = True
                self.status = f"A{ai + 1} PAN -> {self._fmt_pan(val)}"
            return
        if kind == "aud_clip_off":
            ai = inp["audio_idx"]
            try:
                val = float(buf.strip())
            except ValueError:
                self.status = f"AUDIO OFFSET: invalid {buf!r}"
                return
            if 0 <= ai < len(self.song.audio_tracks) and self.song.audio_tracks[ai].clips:
                self._push_undo(f"offset A{ai + 1}")
                self.song.audio_tracks[ai].clips[0].offset_ms = val
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                self.status = f"A{ai + 1} OFFSET -> {val:+.1f}ms"
            return
        if kind == "aud_global_off":
            try:
                val = float(buf.strip())
            except ValueError:
                self.status = f"GLOBAL OFFSET: invalid {buf!r}"
                return
            self._push_undo("global audio offset")
            self.song.audio_offset_ms = val
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"GLOBAL AUDIO OFFSET -> {val:+.1f}ms"
            return
        if kind == "aud_latency":
            try:
                val = max(-500.0, min(500.0, float(buf.strip())))
            except ValueError:
                self.status = f"LATENCY: invalid {buf!r}"
                return
            self._push_undo("audio latency")
            self.song.audio_latency_ms = val
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"AUDIO LATENCY -> {val:+.1f}ms"
            return
        if kind == "mix_val":
            mk = inp["mix_kind"]
            mi = inp["mix_idx"]
            mf = inp["mix_field"]
            s = buf.strip()
            try:
                self._push_undo(f"mixer {mk} {mi + 1} {mf}")
                if mf == "vol":
                    val = max(-60.0, min(12.0, float(s)))
                    if mk == "midi":
                        self.song.tracks[mi].mix.gain_db = round(val, 2)
                        msg = f"TRK{mi + 1} VOL -> {val:+.1f}dB"
                    elif mk == "audio":
                        self.song.audio_tracks[mi].gain_db = round(val, 2)
                        msg = f"A{mi + 1} VOL -> {val:+.1f}dB"
                    else:
                        self.song.master_mix.gain_db = round(val, 2)
                        msg = f"MASTER VOL -> {val:+.1f}dB"
                elif mf == "pan":
                    pval = mixer_mod.parse_pan(s)
                    if mk == "midi":
                        self.song.tracks[mi].mix.pan = round(pval, 4)
                        msg = f"TRK{mi + 1} PAN -> {mixer_mod.fmt_pan(pval)}"
                    elif mk == "audio":
                        self.song.audio_tracks[mi].pan = round(pval, 4)
                        msg = f"A{mi + 1} PAN -> {mixer_mod.fmt_pan(pval)}"
                    else:
                        self.undo_stack.undo(self.song)
                        return
                elif mf in ("low", "mid", "hi"):
                    attr = {"low": "low_db", "mid": "mid_db", "hi": "high_db"}[mf]
                    val = round(max(-12.0, min(12.0, float(s))), 2)
                    if mk == "midi":
                        setattr(self.song.tracks[mi].mix.eq, attr, val)
                        msg = f"TRK{mi + 1} {mf.upper()} -> {val:+.1f}dB"
                    elif mk == "audio":
                        setattr(self.song.audio_tracks[mi].eq, attr, val)
                        msg = f"A{mi + 1} {mf.upper()} -> {val:+.1f}dB"
                    else:
                        setattr(self.song.master_mix.eq, attr, val)
                        msg = f"MASTER {mf.upper()} -> {val:+.1f}dB"
                elif mf in ("rev", "cho") and mk == "midi":
                    attr = "reverb_send" if mf == "rev" else "chorus_send"
                    if not s or s == "-":
                        setattr(self.song.tracks[mi].mix, attr, None)
                        msg = f"TRK{mi + 1} {mf.upper()} -> song"
                    else:
                        val = max(0, min(127, int(s)))
                        setattr(self.song.tracks[mi].mix, attr, val)
                        msg = f"TRK{mi + 1} {mf.upper()} -> {val}"
                else:
                    self.undo_stack.undo(self.song)
                    return
            except ValueError:
                self.undo_stack.undo(self.song)
                self.status = f"MIX {mf.upper()}: invalid {buf!r}"
                self._mixer_status_until = time.monotonic() + 2.0
                return
            self.dirty = True
            self.status = msg
            self._mixer_status_until = time.monotonic() + 2.0
            return
        if kind == "aud_clip_field":
            ai, ci, fld = inp["audio_idx"], inp["clip_idx"], inp["field"]
            if not (0 <= ai < len(self.song.audio_tracks)):
                return
            at = self.song.audio_tracks[ai]
            if not (0 <= ci < len(at.clips)):
                return
            c = at.clips[ci]
            s = buf.strip()
            if fld == "trim_out_sec" and s == "":
                self._push_undo(f"clear A{ai + 1} trim_out")
                c.trim_out_sec = None
                self.player.audio_engine.mark_dirty()
                self.dirty = True
                self.status = f"A{ai + 1} C{ci + 1} OUT -> EOF"
                return
            try:
                val = float(s)
            except ValueError:
                self.status = f"{fld.upper()}: invalid {buf!r}"
                return
            self._push_undo(f"edit A{ai + 1} C{ci + 1} {fld}")
            if fld == "start_meas":
                c.start_meas = max(0, int(round(val)) - 1)
            elif fld == "start_tick":
                c.start_tick = max(0, int(round(val)))
            elif fld == "offset_ms":
                c.offset_ms = val
            elif fld == "trim_in_sec":
                c.trim_in_sec = max(0.0, val)
            elif fld == "trim_out_sec":
                c.trim_out_sec = None if val < 0 else val
            elif fld == "gain_db":
                c.gain_db = max(-60.0, min(12.0, val))
            elif fld == "fade_in_sec":
                c.fade_in_sec = max(0.0, val)
            elif fld == "fade_out_sec":
                c.fade_out_sec = max(0.0, val)
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"A{ai + 1} C{ci + 1} {fld.upper()} updated"
            return
        if kind in ("x_trans", "x_vel", "x_ramp", "x_gate", "x_quant", "x_merge", "x_minlen"):
            track = self.track
            if track is None or not track.measures:
                return
            mi = self.measure_idx
            measure = track.measures[mi]
            if not measure:
                self.status = "Empty measure: nothing to transform"
                return
            if self.sel_anchor is not None:
                lo, hi = sorted((self.sel_anchor, self.event_idx))
            else:
                lo, hi = 0, len(measure) - 1
            if kind == "x_ramp":
                sep = "-" if "-" in buf else ","
                parts = [p.strip() for p in buf.split(sep)]
                if len(parts) != 2:
                    self.status = "VEL RAMP: use start-end (e.g. 40-110)"
                    return
                try:
                    sv, ev = int(parts[0]), int(parts[1])
                except ValueError:
                    self.status = f"VEL RAMP: invalid {buf!r}"
                    return
                self._push_undo("vel ramp")
                n = model.transform_velocity_ramp(track, mi, lo, hi, sv, ev)
                self._after_edit(track)
                self.status = f"VEL RAMP {sv}->{ev} ({n} notes)"
                return
            try:
                v = int(buf)
            except ValueError:
                self.status = f"{kind.upper()}: invalid number {buf!r}"
                return
            if kind == "x_trans":
                if not -48 <= v <= 48:
                    self.status = "TRANSPOSE: enter -48..48"
                    return
                self._push_undo("transpose")
                n = model.transform_transpose(track, mi, lo, hi, v)
                self._after_edit(track)
                self.status = f"TRANSPOSE {v:+d} ({n} notes)"
            elif kind == "x_vel":
                if not -127 <= v <= 127:
                    self.status = "VEL OFFSET: enter -127..127"
                    return
                self._push_undo("vel offset")
                n = model.transform_velocity_offset(track, mi, lo, hi, v)
                self._after_edit(track)
                self.status = f"VEL {v:+d} ({n} notes)"
            elif kind == "x_gate":
                if not 1 <= v <= 400:
                    self.status = "GATE RATIO: enter 1..400"
                    return
                self._push_undo("gate ratio")
                n = model.transform_gate_ratio(self.song, track, mi, lo, hi, v)
                self._after_edit(track)
                self.status = f"GATE {v}% ({n} notes)"
            elif kind == "x_quant":
                if v < 2:
                    self.status = "QUANTIZE: grid must be >= 2"
                    return
                self._push_undo("quantize")
                n = model.transform_quantize(self.song, track, mi, lo, hi, v)
                self._after_edit(track)
                self.status = f"QUANTIZE grid={v} ({n} moved)"
            elif kind == "x_merge":
                self._push_undo("merge splits")
                res = model.transform_merge_splits(self.song, track, mi, lo, hi, max(0, v))
                self._after_edit(track)
                self.status = f"MERGE SPLITS gap<={max(0, v)} ({res['merged']} merged)"
            elif kind == "x_minlen":
                if v < 2:
                    self.status = "MIN LEN: enter >= 2 ticks"
                    return
                self._push_undo("min duration")
                res = model.transform_min_duration(self.song, track, mi, lo, hi, v, mode="remove")
                self._after_edit(track)
                self.status = f"MIN LEN >={v} ({res['removed']} removed)"
            return
        if kind == "title":
            self._push_undo("set title")
            self.song.title = buf.encode("cp932", "replace")[:64]
            self.dirty = True
            self.status = f"TITLE = {self.song.title_text()}"
            return
        if kind == "tempo":
            try:
                v = round(float(buf), 3)
            except ValueError:
                self.status = f"TEMPO: invalid number {buf!r}"
                return
            if not 20.0 <= v <= 300.0:
                self.status = "TEMPO: enter 20-300"
                return
            self._push_undo("set tempo")
            model.set_song_tempo(self.song, v)
            self.player.refresh()
            self.dirty = True
            self.status = f"TEMPO = {model.format_tempo(v)}"
            return
        if kind == "beat":
            parts = buf.strip().split("/")
            if len(parts) != 2:
                self.status = "BEAT: use N/D format (e.g. 4/4)"
                return
            try:
                bn, bd = int(parts[0]), int(parts[1])
            except ValueError:
                self.status = f"BEAT: invalid {buf!r}"
                return
            if not (1 <= bn <= 32 and bd in (1, 2, 4, 8, 16, 32)):
                self.status = "BEAT: N=1..32, D in {1,2,4,8,16,32}"
                return
            self._push_undo("set time sig")
            self.song.beat_n, self.song.beat_d = bn, bd
            self.player.refresh()
            self.dirty = True
            self.status = f"TIME SIG = {bn}/{bd}"
            return
        if kind == "song_key":
            try:
                kb = model.parse_key_name(buf)
            except ValueError:
                self.status = f"SONG KEY: unknown key {buf!r}"
                return
            self._push_undo("set key")
            self.song.key = kb
            self.dirty = True
            self.status = f"SONG KEY = {key_name(kb)}"
            return
        if kind == "time_base":
            try:
                v = int(buf)
            except ValueError:
                self.status = f"TIME BASE: invalid number {buf!r}"
                return
            if not 24 <= v <= 960:
                self.status = "TIME BASE: enter 24-960"
                return
            self._push_undo("set time base")
            self.song.time_base = v
            self.player.refresh()
            self.dirty = True
            self.status = f"TIME BASE = {v}"
            return
        if kind == "play_bias":
            try:
                v = int(buf)
            except ValueError:
                self.status = f"PLAY BIAS: invalid number {buf!r}"
                return
            if not -63 <= v <= 63:
                self.status = "PLAY BIAS: enter -63..63"
                return
            self._push_undo("set play bias")
            self.song.play_bias = v
            self.player.refresh()
            self.dirty = True
            self.status = f"PLAY BIAS = {v:+d}"
            return
        track = self.song.tracks[inp["track_idx"]]
        label = f"TRK{inp['track_idx'] + 1}"
        if kind == "memo":
            self._push_undo(f"memo {label}")
            track.memo = buf.encode("cp932", "replace")[:36]
            self.dirty = True
            self.status = f"MEMO {label} = {track.memo_text()}"
            return
        try:
            v = int(buf)
        except ValueError:
            self.status = f"{kind.upper()} SET: invalid number {buf!r}"
            return
        if kind == "ch":
            if not 0 <= v <= 16:
                self.status = "CH SET: enter 0 (OFF) or 1-16"
                return
            self._push_undo(f"ch {label}")
            track.midi_ch = v - 1
            self.status = f"CH {label} -> {'OFF' if v == 0 else v}"
        elif kind == "key":
            if not -63 <= v <= 63:
                self.status = "KEY SET: enter -63..63"
                return
            self._push_undo(f"key {label}")
            track.key_shift = v if v >= 0 else v + 0x80
            self.status = f"KEY {label} -> {v:+d}"
        elif kind == "st":
            if not -480 <= v <= 480:
                self.status = "ST+ SET: enter -480..480"
                return
            self._push_undo(f"st+ {label}")
            track.st_shift = v
            self.status = f"ST+ {label} -> {v:+d}"
        else:
            return
        self.player.refresh()
        self.dirty = True

    def _default_save_path(self):
        src = self.song.source_path or ""
        directory = os.path.dirname(src) or os.getcwd()
        stem = (os.path.splitext(os.path.basename(src))[0]
                if src else (self.song.title_text() or "untitled"))
        return os.path.join(directory, stem + ".g36")

    def _default_export_path(self):
        src = self.song.source_path or ""
        directory = os.path.dirname(src) or os.getcwd()
        stem = (os.path.splitext(os.path.basename(src))[0]
                if src else (self.song.title_text() or "untitled"))
        name = stem + "_edited.mid" \
            if src.lower().endswith((".mid", ".smf")) else stem + ".mid"
        return os.path.join(directory, name)

    def _export_smf(self, dest_path=None):
        dest = dest_path or self._default_export_path()
        lower = dest.lower()
        if lower.endswith(render_mod.AUDIO_EXTS):
            if self._render_busy:
                self.status = "RENDER already in progress..."
                return
            song_snap = copy.deepcopy(self.song)
            gm_tr = bool(self.player.gm_translate)
            prg_ovr = dict(self.player.program_overrides)
            bend_ovr = self.player.bend_override
            self._render_busy = True
            self.status = f"RENDERING {os.path.basename(dest)}..."

            def _worker():
                try:
                    info = render_mod.render_audio(
                        song_snap,
                        dest,
                        gm_translate=gm_tr,
                        program_overrides=prg_ovr,
                        bend_override=bend_ovr,
                        overwrite=True,
                    )
                    self._render_result = ("ok", info)
                except Exception as exc:
                    self._render_result = ("err", str(exc))

            threading.Thread(target=_worker, daemon=True).start()
            return
        try:
            if lower.endswith((".rcp", ".r36")):
                stats = format_rcp_export.export_rcp(self.song, dest)
                msg = (f"SAVED RCP: {stats['path']} "
                       f"({stats['tracks']} tracks, {stats['events']} events)")
                warns = stats.get("warnings") or []
                if warns:
                    msg = f"SAVED RCP (LEGACY WARN: {warns[0]})"
            elif lower.endswith(".g36"):
                stats = format_rcp_export.export_g36(self.song, dest)
                msg = (f"SAVED G36: {stats['path']} "
                       f"({stats['tracks']} tracks, {stats['events']} events)")
                warns = stats.get("warnings") or []
                if warns:
                    msg += f" [WARN: {warns[0]}]"
            else:
                stats = format_smf_export.export_smf(self.song, dest)
                msg = (f"EXPORTED: {stats['path']} "
                       f"({stats['tracks']} tracks, {stats['notes']} notes)")
        except Exception as exc:
            self.status = f"EXPORT FAILED: {exc}"
            return
        saved_ctrls = []
        if lower.endswith((".rcp", ".r36", ".g36")):
            for ck, cdirty in list(self.song.ctrl_dirty.items()):
                if cdirty and ck in self.song.ctrl_paths:
                    try:
                        format_ctrl.save_ctrl_file(self.song, ck)
                        saved_ctrls.append(ck)
                    except (model.RcmError, OSError) as exc:
                        msg += f" [CTRL {ck} SAVE ERR: {exc}]"
        if saved_ctrls:
            msg += f" (+{','.join(saved_ctrls)})"
        self.dirty = any(self.song.ctrl_dirty.values())
        self.status = msg

    # -- edit-screen helpers ----------------------------------------------
    def _cur_event(self):
        track = self.track
        if track is None or not track.measures:
            return None
        measure = track.measures[min(self.measure_idx,
                                     len(track.measures) - 1)]
        if not measure:
            return None
        return measure[min(self.event_idx, len(measure) - 1)]

    def _fix_field(self):
        """Keep the field cursor on a field the current event has."""
        ev = self._cur_event()
        if ev is None:
            self.field = "note"
            return
        fields = model.event_fields(ev)
        if self.field not in fields:
            self.field = fields[0] if fields else "note"

    def _land_field(self, was_note):
        """Field placement after the event cursor moves: landing on a
        note event from a non-note event puts the cursor on the NOTE
        field, so letter-key note input works without a manual field
        move.  Otherwise the usual applicability fix applies."""
        ev = self._cur_event()
        if ev is not None and ev[0] < 0x80 and not was_note:
            self.field = "note"
            return
        self._fix_field()

    def _after_edit(self, track):
        model.rebuild_extracted(track)
        self._invalidate_chords()
        self.player.refresh()
        self.dirty = True

    def _set_field(self, field, value):
        track = self.track
        if track is None or not track.measures:
            return
        mi = self.measure_idx
        measure = track.measures[mi]
        if not measure:
            return
        ei = min(self.event_idx, len(measure) - 1)
        self._push_undo(f"set {field}")
        try:
            new = model.set_event_field(self.song, track, mi, ei,
                                        field, value)
        except ValueError as exc:
            self.undo_stack.undo(self.song)
            self.status = f"EDIT ERROR: {exc}"
            return
        self._after_edit(track)
        self.status = f"{field.upper()} = {_field_value(new, field)}"

    def _commit_edit_buffer(self):
        """Commit the pending digit buffer to the current field."""
        if not self.edit_buf:
            return
        buf, self.edit_buf = self.edit_buf, ""
        track = self.track
        if track is None or not track.measures:
            return
        mi = self.measure_idx
        measure = track.measures[mi]
        if not measure:
            return
        ei = min(self.event_idx, len(measure) - 1)
        self._push_undo(f"set {self.field}")
        try:
            new = model.set_event_field(self.song, track, mi, ei,
                                        self.field, int(buf))
        except ValueError as exc:
            self.undo_stack.undo(self.song)
            self.status = f"EDIT ERROR: {exc}"
            return
        self._after_edit(track)
        self.status = f"{self.field.upper()} = {_field_value(new, self.field)}"

    def _audition_cur_note(self):
        """Play the currently selected note when auto-audition is enabled."""
        if not self.auto_audition:
            return
        track = self.track
        ev = self._cur_event()
        if track is None or ev is None or ev[0] >= 0x80:
            return
        ks = _key_shift_display(track, self.song)
        ch = track.ch_no if track.ch_no >= 0 else 0
        self.player.play_note(ch, max(0, min(127, ev[0] + ks)), ev[3] or 100)

    def _handle_help_key(self, key):
        rows, _cols = self.win.getmaxyx()
        body_h = max(1, rows - 3)
        max_scroll = max(0, len(HELP_LINES) - body_h)
        if key in (ord("?"), 27, ord("q"), ord("Q"), curses.KEY_ENTER, 10, 13):
            self.show_help = False
            self.status = "HELP closed"
        elif key in (curses.KEY_DOWN, ord("j"), ord("J")):
            self.help_scroll = min(max_scroll, self.help_scroll + 1)
        elif key in (curses.KEY_UP, ord("k"), ord("K")):
            self.help_scroll = max(0, self.help_scroll - 1)
        elif key in (curses.KEY_NPAGE, 32):
            self.help_scroll = min(max_scroll, self.help_scroll + max(1, body_h - 2))
        elif key in (curses.KEY_PPAGE, ord("b"), ord("B")):
            self.help_scroll = max(0, self.help_scroll - max(1, body_h - 2))
        elif key == curses.KEY_HOME:
            self.help_scroll = 0
        elif key == curses.KEY_END:
            self.help_scroll = max_scroll

    def _handle_audio_edit_key(self, key):
        pair = self._cur_audio_track()
        if pair is None:
            self.screen = "track"
            return
        ai, at = pair
        clips = at.clips
        if key == 27:  # Esc -> back to track screen
            self.screen = "track"
            self.wide = False
            return
        if key in (ord("z"), ord("Z")):
            self.wide = not self.wide
            self.status = "WIDE VIEW: ON" if self.wide else "WIDE VIEW: OFF"
            return
        if key in (ord("m"), ord("M")):
            self.player.play(0)
            self.status = "PLAY"
            return
        if key in (ord("p"), ord("P")):
            self._play_from_measure(self.audio_view_meas)
            return
        if key in (ord("t"), ord("T")):
            self._push_undo(f"mute A{ai + 1}")
            at.muted = not at.muted
            if self.player.state == "playing":
                self.player.sync_mute_solo()
            self.dirty = True
            self.status = f"A{ai + 1} {'MUTE' if at.muted else 'PLAY'}"
            return
        if key == 32:  # Space -> SOLO toggle
            self._push_undo(f"solo A{ai + 1}")
            at.solo = not at.solo
            if self.player.state == "playing":
                self.player.sync_mute_solo()
            self.dirty = True
            self.status = f"A{ai + 1} {'SOLO ON' if at.solo else 'SOLO OFF'}"
            return
        if key in (ord("a"), ord("A")):
            self._open_file_browser("audio_clip")
            return
        if key in (ord("c"), ord("C")):
            self._open_menu("aud_to_midi")
            return
        if key in (ord("g"), ord("G")):
            self._open_menu("aud_auto")
            return
        if key == 9:  # Tab -> next audio track
            self.audio_track_idx = (ai + 1) % len(self.song.audio_tracks)
            self.audio_clip_idx = 0
            return
        if key == curses.KEY_BTAB:
            self.audio_track_idx = (ai - 1) % len(self.song.audio_tracks)
            self.audio_clip_idx = 0
            return
        if key == ord("["):
            cur = AUDIO_ZOOM_STEPS.index(self.audio_zoom_meas) if self.audio_zoom_meas in AUDIO_ZOOM_STEPS else 2
            self.audio_zoom_meas = AUDIO_ZOOM_STEPS[max(0, cur - 1)]
            self.status = f"ZOOM: {self.audio_zoom_meas}M"
            return
        if key == ord("]"):
            cur = AUDIO_ZOOM_STEPS.index(self.audio_zoom_meas) if self.audio_zoom_meas in AUDIO_ZOOM_STEPS else 2
            self.audio_zoom_meas = AUDIO_ZOOM_STEPS[min(len(AUDIO_ZOOM_STEPS) - 1, cur + 1)]
            self.status = f"ZOOM: {self.audio_zoom_meas}M"
            return
        if key in (curses.KEY_NPAGE, 14):  # PgDn / Ctrl+N
            self.audio_view_meas += self.audio_zoom_meas
            return
        if key in (curses.KEY_PPAGE, 2):  # PgUp / Ctrl+B
            self.audio_view_meas = max(0, self.audio_view_meas - self.audio_zoom_meas)
            return
        if key == curses.KEY_RIGHT:
            fi = AUDIO_CLIP_FIELDS.index(self.audio_field) if self.audio_field in AUDIO_CLIP_FIELDS else 0
            self.audio_field = AUDIO_CLIP_FIELDS[(fi + 1) % len(AUDIO_CLIP_FIELDS)]
            return
        if key == curses.KEY_LEFT:
            fi = AUDIO_CLIP_FIELDS.index(self.audio_field) if self.audio_field in AUDIO_CLIP_FIELDS else 0
            self.audio_field = AUDIO_CLIP_FIELDS[(fi - 1) % len(AUDIO_CLIP_FIELDS)]
            return
        if not clips:
            return
        ci = max(0, min(self.audio_clip_idx, len(clips) - 1))
        self.audio_clip_idx = ci
        c = clips[ci]
        if key == curses.KEY_DOWN:
            self.audio_clip_idx = min(len(clips) - 1, ci + 1)
            return
        if key == curses.KEY_UP:
            self.audio_clip_idx = max(0, ci - 1)
            return
        if key in (ord("n"), ord("N")):
            ok = self.player.audio_engine.audition_clip(ai, ci, max_sec=4.0)
            self.status = f"AUDITION A{ai + 1} C{ci + 1}" if ok else "AUDITION failed (file missing?)"
            return
        if key in (ord("x"), ord("X"), curses.KEY_DC, curses.KEY_BACKSPACE, 127, 8):
            self._push_undo(f"delete A{ai + 1} C{ci + 1}")
            del at.clips[ci]
            self.audio_clip_idx = max(0, min(ci, len(at.clips) - 1))
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"Deleted clip from A{ai + 1}"
            return
        if key in (curses.KEY_ENTER, 10, 13):
            fld = self.audio_field
            if fld == "start_meas":
                cur_s = str(c.start_meas + 1)
            elif fld == "trim_out_sec":
                cur_s = "" if c.trim_out_sec is None else f"{c.trim_out_sec:.2f}"
            else:
                cur_s = str(getattr(c, fld))
            self._start_input("aud_clip_field", buf=cur_s, audio_idx=ai, clip_idx=ci, field=fld)
            return
        if key in (ord("+"), ord("="), ord("-"), ord("_"), ord(">"), ord("<")):
            sign = 1 if key in (ord("+"), ord("="), ord(">")) else -1
            big = key in (ord(">"), ord("<"))
            fld = self.audio_field
            self._push_undo(f"nudge A{ai + 1} C{ci + 1} {fld}")
            if fld == "start_meas":
                c.start_meas = max(0, c.start_meas + sign * (4 if big else 1))
            elif fld == "start_tick":
                c.start_tick = max(0, c.start_tick + sign * (48 if big else 12))
            elif fld == "offset_ms":
                c.offset_ms = round(c.offset_ms + sign * (10.0 if big else 1.0), 2)
            elif fld == "trim_in_sec":
                c.trim_in_sec = round(max(0.0, c.trim_in_sec + sign * (0.5 if big else 0.05)), 3)
            elif fld == "trim_out_sec":
                base = c.trim_out_sec
                if base is None:
                    probed = format_project.probe_audio_file(
                        format_project.resolve_audio_path(c.path, self.song.source_path))
                    base = float(probed.get("duration_sec") or 1.0)
                c.trim_out_sec = round(max(0.0, base + sign * (0.5 if big else 0.05)), 3)
            elif fld == "gain_db":
                c.gain_db = round(max(-60.0, min(12.0, c.gain_db + sign * (3.0 if big else 0.5))), 1)
            elif fld in ("fade_in_sec", "fade_out_sec"):
                cur_v = getattr(c, fld)
                setattr(c, fld, round(max(0.0, cur_v + sign * (0.5 if big else 0.05)), 3))
            self.player.audio_engine.mark_dirty()
            self.dirty = True
            self.status = f"A{ai + 1} C{ci + 1} {fld.upper()} updated"

    def _handle_key(self, key):
        song = self.song
        if self.show_help:
            self._handle_help_key(key)
            return
        if self._ai_preview is not None:
            self._handle_ai_preview_key(key)
            return
        if self._inst_picker is not None:
            self._handle_inst_picker_key(key)
            return
        if self._synth_picker is not None:
            self._handle_synth_picker_key(key)
            return
        if self._fb is not None:
            self._handle_fb_key(key)
            return
        if self._menu is not None:
            self._handle_menu_key(key)
            return
        if self._input is not None:
            self._handle_input_key(key)
            return
        if isinstance(key, str):
            return
        if key == ord("?"):
            self.show_help = True
            if self.screen == "edit":
                target_hdr = ("RHYTHM MATRIX MODE"
                              if self._matrix_view(self.track) is not None
                              else "EDIT SCREEN")
                self.help_scroll = next(
                    (i for i, (txt, hdr) in enumerate(HELP_LINES)
                     if hdr and txt.startswith(target_hdr)), 0)
            else:
                self.help_scroll = 0
            return
        # Note-name input takes precedence over every other letter key
        # (in particular 'g' over the GM-MAP toggle) while the field
        # cursor sits on the NOTE field of a note event.  In rhythm
        # matrix mode the letters belong to the matrix / GM-MAP keys.
        if self.screen == "edit" and self.field == "note" \
                and key in _NOTE_INPUT_KEYS \
                and self._matrix_view(self.track) is None:
            ev = self._cur_event()
            if ev is not None and ev[0] < 0x80:
                if key == ord("#"):
                    self._set_field("note", ev[0] + 1)
                else:
                    pc = _PITCH_CLASS[chr(key).lower()]
                    new_note = (ev[0] // 12) * 12 + pc
                    if new_note > 127:
                        new_note -= 12
                    self._set_field("note", new_note)
                self._audition_cur_note()
                return
        # Playback keys work on both screens.
        if key in (curses.KEY_F1,):
            self.player.play(0)
            self.status = "PLAY"
            return
        if key in (curses.KEY_F2,):
            self._play_from_measure(self.measure_idx)
            return
        if key in (curses.KEY_F3,):
            self.player.resume()
            self.status = "RESUME"
            return
        if key in (curses.KEY_F4,):
            self.player.pause()
            self.status = "PAUSE"
            return
        if key in (curses.KEY_F5,):
            self.player.stop()
            self.status = "STOP"
            return
        if key in (curses.KEY_F10,) or key in (ord("q"), ord("Q")):
            if self.dirty:
                self._open_menu("confirm_quit")
            else:
                self.running = False
            return
        if key in (ord("g"), ord("G")) and self.screen != "audio_edit":
            self.player.gm_translate = not self.player.gm_translate
            label = "GS-MAP" if self.player.song_kind == "gs" else "GM-MAP"
            self.status = (f"{label}: ON" if self.player.gm_translate
                           else f"{label}: OFF")
            return
        if key in (ord("u"), ord("U")):
            self._do_undo()
            return
        if key == 18:  # Ctrl+R -> Redo
            self._do_redo()
            return
        if key == 12:  # Ctrl+L -> measure loop range
            cur = ""
            if self.player.loop_range is not None:
                la, lb = self.player.loop_range
                cur = f"{la + 1}-{lb + 1}"
            self._start_input("loop_range", buf=cur)
            return
        if key == 11:  # Ctrl+K -> metronome click toggle
            self.player.metronome = not self.player.metronome
            self.status = ("METRONOME: ON" if self.player.metronome
                           else "METRONOME: OFF")
            return
        if key == 5:  # Ctrl+E -> AI Assist menu (or cancel prompt if busy)
            self._open_menu("ai_busy" if self._ai_busy else "ai_menu")
            return

        if self.screen == "audio_edit":
            self._handle_audio_edit_key(key)
            return

        if self.screen == "mixer":
            self._handle_mixer_key(key)
            return

        if self.screen == "ctrl_edit":
            self._handle_ctrl_key(key)
            return

        if self.screen == "track":
            atracks = self.song.audio_tracks
            if key in (9, ord("f"), ord("F")):
                self._open_mixer_screen()
                return
            if key == curses.KEY_DOWN:
                if not self.on_audio_track:
                    if self.track_idx < len(song.tracks) - 1:
                        self.track_idx += 1
                    elif atracks:
                        self.on_audio_track = True
                        self.audio_track_idx = 0
                else:
                    self.audio_track_idx = min(self.audio_track_idx + 1, max(0, len(atracks) - 1))
            elif key == curses.KEY_UP:
                if self.on_audio_track:
                    if self.audio_track_idx > 0:
                        self.audio_track_idx -= 1
                    else:
                        self.on_audio_track = False
                        self.track_idx = max(0, len(song.tracks) - 1)
                else:
                    self.track_idx = max(self.track_idx - 1, 0)
            elif key in (ord("a"), ord("A")):
                self._open_menu("aud_add")
            elif key in (ord("v"), ord("V")):
                self.show_chords = not self.show_chords
                if self.show_chords:
                    ck, _cl = self._get_chord_labels()
                    self.status = f"CHORD LANE ON [{ck}] ([:prev ]:next)"
                else:
                    self.status = "CHORD LANE OFF"
            elif self.show_chords and key == ord("["):
                self.chord_view_meas = max(0, self.chord_view_meas - 4)
                self.status = f"CHORD BAR -> {self.chord_view_meas + 1}"
            elif self.show_chords and key == ord("]"):
                max_m = max(1, self.song.max_measures())
                self.chord_view_meas = min(max(0, max_m - 1), self.chord_view_meas + 4)
                self.status = f"CHORD BAR -> {self.chord_view_meas + 1}"
            elif key in (ord("x"), ord("X")):
                self._cycle_ab_preview()
            elif key in (curses.KEY_ENTER, 10, 13):
                if self.on_audio_track and atracks:
                    self.screen = "audio_edit"
                    self.audio_clip_idx = 0
                    self.audio_field = "start_meas"
                    self.wide = False
                elif song.tracks:
                    self.screen = "edit"
                    self.measure_idx = 0
                    self.event_idx = 0
                    self.field = "note"
                    self.edit_buf = ""
                    self.sel_anchor = None
                    self.rhythm_override = None
                    self.lane_param = None
                    self.wide = False
            elif key in (ord("h"), ord("H")):
                self._open_menu("conf")
            elif key in (ord("l"), ord("L")):
                if self.dirty:
                    self._open_menu("confirm_load")
                else:
                    self._open_file_browser("load")
            elif key in (ord("n"), ord("N")):
                if self.dirty:
                    self._open_menu("confirm_new")
                else:
                    self._load_new_song(model.new_song(), "NEW SONG created")
            elif key == curses.KEY_F6:
                self._open_file_browser("save")
            elif key == curses.KEY_F7:
                self._port_choices = player_mod.list_output_ports()
                self._open_menu("port_sel")
            elif key == curses.KEY_F8:
                self._open_menu("tables")
            elif key == curses.KEY_F9:
                self._open_synth_picker()
            elif key in (ord("m"), ord("M")):
                self.player.play(0)
                self.status = "PLAY"
            elif key in (ord("p"), ord("P")):
                self._play_from_measure(0)
            elif self.on_audio_track and atracks:
                ai, at = self._cur_audio_track()
                if key in (ord("t"), ord("T")):
                    self._push_undo(f"mute A{ai + 1}")
                    at.muted = not at.muted
                    if self.player.state == "playing":
                        self.player.sync_mute_solo()
                    self.dirty = True
                    self.status = f"A{ai + 1} {'MUTE' if at.muted else 'PLAY'}"
                elif key == 32:
                    self._push_undo(f"solo A{ai + 1}")
                    at.solo = not at.solo
                    if self.player.state == "playing":
                        self.player.sync_mute_solo()
                    self.dirty = True
                    self.status = f"A{ai + 1} {'SOLO ON' if at.solo else 'SOLO OFF'}"
                elif key in (ord("e"), ord("E")):
                    self._start_input("aud_name", buf=at.name, audio_idx=ai)
                elif key in (ord("k"), ord("K")):
                    self._start_input("aud_gain", buf=f"{at.gain_db:.1f}", audio_idx=ai)
                elif key in (ord("o"), ord("O")):
                    self._start_input("aud_pan", buf=f"{at.pan:.2f}", audio_idx=ai)
                elif key in (ord("s"), ord("S")) and at.clips:
                    self._start_input("aud_clip_off", buf=f"{at.clips[0].offset_ms:.1f}", audio_idx=ai)
                elif key in (ord("+"), ord("=")):
                    self._push_undo(f"gain A{ai + 1}")
                    at.gain_db = max(-60.0, min(12.0, at.gain_db + 1.0))
                    self.dirty = True
                    self.status = f"A{ai + 1} GAIN -> {at.gain_db:+.1f}dB"
                elif key in (ord("-"), ord("_")):
                    self._push_undo(f"gain A{ai + 1}")
                    at.gain_db = max(-60.0, min(12.0, at.gain_db - 1.0))
                    self.dirty = True
                    self.status = f"A{ai + 1} GAIN -> {at.gain_db:+.1f}dB"
                elif key in (ord("d"), ord("D")):
                    self._open_menu("aud_op")
                elif key in (ord("w"), ord("W")):
                    self._export_smf()
            elif key in (ord("o"), ord("O")):
                t = self.track
                if t is not None and t.ch_no >= 0:
                    ovr = self.player.program_overrides.get(t.ch_no)
                    init_p = self._track_initial_program(t)
                    if ovr is not None:
                        if self.song_is_mt32 and self.player.gm_translate:
                            cur = (
                                init_p if init_p is not None
                                else next(
                                    (i for i, m in enumerate(mt32gm.MT32_TO_GM) if m == ovr),
                                    0,
                                )
                            )
                        else:
                            cur = ovr
                    else:
                        cur = init_p or 0
                    self._open_inst_picker(
                        "track_prg", ch=t.ch_no, initial_prog=cur,
                        track_idx=self.track_idx,
                    )
            elif key in (ord("b"), ord("B")):
                self._start_input("bend_ovr")
            elif key in (ord("c"), ord("C")):
                if song.tracks:
                    self._start_input("ch", track_idx=self.track_idx)
            elif key in (ord("k"), ord("K")):
                if song.tracks:
                    self._start_input("key", track_idx=self.track_idx)
            elif key in (ord("s"), ord("S")):
                if song.tracks:
                    self._start_input("st", track_idx=self.track_idx)
            elif key in (ord("e"), ord("E")):
                t = self.track
                if t is not None:
                    self._start_input("memo", buf=t.memo_text(),
                                      track_idx=self.track_idx)
            elif key in (ord("t"), ord("T")):
                t = self.track
                if t is not None:
                    self._push_undo(f"mute TRK{self.track_idx + 1}")
                    t.mode ^= 1
                    if self.player.state == "playing":
                        self.player.sync_mute_solo()
                    else:
                        self.player.refresh()
                    self.dirty = True
                    self.status = (f"TRK{self.track_idx + 1} "
                                   f"{'MUTE' if t.muted else 'PLAY'}")
            elif key == 32:  # Space -> SOLO toggle
                t = self.track
                if t is not None:
                    self._push_undo(f"solo TRK{self.track_idx + 1}")
                    t.solo = not t.solo
                    if self.player.state == "playing":
                        self.player.sync_mute_solo()
                    else:
                        self.player.refresh()
                    self.dirty = True
                    self.status = (f"TRK{self.track_idx + 1} "
                                   f"{'SOLO ON' if t.solo else 'SOLO OFF'}")
            elif key in (ord("d"), ord("D")):
                if song.tracks:
                    self._open_menu("trk_op")
            elif key in (ord("w"), ord("W")):
                self._export_smf()
            return

        # --- edit screen ---
        track = self.track
        if track is None:
            return
        measures = track.measures
        self.measure_idx = max(0, min(self.measure_idx,
                                      max(0, len(measures) - 1)))
        measure = measures[self.measure_idx] if measures else []
        self.event_idx = max(0, min(self.event_idx, max(0, len(measure) - 1)))

        # Rhythm matrix mode: cell keys are handled separately; only
        # shared navigation / play-mode keys fall through to the
        # generic handling below.
        if self._matrix_view(track) is not None:
            if self._handle_matrix_key(key):
                return
            if key not in (27, 14, 2, curses.KEY_NPAGE, curses.KEY_PPAGE,
                           9, curses.KEY_BTAB, ord("]"), ord("["),
                           ord("m"), ord("M"), ord("p"), ord("P"),
                           ord("n"), ord("N"), ord("r"), ord("R"),
                           ord("v"), ord("V"), ord("z"), ord("Z"),
                           ord("j"), ord("J"), ord(":")):
                return

        if key == 27:  # Esc: cancel buffer -> cancel selection -> back
            if self.edit_buf:
                self.edit_buf = ""
                self.status = "EDIT cancelled"
            elif self.sel_anchor is not None:
                self.sel_anchor = None
                self.status = "Selection cleared"
            else:
                self.screen = "track"
        elif key in (ord("j"), ord("J")):
            if measures:
                self._commit_edit_buffer()
                self._start_input("jump", max_m=len(measures))
        elif key == ord(":"):
            self._commit_edit_buffer()
            self._open_menu("meas_op")
        elif key in (ord("i"), ord("I")):
            self._commit_edit_buffer()
            self._open_menu("ins_evt")
        elif key in (ord("o"), ord("O")):
            self._commit_edit_buffer()
            ev = self._cur_event()
            ch = track.ch_no if track.ch_no >= 0 else 0
            if ev is not None and ev[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L):
                cur_prog = ev[2] & 0x7F if len(ev) > 2 else 0
                mode = "event_edit"
            else:
                cur_prog = None
                for m in track.measures[:self.measure_idx + 1]:
                    for e in m:
                        if e[0] in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L) and len(e) > 2:
                            cur_prog = e[2] & 0x7F
                if cur_prog is None:
                    cur_prog = self._track_initial_program(track)
                cur_prog = cur_prog or 0
                mode = "event_insert"
            self._open_inst_picker(
                mode, ch=ch, initial_prog=cur_prog,
                track_idx=self.track_idx,
                measure_idx=self.measure_idx,
                event_idx=self.event_idx,
            )
        elif key == ord("/"):
            self._commit_edit_buffer()
            self._open_menu("step_preset")
        elif key in (ord("t"), ord("T")):
            self._commit_edit_buffer()
            self._open_menu("transform")
        elif key == 1:  # Ctrl+A -> auto-audition toggle
            self.auto_audition = not self.auto_audition
            self.status = ("AUTO-AUDITION: ON" if self.auto_audition
                           else "AUTO-AUDITION: OFF")
        elif key == 32:  # Space -> chord note insert (ST=0)
            if measures:
                self._commit_edit_buffer()
                self._push_undo("insert chord note")
                gt = self.step_preset[2] if self.step_preset else None
                at = model.insert_step_note(
                    self.song, track, self.measure_idx,
                    self.event_idx if measure else -1,
                    st=0, gt=gt, chord=True)
                self.sel_anchor = None
                self._after_edit(track)
                self.event_idx = at
                self.field = "note"
                self._audition_cur_note()
                self.status = "CHORD note inserted (ST=0)"
        elif key == ord("."):  # Rest insert
            if measures:
                self._commit_edit_buffer()
                ticks = (self.step_preset[1] if self.step_preset
                         else self.song.time_base)
                self._push_undo("insert rest")
                at = model.insert_rest(
                    self.song, track, self.measure_idx,
                    self.event_idx if measure else -1, ticks)
                self.sel_anchor = None
                self._after_edit(track)
                self.event_idx = at
                self._fix_field()
                self.status = f"REST +{ticks} ticks"
        elif key in (ord("<"), ord(">")):  # ±10 (or ±12 octave on NOTE)
            ev = measure[self.event_idx] if measure else None
            if ev is not None and self.field in model.event_fields(ev):
                self._commit_edit_buffer()
                step = 12 if self.field == "note" else 10
                delta = step if key == ord(">") else -step
                self._set_field(self.field,
                                _field_value(ev, self.field) + delta)
                if self.field == "note":
                    self._audition_cur_note()
        elif key == curses.KEY_F6:
            if not measure:
                self.status = "Empty measure: nothing to select"
            elif self.sel_anchor is None:
                self.sel_anchor = self.event_idx
                self.status = f"SELECT START at #{self.event_idx + 1}"
            else:
                self.sel_anchor = None
                self.status = "Selection cleared"
        elif key == curses.KEY_F7:  # Cut range (or current event)
            if measure:
                self._commit_edit_buffer()
                start = self.sel_anchor if self.sel_anchor is not None else self.event_idx
                self.event_clip = model.copy_range(
                    track, self.measure_idx, start, self.event_idx)
                self._push_undo("cut")
                self.event_idx = model.delete_range(
                    self.song, track, self.measure_idx, start, self.event_idx)
                self.sel_anchor = None
                self._after_edit(track)
                self._fix_field()
                self.status = f"CUT {len(self.event_clip)} event(s)"
        elif key == curses.KEY_F8:  # Copy range (or current event)
            if measure:
                self._commit_edit_buffer()
                start = self.sel_anchor if self.sel_anchor is not None else self.event_idx
                self.event_clip = model.copy_range(
                    track, self.measure_idx, start, self.event_idx)
                self.sel_anchor = None
                self.status = f"COPIED {len(self.event_clip)} event(s)"
        elif key == curses.KEY_F9:  # Paste clipboard after cursor
            if not self.event_clip:
                self.status = "Clipboard is empty"
            elif measures:
                self._commit_edit_buffer()
                self._push_undo("paste")
                at = model.paste_events_after(
                    track, self.measure_idx,
                    self.event_idx if measure else -1, self.event_clip)
                self.sel_anchor = None
                self._after_edit(track)
                self.event_idx = at
                self._fix_field()
                self.status = f"PASTED {len(self.event_clip)} event(s)"
        elif key == 4:  # Ctrl+D: duplicate current event
            if measure:
                self._commit_edit_buffer()
                self._push_undo("duplicate")
                at = model.duplicate_event(track, self.measure_idx, self.event_idx)
                self.sel_anchor = None
                self._after_edit(track)
                self.event_idx = at
                self._fix_field()
                self.status = "Event duplicated"
        elif ord("0") <= key <= ord("9"):
            ev = measure[self.event_idx] if measure else None
            if self.field == "note" and ev is not None and ev[0] < 0x80:
                # On the NOTE field a digit is an octave number, not a
                # raw note number: C + 4 -> C4 (Recomposer convention).
                # It commits immediately, keeping the pitch class.
                octave = key - ord("0")
                new_note = (octave + 1) * 12 + (ev[0] % 12)
                if new_note > 127:
                    new_note -= 12
                self._set_field("note", new_note)
                self._audition_cur_note()
            else:
                if len(self.edit_buf) < 5:
                    self.edit_buf += chr(key)
                self.status = f"{self.field.upper()}: {self.edit_buf}_"
        elif key in (curses.KEY_ENTER, 10, 13):
            if self.edit_buf:
                self._commit_edit_buffer()
            elif measures:
                self._push_undo("insert note")
                p_st = self.step_preset[1] if self.step_preset else None
                p_gt = self.step_preset[2] if self.step_preset else None
                at = model.insert_step_note(
                    self.song, track, self.measure_idx,
                    self.event_idx if measure else -1,
                    st=p_st, gt=p_gt)
                self.sel_anchor = None
                self._after_edit(track)
                self.event_idx = at
                self.field = "note"
                self._audition_cur_note()
                self.status = "NOTE inserted"
        elif key in (curses.KEY_DC, curses.KEY_BACKSPACE, 127, 8,
                     ord("x"), ord("X")):
            if measure:
                self.edit_buf = ""
                self._push_undo("delete")
                if self.sel_anchor is not None:
                    self.event_idx = model.delete_range(
                        self.song, track, self.measure_idx,
                        self.sel_anchor, self.event_idx)
                    self.sel_anchor = None
                else:
                    model.delete_event(self.song, track, self.measure_idx,
                                       self.event_idx)
                self._after_edit(track)
                measure = track.measures[self.measure_idx]
                self.event_idx = max(0, min(self.event_idx,
                                            max(0, len(measure) - 1)))
                self._fix_field()
                self.status = "Event deleted"
        elif key in (ord("+"), ord("-")):
            ev = measure[self.event_idx] if measure else None
            if ev is not None and self.field in model.event_fields(ev):
                self._set_field(self.field,
                                _field_value(ev, self.field)
                                + (1 if key == ord("+") else -1))
        elif key == curses.KEY_DOWN:
            self._commit_edit_buffer()
            was_note = bool(measure) and measure[self.event_idx][0] < 0x80
            self.event_idx = min(self.event_idx + 1, max(0, len(measure) - 1))
            self._land_field(was_note)
        elif key == curses.KEY_UP:
            self._commit_edit_buffer()
            was_note = bool(measure) and measure[self.event_idx][0] < 0x80
            self.event_idx = max(self.event_idx - 1, 0)
            self._land_field(was_note)
        elif key == curses.KEY_RIGHT:
            self._commit_edit_buffer()
            fields = (model.event_fields(measure[self.event_idx])
                      if measure else [])
            if fields:
                i = fields.index(self.field) if self.field in fields else 0
                self.field = fields[min(i + 1, len(fields) - 1)]
        elif key == curses.KEY_LEFT:
            self._commit_edit_buffer()
            fields = (model.event_fields(measure[self.event_idx])
                      if measure else [])
            if fields:
                i = fields.index(self.field) if self.field in fields else 0
                self.field = fields[max(i - 1, 0)]
        elif key in (ord("v"), ord("V")):
            self._cycle_lane(track)
        elif key in (ord("z"), ord("Z")):
            self.wide = not self.wide
            self.status = "WIDE: ON" if self.wide else "WIDE: OFF"
        elif key in (ord("r"), ord("R")):
            self.lane_param = None
            self.rhythm_override = not self._rhythm_effective(track)
            self.status = ("RHYTHM MAP: ON" if self.rhythm_override
                           else "RHYTHM MAP: OFF (piano roll)")
        elif key in (14, curses.KEY_NPAGE):  # Ctrl+N / PageDown
            self.edit_buf = ""
            self.sel_anchor = None
            self.measure_idx = min(self.measure_idx + 1,
                                   max(0, len(measures) - 1))
            self.event_idx = 0
            self._fix_field()
        elif key in (2, curses.KEY_PPAGE):   # Ctrl+B / PageUp
            self.edit_buf = ""
            self.sel_anchor = None
            self.measure_idx = max(self.measure_idx - 1, 0)
            self.event_idx = 0
            self._fix_field()
        elif key in (9, ord("]")):           # Tab / ]
            self.edit_buf = ""
            self.sel_anchor = None
            self.rhythm_override = None
            self.lane_param = None
            self.wide = False
            self.track_idx = (self.track_idx + 1) % max(1, len(song.tracks))
            self.measure_idx = min(self.measure_idx,
                                   max(0, self.track.measure_count() - 1))
            self.event_idx = 0
            self._fix_field()
        elif key in (curses.KEY_BTAB, ord("[")):
            self.edit_buf = ""
            self.sel_anchor = None
            self.rhythm_override = None
            self.lane_param = None
            self.wide = False
            self.track_idx = (self.track_idx - 1) % max(1, len(song.tracks))
            self.measure_idx = min(self.measure_idx,
                                   max(0, self.track.measure_count() - 1))
            self.event_idx = 0
            self._fix_field()
        elif key in (ord("m"), ord("M")):
            self.player.play(0)
            self.status = "PLAY"
        elif key in (ord("p"), ord("P")):
            self._play_from_measure(self.measure_idx)
        elif key in (ord("n"), ord("N")):
            if measure and measure[self.event_idx][0] < 0x80:
                ev = measure[self.event_idx]
                ks = _key_shift_display(track, song)
                ch = track.ch_no if track.ch_no >= 0 else 0
                self.player.play_note(ch, max(0, min(127, ev[0] + ks)),
                                      ev[3] or 100)
                self.status = f"NOTE {theory.pitch_label(ev[0] + ks, key_name(song.key))}"


def run_app(stdscr, song, backend, backend_info, gm_translate=False,
            ipc_socket=None, synth_manager=None):
    App(stdscr, song, backend, backend_info, gm_translate,
        ipc_socket=ipc_socket, synth_manager=synth_manager).run()

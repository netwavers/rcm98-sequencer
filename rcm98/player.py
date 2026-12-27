"""Playback engine.

Expands the Song model to absolute-tick events (model.expand_song) and
schedules them in real time using the tempo map.  Output goes through a
mido output port (rtmidi).  When no MIDI backend is available (e.g. no
ALSA on this VM) a null backend is used: playback time still advances and
the UI play position works, but nothing is sent anywhere.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import threading
import time

import mido

from . import audio_engine as audio_engine_mod, model, mt32gm


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------
class NullBackend:
    name = "null (no sound)"

    def __init__(self, reason=""):
        self.reason = reason

    def send(self, msg):
        pass

    def send_sysex(self, data):
        pass

    def close(self):
        pass


class MidoBackend:
    def __init__(self, port):
        self.port = port
        self.name = f"MIDI: {port.name}"

    def send(self, msg):
        self.port.send(msg)

    def send_sysex(self, data):
        self.port.send(mido.Message("sysex", data=list(data[1:-1])))

    def close(self):
        try:
            self.port.close()
        except Exception:
            pass


def list_output_ports():
    """Return available MIDI output port names (empty list if unavailable)."""
    try:
        return list(mido.get_output_names())
    except Exception:
        return []


def open_output(prefer_substr=None):
    """Open a MIDI output. Returns (backend, info_string).

    Falls back to NullBackend when rtmidi/ALSA is unavailable.
    """
    try:
        names = mido.get_output_names()
    except Exception as exc:
        return NullBackend(str(exc)), f"MIDI backend unavailable: {exc}"
    if not names:
        return NullBackend("no output ports"), "No MIDI output ports; using null backend"
    chosen = None
    if prefer_substr:
        for name in names:
            if prefer_substr.lower() in name.lower():
                chosen = name
                break
    if chosen is None:
        chosen = names[0]
    try:
        port = mido.open_output(chosen)
    except Exception as exc:
        return NullBackend(str(exc)), f"Failed to open {chosen}: {exc}"
    return MidoBackend(port), f"Output: {chosen}"


# ---------------------------------------------------------------------------
# FluidSynth helper
# ---------------------------------------------------------------------------
def find_fluidsynth():
    """Return the fluidsynth executable path, or None if not installed."""
    return shutil.which("fluidsynth")


def find_soundfonts():
    pats = [os.environ.get("RCM98_SOUNDFONT", ""),
            "/usr/share/sounds/sf2/*.sf2",
            "/usr/share/soundfonts/*.sf2",
            os.path.expanduser("~/.local/share/soundfonts/*.sf2")]
    found = []
    for pat in pats:
        if pat:
            found.extend(sorted(glob.glob(pat)))
    return found


def start_fluidsynth(soundfont, gain=0.6):
    """Start fluidsynth in ALSA-sequencer mode and open its port.

    Returns (backend, process, info).  If fluidsynth is not installed the
    backend is None and info explains that it was not detected; this never
    raises.
    """
    exe = find_fluidsynth()
    if exe is None:
        return None, None, "fluidsynth not detected (not installed)"
    if not soundfont or not os.path.exists(soundfont):
        return None, None, f"SoundFont not found: {soundfont}"
    cmd = [exe, "-a", "alsa", "-m", "alsa_seq", "-g", str(gain),
           "-s", "-i", soundfont]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except OSError as exc:
        return None, None, f"Failed to start fluidsynth: {exc}"
    # Wait for the sequencer port to appear.
    for _ in range(50):
        time.sleep(0.1)
        try:
            names = mido.get_output_names()
        except Exception:
            names = []
        if any("fluid" in n.lower() or "synth" in n.lower() for n in names):
            backend, info = open_output("fluid")
            if not isinstance(backend, NullBackend):
                return backend, proc, f"FluidSynth started: {info}"
    proc.terminate()
    return None, None, "fluidsynth started but its MIDI port did not appear"


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------
class Player:
    """Threaded scheduler over an Expanded song."""

    def __init__(self, song, backend, gm_translate=False, audio_engine=None):
        self.song = song
        self.backend = backend
        self.audio_engine = (
            audio_engine
            if audio_engine is not None
            else audio_engine_mod.AudioEngine(
                song, null_output=isinstance(backend, NullBackend)
            )
        )
        # Approximate playback of MT-32 / GS songs on GM synths
        # (see mt32gm).  The translation applied depends on the song
        # kind: MT-32 songs get the program map + pan inversion, GS
        # songs get bank-select removal + GSD tone injection, plain
        # songs pass through untouched.
        self.gm_translate = gm_translate
        self.song_kind = mt32gm.song_kind(song)
        # Per-channel program overrides {ch: prog}: the final program
        # number sent, replacing the song's own program changes.
        self.program_overrides = {}
        # Manual pitch-bend range override (None=auto, else 1..24 semitones).
        self.bend_override = None
        self.expanded = model.expand_song(song)
        self._play_expanded = model.expand_song(song, include_muted=True)
        self._tempo = self.expanded.tempo_events  # [(tick, usec_per_beat)]
        self._play_end_tick = self._play_expanded.total_ticks
        self.loop_range = None       # None or (start_meas, end_meas) 0-based
        self.metronome = False       # Phase 7: click track toggle
        self._thread = None
        self._stop_flag = threading.Event()
        self._pause_flag = threading.Event()
        self._lock = threading.Lock()
        self._state = "stopped"      # stopped | playing | paused
        self._pos_tick = 0.0
        self._play_start_wall = 0.0
        self._play_start_tick = 0.0
        self._sounding = set()       # (ch, note)
        self._sounding_by_track = {}  # {track_idx: set((ch, note))}
        self._in_setup = False       # guard against recursive reset re-send

    # -- tempo helpers ------------------------------------------------------
    def tick_to_seconds(self, tick):
        seconds = 0.0
        points = self._tempo
        for i, (t0, upb) in enumerate(points):
            t1 = points[i + 1][0] if i + 1 < len(points) else None
            if t1 is None or tick <= t1:
                seconds += (tick - t0) * upb / 1e6 / self.song.time_base
                return seconds
            seconds += (t1 - t0) * upb / 1e6 / self.song.time_base
        return seconds

    def seconds_to_tick(self, seconds):
        points = self._tempo
        for i, (t0, upb) in enumerate(points):
            t1 = points[i + 1][0] if i + 1 < len(points) else None
            seg = (t1 - t0) * upb / 1e6 / self.song.time_base if t1 else float("inf")
            if seconds <= seg:
                return t0 + seconds * 1e6 * self.song.time_base / upb
            seconds -= seg
        return self.expanded.total_ticks

    def _effective_end_tick(self, exp, time_shift=0):
        end = int(exp.total_ticks)
        if not self.song.audio_tracks:
            return end
        aud_sec = self.audio_engine.audible_end_sec(exp, time_shift=time_shift)
        if aud_sec <= 0.0:
            return end
        shift_sec = self.tick_to_seconds(time_shift)
        # Compute past exp.total_ticks using the last tempo point when needed.
        target_sec = shift_sec + aud_sec
        points = self._tempo or [(0, 500000.0)]
        rem = target_sec
        for i, (t0, upb) in enumerate(points):
            t1 = points[i + 1][0] if i + 1 < len(points) else None
            seg = (t1 - t0) * upb / 1e6 / self.song.time_base if t1 is not None else float("inf")
            if rem <= seg:
                aud_tick = int(round(t0 + rem * 1e6 * self.song.time_base / upb))
                return max(end, aud_tick)
            rem -= seg
        return end

    # -- state --------------------------------------------------------------
    @property
    def state(self):
        return self._state

    @property
    def total_ticks(self):
        if self.song.audio_tracks:
            return max(self.expanded.total_ticks, self._play_end_tick)
        return self.expanded.total_ticks

    def current_tick(self):
        if self._state == "playing":
            elapsed = time.monotonic() - self._play_start_wall
            base_sec = self.tick_to_seconds(self._play_start_tick)
            cap = max(self._play_expanded.total_ticks, self._play_end_tick)
            return min(self.seconds_to_tick(base_sec + elapsed), cap)
        return self._pos_tick

    # -- control ------------------------------------------------------------
    def play(self, from_tick=0):
        self.stop()
        from_tick = max(0, int(from_tick))
        self._stop_flag.clear()
        self._pause_flag.clear()
        self._state = "playing"
        self._pos_tick = float(from_tick)
        self._play_start_tick = float(from_tick)
        self._play_start_wall = time.monotonic()
        self._thread = threading.Thread(target=self._run, args=(from_tick,),
                                        daemon=True)
        self._thread.start()

    def pause(self):
        if self._state != "playing":
            return
        self._pos_tick = self.current_tick()
        self._pause_flag.set()
        self.audio_engine.stop()
        self._all_notes_off()
        self._state = "paused"

    def resume(self):
        if self._state != "paused":
            return
        from_tick = int(self._pos_tick)
        self._pause_flag.clear()
        self._state = "playing"
        self._play_start_tick = float(from_tick)
        self._play_start_wall = time.monotonic()
        self._thread = threading.Thread(target=self._run, args=(from_tick,),
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_flag.set()
        self._pause_flag.clear()
        self.audio_engine.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._all_notes_off()
        self._state = "stopped"
        self._pos_tick = 0.0
        self._stop_flag.clear()

    def refresh(self):
        """Re-expand the song after an edit (Phase 2).

        Stops playback and rebuilds the expanded event list and tempo
        map from the (edited) model.  gm_translate and program_overrides
        are player settings, not song data, and survive the refresh.
        """
        self.stop()
        self.expanded = model.expand_song(self.song)
        self._play_expanded = model.expand_song(self.song, include_muted=True)
        self._tempo = self.expanded.tempo_events
        self.audio_engine.mark_dirty()
        self._play_end_tick = self._play_expanded.total_ticks

    def load_song(self, song):
        """Replace the loaded song (Phase 5a TUI Load / New)."""
        self.stop()
        self.song = song
        self.song_kind = mt32gm.song_kind(song)
        self.program_overrides.clear()
        self.bend_override = None
        self.loop_range = None
        self.expanded = model.expand_song(song)
        self._play_expanded = model.expand_song(song, include_muted=True)
        self._tempo = self.expanded.tempo_events
        self.audio_engine.set_song(song)
        self._play_end_tick = self._play_expanded.total_ticks

    def set_bend_override(self, semis):
        """Set manual pitch-bend range override (1..24) or None for AUTO.

        When playback is active, immediately sends RPN pitch-bend
        sensitivity on all melodic channels so the change is audible live.
        """
        if semis is None:
            self.bend_override = None
            return
        val = max(1, min(24, int(semis)))
        self.bend_override = val
        if self._state in ("playing", "paused"):
            for ch in range(16):
                if ch == mt32gm.DRUM_CHANNEL:
                    continue
                for ev in mt32gm.bend_sensitivity_events(ch, val):
                    self._send_event(ev)

    def _effective_init_bends(self, exp):
        """Per-channel initial bend ranges {ch: semis} to pre-send as RPN."""
        if self.bend_override is not None:
            return {ch: self.bend_override for ch in range(16)
                    if ch != mt32gm.DRUM_CHANNEL}
        if self.song_kind == "mt32" or self.song.ctrl_names.get("CM6"):
            bend = mt32gm.song_bend_range(self.song)
            return {ch: bend for ch in range(16)
                    if ch != mt32gm.DRUM_CHANNEL}
        if self.song_kind == "gs":
            bends = {ch: v for ch, v in self.song.gsd_part_bends.items()
                     if ch != mt32gm.DRUM_CHANNEL}
            for ch, v in mt32gm.extract_gs_sysex_bends(exp).items():
                if ch != mt32gm.DRUM_CHANNEL:
                    bends[ch] = v
            return bends
        if getattr(self.song, "source_format", "") in ("rcp", "g36"):
            bends = {ch: 12 for ch in range(16) if ch != mt32gm.DRUM_CHANNEL}
            for ch, v in mt32gm.extract_gs_sysex_bends(exp).items():
                if ch != mt32gm.DRUM_CHANNEL:
                    bends[ch] = v
            return bends
        return {}

    def _send_init_bends(self, exp):
        for ch, semis in sorted(self._effective_init_bends(exp).items()):
            for ev in mt32gm.bend_sensitivity_events(ch, semis):
                self._send_event(ev)

    def set_loop(self, start_meas, end_meas):
        """Set 0-based inclusive measure loop range, or None to disable."""
        if start_meas is None or end_meas is None:
            self.loop_range = None
            return
        a, b = sorted((max(0, int(start_meas)), max(0, int(end_meas))))
        self.loop_range = (a, b)

    def switch_output(self, port_name):
        """Switch MIDI output backend to `port_name` (or 'null')."""
        self.stop()
        try:
            self.backend.close()
        except Exception:
            pass
        if not port_name or port_name == "null":
            self.backend = NullBackend("selected null")
            return "Output: null (no sound)"
        backend, info = open_output(port_name)
        self.backend = backend
        self.audio_engine.set_null_output(isinstance(backend, NullBackend))
        return info

    def _track_audible(self, tidx):
        if tidx is None or tidx < 0 or tidx >= len(self.song.tracks):
            return True
        return model.track_audible(self.song, tidx)

    def sync_mute_solo(self):
        """Apply mute/solo changes immediately without stopping playback.

        Sends note_off for sounding notes belonging to newly-silenced tracks.
        """
        with self._lock:
            for tidx, notes in list(self._sounding_by_track.items()):
                if not self._track_audible(tidx):
                    for ch, note in list(notes):
                        self._send_event(("note_off", ch, note))
                    notes.clear()

    def set_override(self, ch, prog):
        """Set (or clear, with prog=None) a per-channel program override.

        The override value is the final program number sent to the synth
        (after any MT-32 -> GM translation).  When playback is running
        the new program is sent immediately so the change is audible
        without waiting for the song's next program change.
        """
        if prog is None:
            self.program_overrides.pop(ch, None)
            return
        self.program_overrides[ch] = prog & 0x7F
        if self._state in ("playing", "paused"):
            try:
                self.backend.send(mido.Message("program_change", channel=ch,
                                               program=prog & 0x7F))
            except Exception:
                pass

    def play_note(self, ch, note, vel=100, dur=0.35):
        """Single-note audition (edit screen 'N' key)."""
        def _job():
            self._send_event(("note_on", ch, note, vel))
            time.sleep(dur)
            self._send_event(("note_off", ch, note))
        threading.Thread(target=_job, daemon=True).start()

    # -- internals ------------------------------------------------------------
    def _all_notes_off(self):
        with self._lock:
            for ch, note in list(self._sounding):
                self._send_event(("note_off", ch, note))
            self._sounding.clear()
            self._sounding_by_track.clear()
        for ch in range(16):
            try:
                self.backend.send(mido.Message("control_change", channel=ch,
                                               control=123, value=0))
            except Exception:
                pass

    def _send_event(self, event, tidx=None):
        kind = event[0]
        try:
            if kind == "note_on":
                _k, ch, note, vel = event
                self.backend.send(mido.Message("note_on", channel=ch,
                                               note=note, velocity=vel))
                self._sounding.add((ch, note))
                if tidx is not None:
                    self._sounding_by_track.setdefault(tidx, set()).add((ch, note))
            elif kind == "note_off":
                _k, ch, note = event
                self.backend.send(mido.Message("note_off", channel=ch,
                                               note=note, velocity=64))
                self._sounding.discard((ch, note))
                if tidx is not None and tidx in self._sounding_by_track:
                    self._sounding_by_track[tidx].discard((ch, note))
            elif kind == "control":
                _k, ch, ctrl, val = event
                if self.gm_translate and self.song_kind == "mt32":
                    val = mt32gm.map_control(ch, ctrl, val)
                elif (self.gm_translate and self.song_kind == "gs"
                        and ctrl in (0, 32)):
                    return  # GS bank select: fall back to the capital tone
                self.backend.send(mido.Message("control_change", channel=ch,
                                               control=ctrl, value=val))
            elif kind == "program":
                _k, ch, prog = event
                if self.gm_translate and self.song_kind == "mt32":
                    prog = mt32gm.map_program(ch, prog)
                if ch in self.program_overrides:
                    prog = self.program_overrides[ch]
                self.backend.send(mido.Message("program_change", channel=ch,
                                               program=prog))
            elif kind == "pitch":
                _k, ch, value = event
                self.backend.send(mido.Message("pitchwheel", channel=ch,
                                               pitch=value - 8192))
            elif kind == "after_ch":
                _k, ch, val = event
                self.backend.send(mido.Message("aftertouch", channel=ch,
                                               value=val))
            elif kind == "after_key":
                _k, ch, note, val = event
                self.backend.send(mido.Message("polytouch", channel=ch,
                                               note=note, value=val))
            elif kind == "sysex":
                sx = event[1]
                if self.gm_translate and mt32gm.is_mt32_sysex(sx):
                    return  # MT-32 timbre data is meaningless to a GM synth
                # Translate in-track GS Part BEND Pitch Control (40 2x 10)
                # into standard RPN pitch-bend sensitivity for GM synths.
                if self.gm_translate or self.bend_override is not None:
                    gs_bend = mt32gm.parse_gs_bend_sysex(sx)
                    if gs_bend is not None:
                        bch, bsemis = gs_bend
                        if bch != mt32gm.DRUM_CHANNEL:
                            val = (self.bend_override
                                   if self.bend_override is not None
                                   else bsemis)
                            for rev in mt32gm.bend_sensitivity_events(bch, val):
                                self._send_event(rev)
                        if self.gm_translate:
                            return
                if (self.gm_translate and self.song_kind == "gs"
                        and mt32gm.is_gs_sysex(sx)):
                    return  # GS setup data is meaningless to a GM synth
                self.backend.send_sysex(sx)
                # In-track GM/GS/XG Reset wipes FluidSynth's bend range back
                # to +/-2; immediately restate our effective bend ranges.
                if ((self.gm_translate or self.bend_override is not None)
                        and mt32gm.is_synth_reset_sysex(sx)
                        and not self._in_setup):
                    self._send_init_bends(self._play_expanded)
        except Exception:
            pass  # a broken port must not kill the scheduler thread

    def _loop_tick_bounds(self, exp):
        if self.loop_range is None:
            return None
        a, b = self.loop_range
        offsets = exp.measure_offsets
        if not offsets:
            return None
        a = max(0, min(a, len(offsets) - 1))
        b = max(a, min(b, len(offsets) - 1))
        start = exp.start_time + offsets[a]
        if b + 1 < len(offsets):
            end = exp.start_time + offsets[b + 1]
        else:
            nominal = model.nominal_measure_ticks(self.song)
            end = max(exp.total_ticks, exp.start_time + offsets[b] + nominal)
        return (start, end) if end > start else None

    def _metronome_events(self, exp, start_tick, end_tick):
        if not self.metronome or end_tick <= start_tick:
            return []
        beat_ticks = max(1, self.song.time_base * 4 // max(1, self.song.beat_d))
        beat_n = max(1, self.song.beat_n)
        dur = max(1, beat_ticks // 4)
        base = exp.start_time
        first_idx = max(0, (start_tick - base + beat_ticks - 1) // beat_ticks)
        out = []
        idx = first_idx
        while True:
            t = base + idx * beat_ticks
            if t >= end_tick:
                break
            accent = (idx % beat_n) == 0
            note = 76 if accent else 77  # GM Hi / Low Wood Block
            vel = 100 if accent else 70
            out.append((t, -1, ("note_on", mt32gm.DRUM_CHANNEL, note, vel)))
            out.append((min(end_tick, t + dur), -1,
                        ("note_off", mt32gm.DRUM_CHANNEL, note)))
            idx += 1
        return out

    def _run(self, from_tick):
        exp = self._play_expanded
        start_from_beginning = from_tick <= 0
        # Pre-send control-file SysEx with realistic spacing when starting
        # from the beginning.
        if start_from_beginning:
            self._in_setup = True
            try:
                if self.gm_translate and any(mt32gm.is_mt32_sysex(sx)
                                             for _t, sx in exp.sysex_events):
                    # GM synth: replace the MT-32 setup dump with a GM reset.
                    self._send_event(("sysex", mt32gm.GM_RESET))
                    time.sleep(0.05)
                    self._send_init_bends(exp)
                elif self.gm_translate and self.song_kind == "gs":
                    # GM synth: replace the GS setup dump with a GM reset,
                    # then state each part's bend range and tone from GSD.
                    self._send_event(("sysex", mt32gm.GM_RESET))
                    time.sleep(0.05)
                    self._send_init_bends(exp)
                    for ch in sorted(self.song.gsd_part_tones):
                        self._send_event(("program", ch,
                                          self.song.gsd_part_tones[ch]))
                elif self.gm_translate or self.bend_override is not None:
                    # Plain RCP/G36 (no control file, or missing CM6/GSD) or
                    # explicit manual bend override: pre-send RPN bend range
                    # so RCM98 +/-12 bends sound right on GM synths.  Any
                    # in-track RPN still overrides per channel later.
                    self._send_init_bends(exp)
                for tick, sx in exp.sysex_events:
                    if self._stop_flag.is_set() or self._pause_flag.is_set():
                        return
                    if self.gm_translate and mt32gm.is_mt32_sysex(sx):
                        continue  # skipped entirely: no send, no spacing delay
                    if (self.gm_translate and self.song_kind == "gs"
                            and mt32gm.is_gs_sysex(sx)):
                        continue  # skipped entirely: no send, no spacing delay
                    self._send_event(("sysex", sx))
                    time.sleep(0.10 if len(sx) >= 6 and sx[1:5] == b"\x41\x10\x16\x12"
                               and sx[5] == 0x7F else 0.025)
            finally:
                self._in_setup = False
        if self.gm_translate and from_tick < exp.start_time:
            # The setup measure only exists to give a hardware MT-32 time
            # to digest the control-file dump (it is stretched to a crawl
            # tempo and holds no note events).  In GM translation the dump
            # is discarded, so skip the dead air.
            from_tick = exp.start_time

        skip_setup = bool(self.gm_translate and exp.start_time > 0)
        time_shift = exp.start_time if skip_setup else 0
        shift_sec = self.tick_to_seconds(time_shift)
        self._play_end_tick = self._effective_end_tick(exp, time_shift=time_shift)

        cur_from = from_tick
        audio_started = False
        try:
            while not self._stop_flag.is_set() and not self._pause_flag.is_set():
                bounds = self._loop_tick_bounds(exp)
                eff_total = self._play_end_tick
                end_tick = bounds[1] if bounds else eff_total
                if bounds and cur_from >= end_tick:
                    cur_from = bounds[0]
                base_seconds = self.tick_to_seconds(cur_from)
                audio_sec = max(0.0, base_seconds - shift_sec)
                if not audio_started:
                    self.audio_engine.start(audio_sec, expanded=exp, time_shift=time_shift)
                    audio_started = True
                else:
                    self.audio_engine.seek(audio_sec)
                # Take wall-clock anchor AFTER audio_engine.start() so decode /
                # stream-open latency never puts MIDI ahead of Audio Tracks.
                self._play_start_tick = float(cur_from)
                self._play_start_wall = time.monotonic()
                start_wall = self._play_start_wall

                stream = []
                for (tick, event), tidx in zip(exp.events, exp.event_tracks):
                    if cur_from <= tick < end_tick:
                        stream.append((tick, tidx, event))
                if self.metronome:
                    stream.extend(self._metronome_events(exp, cur_from, end_tick))
                    stream.sort(key=lambda item: item[0])

                for tick, tidx, event in stream:
                    if self._stop_flag.is_set() or self._pause_flag.is_set():
                        return
                    target = start_wall + (self.tick_to_seconds(tick) - base_seconds)
                    delay = target - time.monotonic()
                    if delay > 0:
                        if self._stop_flag.wait(delay):
                            return
                        if self._pause_flag.is_set():
                            return
                    if event[0] == "note_on" and tidx >= 0 and not self._track_audible(tidx):
                        continue
                    with self._lock:
                        self._send_event(event, tidx=tidx if tidx >= 0 else None)

                # Wait out the tail of this pass.
                tail = start_wall + (self.tick_to_seconds(end_tick) - base_seconds)
                delay = tail - time.monotonic()
                if delay > 0:
                    if self._stop_flag.wait(delay):
                        return
                    if self._pause_flag.is_set():
                        return
                # Re-check loop bounds in case the user enabled/changed loop mid-pass.
                bounds = self._loop_tick_bounds(exp)
                if bounds:
                    self._all_notes_off()
                    cur_from = bounds[0]
                    continue
                break
        finally:
            self.audio_engine.stop()

        if not self._pause_flag.is_set():
            self._all_notes_off()
            self._state = "stopped"
            self._pos_tick = 0.0

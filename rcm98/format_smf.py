"""Standard MIDI File import (via mido).

Converts the absolute-tick event stream of an SMF into the internal model:
measures are derived from the time signature, note on/off pairs become
note events with ST/GT, and channel messages become the corresponding
RCP-style command events (CONTROL / PROGRAM / PITCH / AFTER_*).
"""

from __future__ import annotations

import os
from collections import deque

import mido

from . import format_project, model
from .model import RcmError, Song, Track


def load_file(path, *, normalize_tb: bool = True) -> Song:
    path_b = os.fsencode(path)
    try:
        mid = mido.MidiFile(filename=os.fsdecode(path_b))
    except Exception as exc:  # mido raises various errors on bad files
        raise RcmError(f"SMF load failed: {exc}") from exc
    if mid.type == 2:
        raise RcmError("SMF type 2 is not supported")

    song = Song()
    song.source_path = os.fsdecode(path_b)
    song.source_format = "smf"
    song.time_base = mid.ticks_per_beat or 480
    song.source_time_base = int(song.time_base)
    song.title = os.path.basename(path_b)

    beat_n, beat_d = 4, 4
    tempo_events = []
    for track in mid.tracks:
        for msg in track:
            if msg.type == "time_signature":
                # mido's denominator is already the value (4 = quarter).
                beat_n, beat_d = msg.numerator, msg.denominator
            elif msg.type == "set_tempo":
                pass
    song.beat_n, song.beat_d = beat_n, beat_d
    measure_len = max(1, beat_n * song.time_base * 4 // beat_d)

    for mido_track in mid.tracks:
        # Collect absolute-tick channel events; detect a pure conductor track.
        abs_events = []
        tick = 0
        has_channel = False
        track_name = None
        for msg in mido_track:
            tick += msg.time
            if msg.is_meta:
                if msg.type == "track_name" and track_name is None:
                    track_name = msg.name
                elif msg.type == "set_tempo":
                    tempo_events.append((tick, float(msg.tempo)))
                continue
            if msg.type == "sysex":
                sx = bytes([0xF0]) + bytes(msg.data) + bytes([0xF7])
                song.ctrl_sysex.setdefault("SMF", []).append(sx)
                continue
            has_channel = True
            abs_events.append((tick, msg))
        if not has_channel:
            continue

        # Pair note on/off (FIFO per channel+note).
        pending = {}
        items = []  # (tick, rcp_event_without_st)
        for tick, msg in abs_events:
            ch = msg.channel
            if msg.type == "note_on" and msg.velocity > 0:
                pending.setdefault((ch, msg.note), deque()).append(
                    (tick, msg.velocity))
            elif msg.type in ("note_on", "note_off"):
                queue = pending.get((ch, msg.note))
                if queue:
                    on_tick, vel = queue.popleft()
                    items.append((on_tick, (msg.note, on_tick,
                                            max(tick - on_tick, 1), vel)))
            elif msg.type == "control_change":
                items.append((tick, (model.CONTROL, tick, msg.control, msg.value)))
            elif msg.type == "program_change":
                items.append((tick, (model.PROGRAM, tick, msg.program, 0)))
            elif msg.type == "pitchwheel":
                value = msg.pitch + 8192
                items.append((tick, (model.PITCH, tick, value & 0x7F,
                                     (value >> 7) & 0x7F)))
            elif msg.type == "aftertouch":
                items.append((tick, (model.AFTER_C, tick, msg.value, 0)))
            elif msg.type == "polytouch":
                items.append((tick, (model.AFTER_K, tick, msg.note, msg.value)))
        for (ch, note), queue in pending.items():
            for on_tick, vel in queue:
                items.append((on_tick, (note, on_tick, measure_len // 4, vel)))
        items.sort(key=lambda it: it[0])

        # Split events cleanly on measure boundaries so every measure keeps
        # exact ``sum(ST) == measure_len`` and ``0 <= ST <= st_limit``,
        # preserving leading rests and every note's absolute tick.
        measures = []
        if items:
            if measure_len > 0xFF:
                song.is_g = True
            st_limit = 0xFFFF if measure_len > 0xFF else 0xFF
            last_measure = items[-1][0] // measure_len
            buckets = [[] for _ in range(last_measure + 1)]
            for tick, (cmd, _t, a, b) in items:
                buckets[tick // measure_len].append((tick % measure_len, cmd, a, b))

            def _emit_rest(out, ticks):
                rem = int(ticks)
                while rem > 0:
                    chunk = min(rem, st_limit)
                    out.append((60, chunk, 0, 0))
                    rem -= chunk

            for b_evs in buckets:
                m = []
                if not b_evs:
                    _emit_rest(m, measure_len)
                    measures.append(m)
                    continue
                if b_evs[0][0] > 0:
                    _emit_rest(m, b_evs[0][0])
                for i, (rel, cmd, a, b) in enumerate(b_evs):
                    nxt_rel = b_evs[i + 1][0] if i + 1 < len(b_evs) else measure_len
                    gap = max(0, nxt_rel - rel)
                    if gap <= st_limit:
                        m.append((cmd, gap, a, b))
                    else:
                        m.append((cmd, st_limit, a, b))
                        _emit_rest(m, gap - st_limit)
                measures.append(m)

        track = Track()
        track.track_no = len(song.tracks)
        channels = {msg.channel for _t, msg in abs_events if hasattr(msg, "channel")}
        track.midi_ch = min(channels) if channels else -1
        if track_name:
            raw = track_name.encode("latin-1", errors="replace")
            try:
                text = raw.decode("utf-8")
                track.memo = text.encode("cp932", errors="replace")[:36]
            except UnicodeDecodeError:
                track.memo = raw[:36]
        flat = []
        for measure in measures:
            flat.extend(measure)
            flat.append((model.MEAS_END, 0, 0xFC, 0x00))
        flat.append((model.TRACK_END, 0, 0, 0))
        track.extracted_events = flat
        track.measures = measures
        song.tracks.append(track)

    if tempo_events:
        song.smf_tempo_events = sorted(set(tempo_events))
        if song.smf_tempo_events:
            song.tempo = round(60_000_000.0 / song.smf_tempo_events[0][1], 3)
    format_project.load_sidecar(song, song.source_path)
    if normalize_tb and song.time_base != model.INTERNAL_TIME_BASE:
        model.rescale_song_time_base(song, model.INTERNAL_TIME_BASE)
    format_project.apply_pending_st_shift_ext(song)
    return song


"""Standard MIDI File export (Phase 2, DESIGN.md §9 item 3).

Writes the internal model back out as an SMF format 1 file, using the
same expansion the player uses (model.expand_song):

* a conductor track carries the song title, the time signature and the
  tempo map, plus the control-file SysEx setup from the default
  expansion (muted tracks excluded, as in playback);
* one track per song track that produced at least one event in the
  include-muted expansion (so muted tracks are exported too) or has a
  non-empty memo, named after the track memo.

Only SMF export is supported; writing RCP back is deferred (user
decision, 2026-12-08).
"""

from __future__ import annotations

import os

import mido

from . import format_project, model


def _smf_text(text: str) -> str:
    """Encode text as cp932 raw bytes passed through mido's latin-1 tunnel."""
    return (text or "").encode("cp932", errors="replace").decode("latin-1")


def _strip_framing(data) -> bytes:
    """Remove the F0/F7 framing bytes of a full SysEx message (mido
    'sysex' messages carry the payload between them only)."""
    b = bytes(data)
    if b[:1] == b"\xF0":
        b = b[1:]
    if b[-1:] == b"\xF7":
        b = b[:-1]
    return b


def _event_to_message(ev, delta):
    """Convert one expanded event tuple to a mido message (or None)."""
    kind = ev[0]
    if kind == "note_on":
        _k, ch, note, vel = ev
        return mido.Message("note_on", channel=ch, note=note,
                            velocity=vel, time=delta)
    if kind == "note_off":
        _k, ch, note = ev
        return mido.Message("note_off", channel=ch, note=note,
                            velocity=64, time=delta)
    if kind == "control":
        _k, ch, ctrl, val = ev
        return mido.Message("control_change", channel=ch, control=ctrl,
                            value=val, time=delta)
    if kind == "program":
        _k, ch, prog = ev
        return mido.Message("program_change", channel=ch, program=prog,
                            time=delta)
    if kind == "pitch":
        _k, ch, value = ev
        return mido.Message("pitchwheel", channel=ch, pitch=value - 8192,
                            time=delta)
    if kind == "after_ch":
        _k, ch, val = ev
        return mido.Message("aftertouch", channel=ch, value=val, time=delta)
    if kind == "after_key":
        _k, ch, note, val = ev
        return mido.Message("polytouch", channel=ch, note=note, value=val,
                            time=delta)
    if kind == "sysex":
        return mido.Message("sysex", data=list(_strip_framing(ev[1])),
                            time=delta)
    return None


def export_smf(song, dest_path):
    """Export `song` as SMF format 1 to dest_path.

    Returns {"tracks": <tracks in the file, conductor included>,
             "notes": <note_on messages written>,
             "path": <dest_path as str>}.
    """
    exp_default = model.expand_song(song)
    exp_all = model.expand_song(song, include_muted=True)

    mid = mido.MidiFile(type=1, ticks_per_beat=song.time_base)

    # --- conductor track ---------------------------------------------------
    conductor = mido.MidiTrack()
    mid.tracks.append(conductor)
    conductor.append(mido.MetaMessage("track_name", name=_smf_text(song.title_text()),
                                      time=0))
    conductor.append(mido.MetaMessage(
        "time_signature", numerator=song.beat_n, denominator=song.beat_d,
        clocks_per_click=24, notated_32nd_notes_per_beat=8, time=0))
    items = []  # (tick, seq, kind, payload)
    for tick, usec_per_beat in exp_default.tempo_events:
        items.append((tick, len(items), "tempo", int(round(usec_per_beat))))
    for tick, sx in exp_default.sysex_events:
        items.append((tick, len(items), "sysex", sx))
    items.sort(key=lambda it: (it[0], it[1]))
    last = 0
    for tick, _seq, kind, payload in items:
        delta = tick - last
        last = tick
        if kind == "tempo":
            conductor.append(mido.MetaMessage("set_tempo", tempo=payload,
                                              time=delta))
        else:
            conductor.append(mido.Message(
                "sysex", data=list(_strip_framing(payload)), time=delta))
    conductor.append(mido.MetaMessage(
        "end_of_track", time=max(0, exp_default.total_ticks - last)))

    # --- one track per song track ------------------------------------------
    by_track = {}
    for (tick, ev), tidx in zip(exp_all.events, exp_all.event_tracks):
        by_track.setdefault(tidx, []).append((tick, ev))

    notes = 0
    for tidx, track in enumerate(song.tracks):
        evs = by_track.get(tidx, [])
        if not evs and not track.memo_text():
            continue
        mtrack = mido.MidiTrack()
        mid.tracks.append(mtrack)
        name = track.memo_text() or f"Track {tidx + 1}"
        mtrack.append(mido.MetaMessage("track_name", name=_smf_text(name), time=0))
        last = 0
        for tick, ev in evs:
            msg = _event_to_message(ev, tick - last)
            if msg is None:
                continue
            last = tick
            if ev[0] == "note_on":
                notes += 1
            mtrack.append(msg)
        mtrack.append(mido.MetaMessage(
            "end_of_track", time=max(0, exp_all.total_ticks - last)))

    dest = os.fspath(dest_path)
    parent = os.path.dirname(os.path.abspath(dest))
    os.makedirs(parent, exist_ok=True)
    mid.save(dest)
    result = {"tracks": len(mid.tracks), "notes": notes, "path": dest}
    sc = format_project.save_sidecar(song, dest)
    if sc:
        result["sidecar"] = sc
    return result

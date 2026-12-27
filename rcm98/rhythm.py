"""Rhythm map (matrix) model for drum tracks.

Pure computation behind the edit screen's matrix view: rows are drum
instruments, columns are 16th-note steps of one measure.  Display only
-- the underlying events are never moved or quantized; hits that fall
between steps are reported as off-grid and drawn at their floor step.
"""

from . import model
from .instnames import GM_DRUM_NAMES

# Canonical velocities of the three display tiers (Phase 3b).
VEL_TIERS = (40, 80, 110)


def tier_of(vel):
    """Display/editing tier of a velocity: 0 weak, 1 mid, 2 strong.
    The bands match the matrix glyphs (○ <50, ◎ 50-89, ● >=90)."""
    return 0 if vel < 50 else 1 if vel < 90 else 2


def _sounding(ev):
    """Whether a note event actually sounds.  This mirrors the
    expansion rule (model.expand_song emits a note only when both
    GT > 0 and VEL > 0): a VEL=0 hit and a GT=0 rest event are both
    silent occupancy, however they are written in the data."""
    return ev[0] < 0x80 and ev[2] > 0 and ev[3] > 0


def track_instruments(song, track, gm=False):
    """(rows, names): every instrument (note number) the track plays
    with vel > 0 in any measure, descending, with display names.
    Phase 3b edits against this track-wide row set."""
    notes = set()
    for measure in track.measures:
        for ev in measure:
            if _sounding(ev):
                notes.add(ev[0])
    rows = sorted(notes, reverse=True)
    return rows, {n: drum_name(song, n, gm) for n in rows}


def cell_events(measure, step, note, s):
    """Event indices of one matrix cell, split into (on_grid, off_grid).

    A hit belongs to cell (note, s) when its expansion position falls
    in step s; it is on-grid when the position is exactly s * step.
    Cells with any off-grid hit are read-only in the matrix (Phase 3b).
    """
    on, off = [], []
    pos = 0
    for i, ev in enumerate(measure):
        if _sounding(ev) and ev[0] == note \
                and pos // step == s:
            (on if pos % step == 0 else off).append(i)
        pos += model.effective_st(ev)
    return on, off


def cell_silent(measure, step, note, s):
    """Event indices of the silent note events in one cell -- events
    that occupy the cell without sounding (VEL=0, or GT=0 whatever
    the velocity) -- split into (on_grid, off_grid) like cell_events.
    The matrix draws them with a dedicated mark and toggles revive
    them instead of inserting a second event at the same tick."""
    on, off = [], []
    pos = 0
    for i, ev in enumerate(measure):
        if ev[0] < 0x80 and not _sounding(ev) and ev[0] == note \
                and pos // step == s:
            (on if pos % step == 0 else off).append(i)
        pos += model.effective_st(ev)
    return on, off


def step_ticks(song):
    """Ticks per 16th-note step, or 0 when the time base has no grid."""
    tb = song.time_base
    return tb // 4 if tb >= 4 and tb % 4 == 0 else 0


def drum_name(song, note, gm=False):
    """Display name for a drum note: the GM drum map in GM translation
    mode, else the song's own rhythm assign table, else the GM name."""
    if not gm:
        for a in song.rhythm_assigns:
            if a["note_no"] == note:
                name = a["name"].decode("cp932", errors="replace").strip()
                if name:
                    return name
    return GM_DRUM_NAMES.get(note, f"Note {note}")


def build_matrix(song, measure, gm=False, rows=None):
    """Bucket one measure's drum hits into (note, step) cells.

    Returns None when no 16th grid exists for the song's time base.
    Otherwise a dict:
      step:   ticks per step
      steps:  number of step columns (covers the measure's data
              length -- a measure whose events end early has fewer
              steps; there are no cells beyond the last event)
      rows:   note numbers used in this measure, descending
      names:  {note: display name}
      cells:  {(note, step): (max_vel, hit_count, any_offgrid)}
      silent: {(note, step): (count, any_offgrid)} for VEL=0 events
      offgrid: number of hits not on a step boundary
      hits:   total number of hits (sum of cell counts)
    """
    step = step_ticks(song)
    if step <= 0:
        return None
    total = model.measure_ticks(measure)
    steps = max(1, (total + step - 1) // step)
    cells = {}
    silent = {}
    offgrid = 0
    hits = 0
    pos = 0
    for ev in measure:
        if ev[0] < 0x80:
            note = ev[0]
            s = pos // step
            off = (pos % step) != 0
            key = (note, s)
            if _sounding(ev):
                if off:
                    offgrid += 1
                hits += 1
                if key in cells:
                    v, c, o = cells[key]
                    cells[key] = (max(v, ev[3]), c + 1, o or off)
                else:
                    cells[key] = (ev[3], 1, off)
            else:
                c, o = silent.get(key, (0, False))
                silent[key] = (c + 1, o or off)
        pos += model.effective_st(ev)
    if rows is None:
        rows = sorted({n for n, _s in cells}, reverse=True)
    names = {n: drum_name(song, n, gm) for n in rows}
    return {"step": step, "steps": steps, "rows": rows, "names": names,
            "cells": cells, "silent": silent, "offgrid": offgrid,
            "hits": hits}

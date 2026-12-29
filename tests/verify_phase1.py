#!/usr/bin/env python3
"""Phase 1 verification (DESIGN.md §9 items 1, 2, 5).

Loads every .rcp under ~/workspace/smu-log/ish_contents/ with the new
parser, aggregates (track count, total note-ons, total ticks) from the
expanded model, and compares against the corresponding rcm2smf-produced
.mid under ~/workspace/smu-log/midi_out/ aggregated with mido.

SUMMERT is excluded per §9-2 (its source data is corrupt); the loader is
expected to reject it with a clear error instead of crashing (§9-5).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import mido  # noqa: E402

from rcm98 import format_rcp, model  # noqa: E402
from rcm98.model import RcmError  # noqa: E402

RCP_ROOT = os.path.expanduser("~/workspace/smu-log/ish_contents")
MID_ROOT = os.path.expanduser("~/workspace/smu-log/midi_out")
EXCLUDED = {"SUMMERT"}


def norm_key(rel_path_b: bytes) -> tuple:
    """Normalize a relative path to a tuple of str components (stem only
    for the last one), decoding each component as UTF-8 or CP932."""
    parts = []
    for comp in rel_path_b.split(b"/"):
        try:
            s = comp.decode("utf-8")
        except UnicodeDecodeError:
            s = comp.decode("cp932", errors="replace")
        parts.append(s)
    stem, _ext = os.path.splitext(parts[-1])
    parts[-1] = stem
    return tuple(parts)


def collect(root_b: bytes, ext: bytes):
    found = {}
    for dirpath, _dirs, files in os.walk(root_b):
        for name in files:
            if name.lower().endswith(ext):
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, root_b)
                found[norm_key(rel)] = full
    return found


def aggregate_mid(path_b: bytes):
    mid = mido.MidiFile(filename=os.fsdecode(path_b))
    note_ons = 0
    total_ticks = 0
    for track in mid.tracks:
        tick = 0
        for msg in track:
            tick += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                note_ons += 1
        total_ticks = max(total_ticks, tick)
    return len(mid.tracks), note_ons, total_ticks


def main():
    if not os.path.isdir(RCP_ROOT) or not os.path.isdir(MID_ROOT):
        print(f"[SKIP] external corpus dirs not found: {RCP_ROOT} / {MID_ROOT}")
        return 0
    rcps = collect(os.fsencode(RCP_ROOT), b".rcp")
    mids = collect(os.fsencode(MID_ROOT), b".mid")
    print(f"RCP files: {len(rcps)}   MID files: {len(mids)}")
    print()
    header = (f"{'file':28} {'trk':>4} {'notes':>7} {'ticks':>8} | "
              f"{'trk':>4} {'notes':>7} {'ticks':>8} | verdict")
    print(header)
    print("-" * len(header))

    n_ok = n_ng = n_excluded = n_error = 0
    for key in sorted(rcps):
        label = "/".join(key)
        stem = key[-1].upper()
        path = rcps[key]
        if stem in EXCLUDED:
            try:
                song = format_rcp.load_file(path)
                expanded = model.expand_song(song)
                print(f"{label:28} loaded?! notes={expanded.note_on_count} "
                      f"ticks={expanded.total_ticks} | EXCLUDED but loaded")
                n_ng += 1
            except RcmError as exc:
                print(f"{label:28} EXCLUDED (§9-2, load rejected cleanly: {exc})")
                n_excluded += 1
            continue
        try:
            song = format_rcp.load_file(path)
            expanded = model.expand_song(song)
        except Exception as exc:
            print(f"{label:28} LOAD ERROR: {exc}")
            n_error += 1
            continue
        mid_path = mids.get(key)
        if mid_path is None:
            print(f"{label:28} NO CORRESPONDING MID")
            n_error += 1
            continue
        m_trk, m_notes, m_ticks = aggregate_mid(mid_path)
        notes_ok = expanded.note_on_count == m_notes
        ticks_ok = expanded.total_ticks == m_ticks
        verdict = "OK" if (notes_ok and ticks_ok) else (
            f"NG notes:{expanded.note_on_count}!={m_notes} " if not notes_ok else ""
        ) + (f"NG ticks:{expanded.total_ticks}!={m_ticks}" if not ticks_ok else "")
        if notes_ok and ticks_ok:
            n_ok += 1
        else:
            n_ng += 1
        print(f"{label:28} {len(song.tracks):>4} {expanded.note_on_count:>7} "
              f"{expanded.total_ticks:>8} | {m_trk:>4} {m_notes:>7} "
              f"{m_ticks:>8} | {verdict.strip()}")
        if song.warnings:
            print(f"{'':28} warnings: {song.warnings[0]}"
                  + (f" (+{len(song.warnings) - 1} more)"
                     if len(song.warnings) > 1 else ""))

    print()
    print(f"match: {n_ok}  mismatch: {n_ng}  excluded: {n_excluded}  "
          f"errors: {n_error}")
    return 0 if (n_ng == 0 and n_error == 0) else 1


if __name__ == "__main__":
    sys.exit(main())

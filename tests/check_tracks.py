#!/usr/bin/env python3
"""Supplementary §9-1 check: per-track note-on counts.

For each RCP file, expand one track at a time and compare its note-on
count with the note-on count of the corresponding music track in the
rcm2smf-produced SMF (music tracks = SMF tracks containing note messages,
in order; model tracks are taken in the order rcm2smf would convert them,
i.e. non-empty and not muted).
"""

import copy
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import mido  # noqa: E402

from rcm98 import format_rcp, model  # noqa: E402
from verify_phase1 import collect, RCP_ROOT, MID_ROOT, EXCLUDED  # noqa: E402


def main():
    rcps = collect(os.fsencode(RCP_ROOT), b".rcp")
    mids = collect(os.fsencode(MID_ROOT), b".mid")
    bad = 0
    checked = 0
    for key in sorted(rcps):
        stem = key[-1].upper()
        if stem in EXCLUDED:
            continue
        song = format_rcp.load_file(rcps[key])
        mid = mido.MidiFile(filename=os.fsdecode(mids[key]))
        smf_note_tracks = []
        for track in mid.tracks:
            count = sum(1 for m in track
                        if m.type == "note_on" and m.velocity > 0)
            if count > 0:
                smf_note_tracks.append(count)
        model_note_tracks = []
        for track in song.tracks:
            if not track.extracted_events or len(track.extracted_events) <= 1 \
                    or track.muted:
                continue
            one = copy.copy(song)
            one.tracks = [track]
            one.ctrl_sysex = {}
            count = model.expand_song(one).note_on_count
            if count > 0:
                model_note_tracks.append(count)
        checked += 1
        ok = model_note_tracks == smf_note_tracks
        if not ok:
            bad += 1
        print(f"{'/'.join(key):28} per-track notes "
              f"{'OK ' if ok else 'NG '} model={model_note_tracks} "
              f"smf={smf_note_tracks}")
    print(f"\nfiles checked: {checked}, mismatched: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

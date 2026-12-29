"""Corpus 2 verification (the rcpsample haul, 2026-12-08): every
RCP/G36 must load, and note counts + total ticks must match rcm2smf
conversions where rcm2smf can convert the file at all.  Reference
SMFs are produced in tests/refs_corpus2 (see GOAL.md 2026-12-08 entry).
Files rcm2smf cannot convert (defective/missing control files) are
listed as no-ref: our loader must still load them without crashing.
"""
import glob
import os
import sys

sys.path.insert(0, ".")
import mido
from rcm98 import format_rcp, model

REF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "refs_corpus2")


def mid_stats(path):
    mid = mido.MidiFile(path, clip=True)
    notes = 0
    total = 0
    for tr in mid.tracks:
        t = 0
        for msg in tr:
            t += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                notes += 1
        total = max(total, t)
    return notes, total


def main():
    ok = diff = noref = 0
    raw_dirs = [os.path.join(os.path.dirname(REF_DIR), "..", "corpus2"), REF_DIR]
    files = []
    for d in raw_dirs:
        if os.path.isdir(d):
            files.extend(glob.glob(os.path.join(d, "*.RCP")))
            files.extend(glob.glob(os.path.join(d, "*.rcp")))
            files.extend(glob.glob(os.path.join(d, "*.G36")))
    seen = set()
    if not files:
        print(f"[SKIP] no corpus files found in {raw_dirs}")
        return 0
    for path in sorted(files):
        name = os.path.basename(path)
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        song_raw = format_rcp.load_file(os.fsencode(path), normalize_tb=False)
        exp_raw = model.expand_song(song_raw)
        song_norm = format_rcp.load_file(os.fsencode(path), normalize_tb=True)
        assert song_norm.time_base == 480
        exp_norm = model.expand_song(song_norm)
        factor = 480 // song_raw.time_base
        assert exp_norm.note_on_count == exp_raw.note_on_count, (name, exp_norm.note_on_count, exp_raw.note_on_count)
        assert exp_norm.total_ticks == exp_raw.total_ticks * factor, (name, exp_norm.total_ticks, exp_raw.total_ticks * factor)
        ours = (exp_raw.note_on_count, exp_raw.total_ticks)
        ref_path = os.path.join(REF_DIR, name + ".mid")
        if not os.path.exists(ref_path):
            noref += 1
            print(f"{name:16} no-ref (loads: notes={ours[0]}, tb480_ok)")
            continue
        ref = mid_stats(ref_path)
        if ours == ref:
            ok += 1
        else:
            diff += 1
            print(f"{name:16} DIFF ours={ours} ref={ref}")
    print(f"corpus2: OK {ok} / DIFF {diff} / no-ref {noref}")
    assert diff == 0 and ok >= 20
    print("CORPUS2 CHECKS: PASS")


if __name__ == "__main__":
    main()

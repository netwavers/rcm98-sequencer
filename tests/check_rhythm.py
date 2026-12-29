"""Phase 3a rhythm map checks: matrix bucketing must preserve every
hit, names come from the song's assign table (or the GM drum map in
translation mode), and off-grid hits are counted, never moved."""
import os
import sys

sys.path.insert(0, ".")
from rcm98 import format_rcp, rhythm

HEAVEN = b"/home/hatch/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp"
if not os.path.isfile(HEAVEN):
    print(f"[SKIP] external corpus file not found: {HEAVEN.decode(errors='replace')}")
    sys.exit(0)

song = format_rcp.load_file(HEAVEN)
tr = song.tracks[9]  # TRK10 "Drums", CH10
assert tr.ch_no == 9

total_hits = total_off = 0
for meas in tr.measures:
    m = rhythm.build_matrix(song, meas)
    assert m is not None and m["step"] == 12
    # steps cover the measure's data length (Phase 3b amendment):
    # the 96-tick first measure has 8, full 192-tick measures have 16
    from rcm98 import model as _model
    assert m["steps"] == max(1, -(-_model.measure_ticks(meas) // 12))
    total_hits += m["hits"]
    total_off += m["offgrid"]
    # cell counts must add back up to the hit total (nothing lost)
    assert sum(c[1] for c in m["cells"].values()) == m["hits"]
print(f"a) bucketing: hits={total_hits} offgrid={total_off}")
assert total_hits == 1083, total_hits
assert total_off == 14, total_off
print("a) PASS (1083 hits preserved, 14 off-grid)")

# Names: native view uses the song's assign table.
assert rhythm.drum_name(song, 49) == "Crash Cym"
assert rhythm.drum_name(song, 36) in ("Acou BD", "Bass Drum 1")
# GM view uses the GM drum map.
assert rhythm.drum_name(song, 49, gm=True) == "Crash Cymbal 1"
assert rhythm.drum_name(song, 36, gm=True) == "Bass Drum 1"
print("b) PASS (assign names native, GM names in translation mode)")

# The song's main groove: snare backbeat on steps 4/12 with the kick
# anchored on 0/8 -- the dominant pattern across the song's measures.
groove = 0
for meas in tr.measures:
    m = rhythm.build_matrix(song, meas)
    kick = {s for (n, s) in m["cells"] if n == 36}
    snare = {s for (n, s) in m["cells"] if n == 38}
    if snare == {4, 12} and {0, 8} <= kick:
        groove += 1
assert groove >= 10, groove
print(f"c) PASS (backbeat groove found in {groove} measures)")
print("RHYTHM CHECKS: PASS")

"""Phase 4 acceptance checks (DESIGN.md §15):
4-1 lane series extraction reflects the data (EXP curve, bend span)
4-2 list annotations: CC names, bend semitone conversion
4-3 RPN bend-range sequences are labeled and parsed
4-4 (regressions live in the other check files)"""
import glob
import os
import os
import sys

sys.path.insert(0, ".")
from rcm98 import format_rcp, lane, model

HEAVEN = b"/home/hatch/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp"
if not os.path.isfile(HEAVEN):
    print(f"[SKIP] external corpus file not found: {HEAVEN.decode(errors='replace')}")
    sys.exit(0)
song = format_rcp.load_file(HEAVEN)

# --- 4-1: series extraction -------------------------------------------
tr8 = song.tracks[7]   # Vocal 2: 38 bends, 89 expression events
params = lane.params_in_track(tr8)
assert ("pitch", None) in params and ("cc", 11) in params, params
assert lane.track_bend_range(song, tr8) == 12  # CM6 patch bank

# expression: find a measure with CC11 events, then the next measure
# must start carried-in (no leading None).
found = None
for mi, meas in enumerate(tr8.measures):
    if any(e[0] == model.CONTROL and e[2] == 11 for e in meas):
        found = mi
        break
assert found is not None
vals = lane.series(song, tr8, found, ("cc", 11), 192, 96)
assert all(v is not None for v in vals), "carried step function"
assert all(0.0 <= v <= 1.0 for v in vals)
if found + 1 < len(tr8.measures):
    nxt = lane.series(song, tr8, found + 1, ("cc", 11), 192, 96)
    assert nxt[0] is not None, "value carries into the next measure"
print("4-1a PASS (EXPRESSION series is a carried step function)")

tr13 = song.tracks[12]  # E.Guiter: 602 bends
pvals = set()
for mi, meas in enumerate(tr13.measures):
    for v in lane.series(song, tr13, mi, ("pitch", None), 192, 96):
        if v is not None:
            assert -1.0 <= v <= 1.0
            pvals.add(round(v, 3))
assert 0.0 in pvals, "bend returns to center somewhere"
# HEAVEN's guitar bends are vibrato-class: -0.17..+0.25 of full scale
# (about -2..+3 semitones at range 12) -- assert the measured span.
assert max(pvals) >= 0.2 and min(pvals) <= -0.1, (min(pvals), max(pvals))
print(f"4-1b PASS (PITCH series spans {min(pvals)}..{max(pvals)}, "
      "centers at 0)")

# VEL series: strongest note per column
tr11 = song.tracks[10]
mi = next(i for i, m in enumerate(tr11.measures)
          if any(e[0] < 0x80 and e[3] > 0 for e in m))
vvals = lane.series(song, tr11, mi, ("vel", None), 192, 96)
expect = max(e[3] for e in tr11.measures[mi]
             if e[0] < 0x80 and e[3] > 0) / 127.0
assert max(v for v in vvals if v is not None) == expect
print("4-1c PASS (VEL series peaks at the measure's strongest note)")

# --- 4-2: names and semitone conversion --------------------------------
assert lane.cc_name(11) == "EXPRESSION"
assert lane.cc_name(7) == "VOLUME"
assert lane.cc_name(10) == "PAN"
assert lane.cc_name(1) == "MODULATION"
assert lane.cc_name(42) is None
assert lane.bend_semitones(8192, 12) == 12.0
assert lane.bend_semitones(-8192, 12) == -12.0
assert lane.bend_semitones(0, 12) == 0.0
assert lane.bend_semitones(4096, 2) == 1.0
print("4-2 PASS (CC names; bend 8192@±12 = +12.00 st)")

# --- 4-3: RPN bend range in the corpus ----------------------------------
hits = 0
for pat in ("corpus2/*.RCP", "corpus2/*.G36",
            "/home/hatch/workspace/smu-log/ish_contents/**/*.rcp"):
    for path in glob.glob(pat, recursive=True):
        try:
            s = format_rcp.load_file(os.fsencode(path))
        except Exception:
            continue
        for tr in s.tracks:
            rng = lane._rpn_bend_range(tr)
            if not rng:
                continue
            hits += 1
            assert lane.track_bend_range(s, tr) == rng
            # the label must appear wherever the sequence sits
            # adjacent inside one measure (the common layout)
            adjacent = False
            labeled = False
            for meas in tr.measures:
                seq = [(e[2], e[3]) for e in meas
                       if e[0] == model.CONTROL]
                for a, b, c in zip(seq, seq[1:], seq[2:]):
                    if a == (101, 0) and b == (100, 0) and c == (6, rng):
                        adjacent = True
                for txt in lane.rpn_labels(meas).values():
                    if txt == f"RPN BEND RANGE {rng}":
                        labeled = True
            assert labeled or not adjacent, (path, rng)
    if hits >= 3:
        break
assert hits >= 1, "no RPN bend range found in the corpus"
print(f"4-3 PASS (RPN BEND RANGE parsed + labeled in {hits} tracks)")
print("LANE CHECKS: PASS")

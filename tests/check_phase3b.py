"""Phase 3b acceptance checks (DESIGN.md §14):
3b-1 toggle ON an empty cell -> SMF diff is exactly that one note
3b-2 toggle OFF a hit cell   -> SMF diff is exactly that one note,
                                 total ticks unchanged
3b-3 velocity tier change    -> SMF diff is exactly that note's vel
3b-4 HEAVEN's 14 off-grid drum hits survive matrix edits untouched
plus insert_note_at invariants (measure length never changes)."""
import os
import sys
from collections import Counter

sys.path.insert(0, ".")
import mido
from rcm98 import format_rcp, format_smf_export, model, rhythm

HEAVEN = b"/home/hatch/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp"
if not os.path.isfile(HEAVEN):
    print(f"[SKIP] external corpus file not found: {HEAVEN.decode(errors='replace')}")
    sys.exit(0)
TMP = "/tmp/p3b"
os.makedirs(TMP, exist_ok=True)


def load():
    return format_rcp.load_file(HEAVEN)


def smf_notes(song, name):
    path = os.path.join(TMP, name)
    format_smf_export.export_smf(song, path)
    mid = mido.MidiFile(path, clip=True)
    out = []
    for ti, tr in enumerate(mid.tracks):
        t = 0
        ons = {}
        for msg in tr:
            t += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                ons.setdefault((msg.channel, msg.note), []).append(t)
                out.append((t, msg.channel, msg.note, msg.velocity))
            elif msg.type in ("note_on", "note_off"):
                q = ons.get((msg.channel, msg.note))
                if q:
                    q.pop(0)
    return Counter(out), mid.ticks_per_beat


def diff(a, b):
    return (a - b), (b - a)


song = load()
tr = song.tracks[9]  # drums
step = rhythm.step_ticks(song)
assert step == 12

# Find the groove measure (kick {0,8..} / snare {4,12}) used below.
gm = None
for mi, meas in enumerate(tr.measures):
    m = rhythm.build_matrix(song, meas)
    kick = {s for (n, s) in m["cells"] if n == 36}
    snare = {s for (n, s) in m["cells"] if n == 38}
    if snare == {4, 12} and {0, 8} <= kick and 4 not in kick:
        gm = mi
        break
assert gm is not None
meas = tr.measures[gm]
base_ticks = model.measure_ticks(meas)

# --- 3b-1: toggle ON an empty cell (kick, step 4) -------------------
before, _ = smf_notes(song, "before.mid")
idx = model.insert_note_at(song, tr, gm, 4 * step, 36, 1,
                           rhythm.VEL_TIERS[1], step)
model.rebuild_extracted(tr)
assert model.measure_ticks(tr.measures[gm]) == base_ticks, "3b-1 length"
after, _ = smf_notes(song, "after.mid")
added, removed = diff(after, before)
assert len(added) == 1 and not removed, (added, removed)
(tick, ch, note, vel), = added.elements() if hasattr(added, "elements") else added
assert note == 36 and vel == 80, added
print(f"3b-1 PASS (one note added: tick {tick} note 36 vel 80)")

# --- 3b-2: toggle OFF the same cell ---------------------------------
song = load()
tr = song.tracks[9]
meas = tr.measures[gm]
before, _ = smf_notes(song, "before.mid")
on, off = rhythm.cell_events(meas, step, 36, 0)  # kick on step 0
assert on and not off
for ei in sorted(on, reverse=True):
    model.delete_event(song, tr, gm, ei)
model.rebuild_extracted(tr)
assert model.measure_ticks(tr.measures[gm]) == base_ticks, "3b-2 length"
after, _ = smf_notes(song, "after.mid")
added, removed = diff(after, before)
assert len(removed) == 1 and not added, (added, removed)
print("3b-2 PASS (one note removed, timing preserved)")

# --- 3b-3: velocity tier on the snare cell (step 4) ------------------
song = load()
tr = song.tracks[9]
meas = tr.measures[gm]
before, _ = smf_notes(song, "before.mid")
on, off = rhythm.cell_events(meas, step, 38, 4)
assert on and not off
for ei in on:
    ev = meas[ei]
    t = rhythm.tier_of(ev[3])
    model.set_event_field(song, tr, gm, ei, "vel",
                          rhythm.VEL_TIERS[min(2, t + 1)])
model.rebuild_extracted(tr)
after, _ = smf_notes(song, "after.mid")
added, removed = diff(after, before)
assert len(added) == 1 and len(removed) == 1, (added, removed)
(a,), (r,) = list(added), list(removed)
assert a[:3] == r[:3] and a[3] != r[3], (a, r)
print(f"3b-3 PASS (vel {r[3]} -> {a[3]} only)")

# --- 3b-4: off-grid hits are untouchable by matrix edits -------------
def offgrid_set(song):
    tr = song.tracks[9]
    out = set()
    for mi, meas in enumerate(tr.measures):
        pos = 0
        for ev in meas:
            if ev[0] < 0x80 and ev[3] > 0 and pos % step != 0:
                out.add((mi, pos, ev[0], ev[3]))
            pos += model.effective_st(ev)
    return out

song = load()
before_set = offgrid_set(song)
assert len(before_set) == 14, len(before_set)
tr = song.tracks[9]
# a batch of on-grid edits across several measures
for mi in (10, 40, 82):
    meas = tr.measures[mi]
    m = rhythm.build_matrix(song, meas)
    for note in (36, 38, 42):
        on, off = rhythm.cell_events(meas, step, note, 0)
        if off:
            continue
        if on:
            for ei in sorted(on, reverse=True):
                model.delete_event(song, tr, mi, ei)
        else:
            model.insert_note_at(song, tr, mi, 0, note, 1, 80, step)
    model.rebuild_extracted(tr)
after_set = offgrid_set(song)
assert after_set == before_set, (before_set ^ after_set)
print("3b-4 PASS (all 14 off-grid hits unchanged)")

# --- 3b-6: silent (VEL=0) cells --------------------------------------
# HEAVEN TRK10 measure 1 opens with a VEL=0 kick at POS 0: a silent
# event occupying step 0.  The matrix must see it, revive it in place
# (no duplicate insertion), tier it, and delete it cleanly.
song = load()
tr = song.tracks[9]
son, soff = rhythm.cell_silent(tr.measures[0], step, 36, 0)
assert son and not soff, (son, soff)
rows, _names = rhythm.track_instruments(song, tr)
m0 = rhythm.build_matrix(song, tr.measures[0], rows=rows)
assert m0["silent"].get((36, 0), (0, False))[0] >= 1
before, _ = smf_notes(song, "before.mid")
for ei in son:
    # mirror App._matrix_revive: velocity, plus gate repair (the
    # heaven kick is a GT=0 rest event; assign gate for 36 is 1)
    model.set_event_field(song, tr, 0, ei, "vel", rhythm.VEL_TIERS[1])
    if tr.measures[0][ei][2] == 0:
        model.set_event_field(song, tr, 0, ei, "gt", 1)
model.rebuild_extracted(tr)
after, _ = smf_notes(song, "after.mid")
added, removed = diff(after, before)
assert len(added) == 1 and not removed, (added, removed)
(tick, ch, note, vel), = list(added)
assert note == 36 and vel == 80, added
print("3b-6a PASS (silent cell revived: exactly one note appears)")

song = load()
tr = song.tracks[9]
son, _ = rhythm.cell_silent(tr.measures[0], step, 36, 0)
for ei in son:
    model.set_event_field(song, tr, 0, ei, "vel", rhythm.VEL_TIERS[2])
    if tr.measures[0][ei][2] == 0:
        model.set_event_field(song, tr, 0, ei, "gt", 1)
assert tr.measures[0][son[0]][3] == 110
assert tr.measures[0][son[0]][2] > 0
print("3b-6b PASS (tier on silent cell -> 110, gate repaired)")

# classification: a GT=0 event never sounds, whatever its velocity
fake = [(36, 12, 0, 106), (38, 12, 1, 100)]
on, off = rhythm.cell_events(fake, 12, 36, 0)
son, soff = rhythm.cell_silent(fake, 12, 36, 0)
assert not on and not off and son == [0], (on, off, son)
on2, _ = rhythm.cell_events(fake, 12, 38, 1)
assert on2 == [1]
print("3b-6d PASS (GT=0/VEL>0 classified silent, not a hit)")

song = load()
tr = song.tracks[9]
exp_before = model.expand_song(song)
son, _ = rhythm.cell_silent(tr.measures[0], step, 36, 0)
for ei in sorted(son, reverse=True):
    model.delete_event(song, tr, 0, ei)
model.rebuild_extracted(tr)
exp_after = model.expand_song(song)
assert exp_after.note_on_count == exp_before.note_on_count
assert exp_after.total_ticks == exp_before.total_ticks
assert model.measure_ticks(tr.measures[0]) == 96  # length preserved
print("3b-6c PASS (silent delete: notes/ticks/measure length unchanged)")

# --- 3b-7: a measure's total step time is edit-invariant -------------
song = load()
tr = song.tracks[9]
assert model.measure_ticks(tr.measures[0]) == 96
mm = rhythm.build_matrix(song, tr.measures[0], rows=rows)
assert mm["steps"] == 8, mm["steps"]  # data length, not nominal 16
for bad_tick in (96, 180):
    try:
        model.insert_note_at(song, tr, 0, bad_tick, 36, 1, 80, step)
        raise AssertionError("insert beyond end did not raise")
    except ValueError:
        pass
assert model.measure_ticks(tr.measures[0]) == 96
print("3b-7a PASS (matrix steps = data length; beyond-end refused)")

song = load()
tr = song.tracks[9]
model.delete_event(song, tr, 0, 0)
assert model.measure_ticks(tr.measures[0]) == 96
assert tr.measures[0][0][3] == 0  # replaced by a silent dummy
print("3b-7b PASS (only-event delete -> dummy, measure length kept)")
print("PHASE3B CHECKS: PASS")

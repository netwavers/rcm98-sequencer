#!/usr/bin/env python3
"""Phase 2 checks (DESIGN.md §8 Phase 2 / §9 item 3).

Uses heaven.rcp (unmodified expansion: 8603 note-ons, 32160 ticks).

  a) Roundtrip invariant: rebuild_extracted() on every track of a
     fresh load, re-expand -> identical note count and total ticks.
  b) Acceptance (§9-3): edit one note, export SMF, and the reloaded
     note_on lists differ in exactly that one note (+2 pitch, same
     tick / track / velocity).
  c) Insert/delete timing: deleting a mid-measure note preserves the
     total ticks and drops exactly one note-on (ST-merge and
     dummy-replacement cases); inserting a note adds exactly one.
  d) Mute/refresh: Player.refresh() after a mode toggle re-expands the
     song (and preserves gm_translate / program overrides).

Note on (b): the brief's named target -- track index 10, measure 0,
event index 3 -- is the C4 (60, 96, 92, 0), a VEL=0 dummy note.  It
produces no note_on in either export, so a pitch-only edit to it is
unobservable in an SMF diff by construction.  The test therefore
verifies that exact target at the model level, and runs the SMF diff
on the first *sounding* note of the same track (measure 1, event 1:
(72, 24, 70, 75)) with the otherwise identical procedure.
Run: .venv/bin/python tests/check_phase2.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import mido  # noqa: E402

from rcm98 import format_rcp, format_smf_export, model  # noqa: E402
from rcm98.player import Player  # noqa: E402

TARGET = os.path.expanduser(
    "~/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp")
BASE_NOTES = 8603
BASE_TICKS = 32160


def load():
    return format_rcp.load_file(os.fsencode(TARGET))


class DummyBackend:
    name = "dummy"

    def __init__(self):
        self.msgs = []

    def send(self, msg):
        self.msgs.append(msg)

    def send_sysex(self, data):
        pass

    def close(self):
        pass


def note_list(path):
    """Sorted [(smf_track_index, abs_tick, note, velocity)] of
    note_on messages with velocity > 0 in an exported SMF."""
    mid = mido.MidiFile(path)
    out = []
    for ti, track in enumerate(mid.tracks):
        tick = 0
        for msg in track:
            tick += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                out.append((ti, tick, msg.note, msg.velocity))
    return sorted(out)


def check_a():
    song = load()
    for track in song.tracks:
        model.rebuild_extracted(track)
    exp = model.expand_song(song)
    assert exp.note_on_count == BASE_NOTES, exp.note_on_count
    assert exp.total_ticks == BASE_TICKS, exp.total_ticks
    print(f"a) roundtrip invariant: PASS "
          f"(notes={exp.note_on_count}, ticks={exp.total_ticks})")


def check_b(tmp):
    # Model-level check on the brief's exact target (a VEL=0 dummy).
    song = load()
    track = song.tracks[10]
    ev = track.measures[0][3]
    assert ev == (60, 96, 92, 0), ev
    new = model.set_event_field(song, track, 0, 3, "note", ev[0] + 2)
    assert new == (62, 96, 92, 0), new
    assert track.measures[0][3] == (62, 96, 92, 0)

    # SMF diff on the first sounding note of the same track.
    plain = os.path.join(tmp, "plain.mid")
    edited = os.path.join(tmp, "edited.mid")
    format_smf_export.export_smf(load(), plain)

    song = load()
    track = song.tracks[10]
    target = None
    for mi, measure in enumerate(track.measures):
        for ei, ev in enumerate(measure):
            if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
                target = (mi, ei, ev)
                break
        if target:
            break
    assert target is not None
    mi, ei, ev = target
    model.set_event_field(song, track, mi, ei, "note", ev[0] + 2)
    model.rebuild_extracted(track)
    format_smf_export.export_smf(song, edited)

    before = note_list(plain)
    after = note_list(edited)
    assert len(before) == len(after), (len(before), len(after))
    diffs = [(b, a) for b, a in zip(before, after) if b != a]
    assert len(diffs) == 1, diffs[:5]
    (bt, bk, bn, bv), (at, ak, an, av) = diffs[0]
    assert bt == at and bk == ak and bv == av and an == bn + 2, diffs[0]
    print(f"b) acceptance §9-3: PASS (one diff: track {bt}, tick {bk}, "
          f"note {bn} -> {an}, vel {bv}; model target C4+2 verified)")


def check_c():
    base = model.expand_song(load())

    # Delete a mid-measure sounding note (not the first event, so the
    # ST-merge path applies when possible; the dummy path is checked
    # separately below).
    song = load()
    track = song.tracks[10]
    cand = None
    for mi, measure in enumerate(track.measures):
        for ei, ev in enumerate(measure):
            if ei > 0 and ev[0] < 0x80 and len(ev) > 3 \
                    and ev[2] > 0 and ev[3] > 0:
                cand = (mi, ei)
                break
        if cand:
            break
    assert cand is not None
    mi, ei = cand
    n_before = len(track.measures[mi])
    model.delete_event(song, track, mi, ei)
    measure = track.measures[mi]
    if len(measure) == n_before:
        # Dummy replacement: same length, a VEL=0 note at the index.
        assert measure[ei][0] < 0x80 and measure[ei][3] == 0, measure[ei]
        how = "dummy replacement"
    else:
        assert len(measure) == n_before - 1
        how = "ST merged into previous event"
    model.rebuild_extracted(track)
    exp = model.expand_song(song)
    assert exp.total_ticks == base.total_ticks, exp.total_ticks
    assert exp.note_on_count == base.note_on_count - 1, exp.note_on_count
    print(f"c1) delete mid-measure note: PASS ({how}; "
          f"notes {base.note_on_count} -> {exp.note_on_count}, "
          f"ticks unchanged)")

    # Dummy replacement at index 0 (no previous event to merge into).
    song = load()
    done = False
    for t in song.tracks:
        for mi, measure in enumerate(t.measures):
            if len(measure) >= 2 and measure[0][0] < 0x80 \
                    and model.effective_st(measure[0]) > 0:
                st0 = model.effective_st(measure[0])
                model.delete_event(song, t, mi, 0)
                after = t.measures[mi]
                assert len(after) == len(measure)
                assert after[0][3] == 0 and after[0][1] == st0, after[0]
                model.rebuild_extracted(t)
                exp = model.expand_song(song)
                assert exp.total_ticks == base.total_ticks
                done = True
                break
        if done:
            break
    assert done
    print("c2) delete at measure head -> VEL=0 dummy: PASS "
          "(step time preserved, total ticks unchanged)")

    # Insert a note after the PROGRAM event of track 10, measure 0.
    song = load()
    track = song.tracks[10]
    at = model.insert_note_after(song, track, 0, 0)
    assert at == 1 and track.measures[0][1] == (60, 0, song.time_base, 100)
    model.rebuild_extracted(track)
    exp = model.expand_song(song)
    assert exp.total_ticks == base.total_ticks, exp.total_ticks
    assert exp.note_on_count == base.note_on_count + 1, exp.note_on_count
    print(f"c3) insert note: PASS (notes {base.note_on_count} -> "
          f"{exp.note_on_count}, ticks unchanged)")


def check_d():
    song = load()
    player = Player(song, DummyBackend())
    tempo_before = list(player.expanded.tempo_events)
    song.tracks[0].mode ^= 1  # mute the Tempo track
    player.refresh()
    expected = model.expand_song(song)
    assert player.expanded.note_on_count == expected.note_on_count
    # Track 0 carries the tempo events: the tempo map must change,
    # which proves refresh() really re-expanded the song.
    assert player.expanded.tempo_events == expected.tempo_events
    assert player.expanded.tempo_events != tempo_before
    print(f"d) mute + refresh: PASS (notes={player.expanded.note_on_count}"
          f" == fresh expansion; tempo points "
          f"{len(tempo_before)} -> {len(player.expanded.tempo_events)})")

    song = load()
    player = Player(song, DummyBackend(), gm_translate=True)
    player.set_override(3, 42)
    player.refresh()
    assert player.gm_translate is True
    assert player.program_overrides == {3: 42}
    print("d2) refresh preserves gm_translate + overrides: PASS")


def main():
    if not os.path.isfile(TARGET):
        print(f"[SKIP] external corpus file not found: {TARGET}")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        check_a()
        check_b(tmp)
        check_c()
        check_d()
    print("PHASE2 CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

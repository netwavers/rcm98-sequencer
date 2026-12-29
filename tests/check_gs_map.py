#!/usr/bin/env python3
"""GS-translation checks (DESIGN.md §17):
GS-1 GRAD94: the GSD part tones are parsed and injected as initial
     program changes, unmapped; exactly one SysEx (the GM reset).
GS-2 GRAD94: in-track programs pass through unchanged, bank select
     (CC0/CC32) is never sent, notes flow promptly (setup skipped).
GS-3 a plain SMF played with gm_translate=True keeps its programs.
GS-4 the GSD part bend ranges are pre-sent as RPN bend sensitivity
     (GRAD94: +12 on melodic channels; HAPPY: mixed +12/+2), and the
     lane bend-range lookup agrees.
Run: .venv/bin/python tests/check_gs_map.py
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import mido  # noqa: E402

from rcm98 import format_rcp, format_smf, lane, model  # noqa: E402
from rcm98.player import Player  # noqa: E402

CORPUS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                      "corpus2")
GM_RESET = bytes([0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7])


class RecBackend:
    name = "recording"

    def __init__(self):
        self.msgs = []
        self.sysex = []

    def send(self, msg):
        self.msgs.append(msg)

    def send_sysex(self, data):
        self.sysex.append(bytes(data))

    def close(self):
        pass


def play(song, seconds=3.0):
    be = RecBackend()
    player = Player(song, be, gm_translate=True)
    player.play(0)
    time.sleep(seconds)
    player.stop()
    time.sleep(0.2)
    return be


def main():
    grad_p = os.path.join(CORPUS, "GRAD94.RCP")
    if not os.path.isfile(grad_p):
        print(f"[SKIP] external corpus not found: {CORPUS}")
        return 0
    # --- GS-1: GRAD94 GSD tone injection -------------------------------
    song = format_rcp.load_file(os.fsencode(grad_p))
    assert song.gsd_part_tones, "GSD part tones not parsed"
    assert song.gsd_part_tones[1] == 35 and song.gsd_part_tones[2] == 22
    assert song.gsd_part_tones[13] == 87 and song.gsd_part_tones[9] == 0
    be = play(song)
    assert be.sysex == [GM_RESET], \
        f"sysex: {[s[:6].hex() for s in be.sysex]}"
    progs = {(m.channel, m.program) for m in be.msgs
             if m.type == "program_change"}
    for ch, tone in song.gsd_part_tones.items():
        assert (ch, tone) in progs, f"ch{ch + 1} tone {tone} not injected"
    notes = [m for m in be.msgs if m.type == "note_on"]
    assert notes, "no notes within 3 s"
    print(f"GS-1 PASS (GRAD94: {len(progs)} programs incl. all 16 GSD "
          f"tones, notes in 3s={len(notes)})")

    # --- GS-2: GRAD94 pass-through + bank removal ----------------------
    banks = [m for m in be.msgs if m.type == "control_change"
             and m.control in (0, 32)]
    assert not banks, f"bank selects sent: {banks[:3]}"
    raw = {(ev[1], ev[2]) for _t, ev in model.expand_song(song).events
           if ev[0] == "program"}
    allowed = raw | set(song.gsd_part_tones.items())
    assert progs <= allowed, \
        f"programs altered: {sorted(progs - allowed)}"
    # in-track programs that occur in the first measures (raw-only
    # values, distinct from the channels' GSD tones)
    for want in ((4, 6), (13, 24)):
        assert want in progs, f"program {want} missing: {sorted(progs)}"
    print(f"GS-2 PASS (GRAD94: programs raw, no bank select)")

    # --- GS-3: plain SMF is not translated -----------------------------
    mid = os.path.expanduser(
        "~/workspace/smu-log/midi_out/9010/HEAVEN/heaven.mid")
    raw = set()
    for tr in mido.MidiFile(mid).tracks:
        ch = None
        for m in tr:
            if m.type == "program_change":
                raw.add((m.channel, m.program))
    song = format_smf.load_file(os.fsencode(mid))
    be = play(song, seconds=2.0)
    progs = {(m.channel, m.program) for m in be.msgs
             if m.type == "program_change"}
    assert progs and progs <= raw, \
        f"SMF programs altered: sent {sorted(progs)} vs raw {sorted(raw)}"
    print(f"GS-3 PASS (plain SMF: programs untouched {sorted(progs)})")

    # --- GS-4: GSD bend ranges pre-sent as RPN -------------------------
    def bend_sent(be, ch):
        seq = [(m.control, m.value) for m in be.msgs
               if m.type == "control_change" and m.channel == ch
               and m.control in (101, 100, 6)]
        for a, b, c in zip(seq, seq[1:], seq[2:]):
            if a == (101, 0) and b == (100, 0) and c[0] == 6:
                return c[1]
        return None

    song = format_rcp.load_file(os.fsencode(
        os.path.join(CORPUS, "GRAD94.RCP")))
    assert song.gsd_part_bends[0] == 12 and song.gsd_part_bends[15] == 12
    be = play(song, seconds=1.0)
    assert bend_sent(be, 0) == 12 and bend_sent(be, 5) == 12
    assert bend_sent(be, 9) is None  # drum channel gets no bend setup
    tr = next(t for t in song.tracks if t.midi_ch == 0)
    assert lane.track_bend_range(song, tr) == 12
    song = format_rcp.load_file(os.fsencode(
        os.path.join(CORPUS, "HAPPY.RCP")))
    assert song.gsd_part_bends[0] == 12 and song.gsd_part_bends[4] == 2
    be = play(song, seconds=1.0)
    assert bend_sent(be, 0) == 12 and bend_sent(be, 4) == 2
    print("GS-4 PASS (GSD bend ranges pre-sent: GRAD94 +12, "
          "HAPPY +12/+2 per part)")
    print("GS-MAP CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

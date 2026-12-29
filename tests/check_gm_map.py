#!/usr/bin/env python3
"""GM-translation check: HEAVEN (MT-32 song via CM6) played with
gm_translate=True into a recording backend must show:
  - exactly one SysEx: the GM reset (no MT-32 dump)
  - program changes mapped through MT32_TO_GM (ch10: 13 -> 19)
  - CC10 (pan) inverted (ch10: 90 -> 37)
  - notes flowing within a few seconds (setup measure skipped)
Run: .venv/bin/python tests/check_gm_map.py
"""

import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from rcm98 import format_rcp  # noqa: E402
from rcm98.player import Player  # noqa: E402

TARGET = os.path.expanduser(
    sys.argv[1] if len(sys.argv) > 1
    else "~/workspace/smu-log/ish_contents/9010/HEAVEN/heaven.rcp")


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


def main():
    if not os.path.isfile(TARGET):
        print(f"[SKIP] external corpus file not found: {TARGET}")
        return 0
    song = format_rcp.load_file(os.fsencode(TARGET))
    be = RecBackend()
    player = Player(song, be, gm_translate=True)
    player.play(0)
    time.sleep(3.0)
    player.stop()
    time.sleep(0.2)

    assert len(be.sysex) == 1 and be.sysex[0] == \
        bytes([0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7]), \
        f"sysex: {[s[:6].hex() for s in be.sysex]}"
    progs = {(m.channel, m.program) for m in be.msgs
             if m.type == "program_change"}
    assert (10, 19) in progs, f"programs: {sorted(progs)}"
    pans = {(m.channel, m.value) for m in be.msgs
            if m.type == "control_change" and m.control == 10}
    assert (10, 37) in pans, f"pans: {sorted(pans)}"
    notes = [m for m in be.msgs if m.type == "note_on"]
    assert notes, "no notes within 3 s"
    print(f"GM-MAP CHECK: PASS (programs={sorted(progs)}, "
          f"notes in 3s={len(notes)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

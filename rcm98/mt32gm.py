"""MT-32 -> GM translation for approximate playback on GM synths.

Used when a song targets the Roland MT-32 / CM-64 (its control file
sends MT-32 SysEx) but the output is a General MIDI synth such as
FluidSynth: the MT-32 timbre SysEx is meaningless there and the
program numbers follow the MT-32 preset layout, so program changes
are remapped to the closest GM instruments.

MT32_TO_GM is the de-facto standard table, taken from ScummVM's
MidiDriver::_mt32ToGm (audio/mididrv.cpp, GPL).  Values are 0-based
GM program numbers.

Known limits: songs whose control file loads custom RAM timbres
(the usual CM6 workflow) select those timbres by program number;
what they sound like cannot be known from the number alone, so the
mapping is only an approximation for those parts.  MT-32 pan is
reversed with respect to GM, so CC10 values are inverted as well
(the same treatment ScummVM's MT32GM driver applies).
"""

# MT-32 preset number (0-127) -> GM program number (0-127)
MT32_TO_GM = [
    0, 1, 0, 2, 4, 4, 5, 3, 16, 17, 18, 16, 16, 19, 20, 21,
    6, 6, 6, 7, 7, 7, 8, 112, 62, 62, 63, 63, 38, 38, 39, 39,
    88, 95, 52, 98, 97, 99, 14, 54, 102, 96, 53, 102, 81, 100, 14, 80,
    48, 48, 49, 45, 41, 40, 42, 42, 43, 46, 45, 24, 25, 28, 27, 104,
    32, 32, 34, 33, 36, 37, 35, 35, 79, 73, 72, 72, 74, 75, 64, 65,
    66, 67, 71, 71, 68, 69, 70, 22, 56, 59, 57, 57, 60, 60, 58, 61,
    61, 11, 11, 98, 14, 9, 14, 13, 12, 107, 107, 77, 78, 78, 76, 76,
    47, 117, 127, 118, 118, 116, 115, 119, 115, 112, 55, 124, 123, 0, 14, 117,
]

# GM reset: F0 7E 7F 09 01 F7
GM_RESET = bytes([0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7])

DRUM_CHANNEL = 9  # 0-based; MT-32 rhythm part and GM drums share ch 10


def is_mt32_sysex(data) -> bool:
    """True for Roland MT-32 SysEx (F0 41 10 16 ...)."""
    b = bytes(data)
    return len(b) >= 4 and b[0] == 0xF0 and b[1] == 0x41 and b[2] == 0x10 \
        and b[3] == 0x16


def is_gs_sysex(data) -> bool:
    """True for Roland GS SysEx (F0 41 10 42 ...)."""
    b = bytes(data)
    return len(b) >= 4 and b[0] == 0xF0 and b[1] == 0x41 and b[2] == 0x10 \
        and b[3] == 0x42


def song_kind(song) -> str:
    """Classify a song for playback translation: 'mt32' when it
    carries an MT-32 control file (CM6), 'gs' when it carries GS data
    (a GSD file or GS SysEx), else 'plain'.  CM6 wins over GSD: a
    song shipping both (e.g. VENUS-CM) is the MT-32 arrangement."""
    if song.ctrl_sysex.get("CM6"):
        return "mt32"
    if song.ctrl_sysex.get("GSD") or song.ctrl_sysex.get("GSD2"):
        return "gs"
    for sysexs in song.ctrl_sysex.values():
        if any(is_gs_sysex(sx) for sx in sysexs):
            return "gs"
    return "plain"


def map_program(ch: int, prog: int) -> int:
    if ch == DRUM_CHANNEL:
        return prog
    return MT32_TO_GM[prog & 0x7F]


def map_control(ch: int, ctrl: int, val: int) -> int:
    # MT-32 pan (CC10) runs opposite to GM.
    if ctrl == 10:
        return 127 - val
    return val


def extract_bend_ranges(sysex_list) -> list:
    """Bender ranges stored in MT-32 patch-bank writes (address 05 xx).

    A patch record is 8 bytes: [timbre group, timbre number, key shift,
    fine tune, bender range, assign mode, reverb switch, dummy].  The
    patch bank holds 128 records; CM-32/CM-64 control files from
    Recomposer carry the full bank.  Returns the sorted distinct
    bender-range values (semitones), [] when no patch bank is present.
    """
    vals = set()
    for data in sysex_list:
        b = bytes(data)
        if (len(b) >= 8 and is_mt32_sysex(b)
                and b[4] == 0x12 and b[5] == 0x05):
            payload = b[8:-2]
            for off in range(0, len(payload) - 7, 8):
                vals.add(payload[off + 4])
    return sorted(vals)


def song_bend_range(song) -> int:
    """The pitch-bend range (semitones) an MT-32 song assumes.

    Taken from the control file's patch bank when present (the most
    common value wins); the MT-32 factory default is 12.
    """
    ranges = extract_bend_ranges(song.ctrl_sysex.get("CM6", []))
    if not ranges:
        return 12
    if len(ranges) == 1:
        return ranges[0]
    counts = {}
    for data in song.ctrl_sysex.get("CM6", []):
        b = bytes(data)
        if (len(b) >= 8 and is_mt32_sysex(b)
                and b[4] == 0x12 and b[5] == 0x05):
            payload = b[8:-2]
            for off in range(0, len(payload) - 7, 8):
                v = payload[off + 4]
                counts[v] = counts.get(v, 0) + 1
    return max(counts, key=counts.get)


def bend_sensitivity_events(ch: int, semitones: int) -> list:
    """RPN pitch-bend sensitivity sequence for one channel, as
    ('control', ch, cc, value) event tuples for the player."""
    return [("control", ch, 101, 0), ("control", ch, 100, 0),
            ("control", ch, 6, semitones), ("control", ch, 38, 0),
            ("control", ch, 101, 127), ("control", ch, 100, 127)]


def is_synth_reset_sysex(data) -> bool:
    """True for GM Reset, Roland GS Reset, or Yamaha XG System On."""
    b = bytes(data)
    if b == GM_RESET:
        return True
    # Roland GS Reset: F0 41 10 42 12 40 00 7F 00 ...
    if (len(b) >= 9 and is_gs_sysex(b) and b[4] == 0x12
            and b[5] == 0x40 and b[6] == 0x00 and b[7] == 0x7F):
        return True
    # Yamaha XG System On: F0 43 10 4C 00 00 7E 00 F7
    if (len(b) >= 8 and b[0] == 0xF0 and b[1] == 0x43
            and b[3] == 0x4C and b[4:7] == b"\x00\x00\x7E"):
        return True
    return False


def parse_gs_bend_sysex(data):
    """Parse a Roland GS Part BEND Pitch Control SysEx
    (F0 41 10 42 12 40 2x 10 <64+semis> <cs> F7).
    Returns (channel, semitones) or None."""
    b = bytes(data)
    if (len(b) >= 10 and is_gs_sysex(b) and b[4] == 0x12
            and b[5] == 0x40 and (b[6] & 0xF0) == 0x20 and b[7] == 0x10):
        part = b[6] & 0x0F
        ch = 9 if part == 0 else (part - 1 if part < 10 else part)
        semis = max(0, min(24, b[8] - 64))
        return ch, semis
    return None


def extract_gs_sysex_bends(exp) -> dict:
    """Extract per-channel pitch bend ranges from in-track GS SysEx
    (40 2x 10 <64+semis>).  Returns {ch: semis}."""
    bends = {}
    for _t, ev in exp.events:
        if ev[0] != "sysex":
            continue
        parsed = parse_gs_bend_sysex(ev[1])
        if parsed is not None:
            ch, semis = parsed
            if 1 <= semis <= 24:
                bends[ch] = semis
    return bends


def default_bend_range(song) -> int:
    """Fallback pitch-bend range when no RPN or GSD bend is present:
    CM6 patch bank value if loaded, else 12 for RCP/G36 (RCM98 convention,
    including songs with a missing CM6 file), else 2 for plain SMFs."""
    if song.ctrl_sysex.get("CM6"):
        return song_bend_range(song)
    if song.ctrl_names.get("CM6") or getattr(song, "source_format", "") in ("rcp", "g36"):
        return 12
    return 2

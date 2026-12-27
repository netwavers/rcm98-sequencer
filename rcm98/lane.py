"""Controller lane model (Phase 4): per-measure series extraction
for the graphical lane (VEL / PITCH / CC) plus list annotations
(CC names, RPN sequence labels, bend range).

The lane draws the SHAPE of performance data that the numeric list
cannot show: expression curves, pitch bends, volume rides.  CC and
PITCH values are step functions -- a value holds until the next
event -- carried into the measure from earlier measures of the
same track.
"""

from . import model
from . import mt32gm

CC_NAMES = {
    0: "BANK MSB", 1: "MODULATION", 5: "PORTA TIME", 6: "DATA ENTRY",
    7: "VOLUME", 10: "PAN", 11: "EXPRESSION", 32: "BANK LSB",
    38: "DATA LSB", 64: "SUSTAIN", 65: "PORTA SW", 71: "RESONANCE",
    72: "RELEASE", 73: "ATTACK", 74: "CUTOFF", 91: "REVERB",
    93: "CHORUS", 94: "DELAY/FX", 98: "NRPN LSB", 99: "NRPN MSB",
    100: "RPN LSB", 101: "RPN MSB", 120: "ALL SND OFF",
    121: "RESET CC", 123: "ALL NOTE OFF",
}

# Lane parameters in cycle order: (kind, cc number or None).
LANE_PARAMS = [("vel", None), ("pitch", None), ("cc", 11), ("cc", 7),
               ("cc", 10), ("cc", 1)]


def cc_name(num):
    return CC_NAMES.get(num)


def params_in_track(track):
    """Lane parameters present in the track, in cycle order."""
    has_vel = has_pitch = False
    ccs = set()
    for measure in track.measures:
        for ev in measure:
            if ev[0] < 0x80:
                if ev[2] > 0 and ev[3] > 0:
                    has_vel = True
            elif ev[0] == model.PITCH:
                has_pitch = True
            elif ev[0] == model.CONTROL:
                ccs.add(ev[2])
    out = []
    for kind, num in LANE_PARAMS:
        if kind == "vel" and has_vel:
            out.append((kind, num))
        elif kind == "pitch" and has_pitch:
            out.append((kind, num))
        elif kind == "cc" and num in ccs:
            out.append((kind, num))
    return out


def param_label(param, bend_range=2):
    kind, num = param
    if kind == "vel":
        return "VEL"
    if kind == "pitch":
        return f"PITCH ±{bend_range}"
    return CC_NAMES.get(num, f"CC{num}")


def _rpn_bend_range(track):
    """Scan the track for an RPN (0,0) data entry: the pitch bend
    sensitivity in semitones, or None.  Selecting an NRPN (CC99/98)
    or RPN NULL (127,127) deselects the RPN, so a later data entry
    is not misattributed to the bend range."""
    msb = lsb = None
    result = None
    for ev in track.extracted_events:
        if ev[0] != model.CONTROL:
            continue
        num, val = ev[2], ev[3]
        if num == 101:
            msb = val
        elif num == 100:
            lsb = val
        elif num in (99, 98):
            msb = lsb = None
        elif num == 6 and msb == 0 and lsb == 0:
            result = val
        if msb == 127 and lsb == 127:
            msb = lsb = None
    return result


def track_bend_range(song, track, override=None):
    """Pitch bend range (semitones) for a track: explicit manual override
    wins; else an RPN pitch bend sensitivity set inside the track; else
    the GSD part patch value (GS songs); else the song's CM6 / RCM98
    default (12 for RCP/G36, 2 for plain SMF)."""
    if override is not None:
        return override
    rng = _rpn_bend_range(track)
    if rng:
        return rng
    if song.gsd_part_bends and 0 <= track.midi_ch <= 15:
        return song.gsd_part_bends[track.midi_ch]
    return mt32gm.default_bend_range(song)


def bend_semitones(raw14, bend_range):
    """Semitone offset of a 14-bit bend value (centered on 0)."""
    return raw14 / 8192.0 * bend_range


def rpn_labels(measure):
    """{event_index: label} for RPN/NRPN sequences in one measure.

    The label goes on the CC101/CC99 event that opens the sequence,
    when the matching LSB and data-entry events complete it within
    the measure.
    """
    labels = {}

    def cc_at(j):
        if j < len(measure) and measure[j][0] == model.CONTROL:
            return measure[j][2], measure[j][3]
        return None

    i = 0
    while i < len(measure):
        ev = measure[i]
        if ev[0] == model.CONTROL and ev[2] in (101, 99):
            is_rpn = ev[2] == 101
            lo = cc_at(i + 1)
            if lo and lo[0] == (100 if is_rpn else 98):
                data = cc_at(i + 2)
                if data and data[0] == 6:
                    hi, lo_v, val = ev[3], lo[1], data[1]
                    if is_rpn:
                        name = {(0, 0): "BEND RANGE",
                                (0, 1): "FINE TUNE",
                                (0, 2): "COARSE TUNE"}.get((hi, lo_v))
                        labels[i] = (f"RPN {name} {val}" if name
                                     else f"RPN {hi}:{lo_v} = {val}")
                    else:
                        labels[i] = f"NRPN {hi}:{lo_v} = {val}"
                    i += 2
        i += 1
    return labels


def _param_value(ev, kind, num):
    if kind == "vel":
        if ev[0] < 0x80 and ev[2] > 0 and ev[3] > 0:
            return ev[3] / 127.0
        return None
    if kind == "pitch":
        if ev[0] == model.PITCH:
            return ((ev[2] | (ev[3] << 7)) - 8192) / 8192.0
        return None
    if ev[0] == model.CONTROL and ev[2] == num:
        return ev[3] / 127.0
    return None


def series(song, track, mi, param, mticks, width):
    """Per-column values of one lane parameter over measure mi.

    Returns a list of `width` entries: floats in 0..1 for VEL/CC
    (None before the first event when nothing is carried in), or
    -1..1 for PITCH (0 = center).  CC/PITCH values are carried in
    from earlier measures (step function); VEL shows the strongest
    note starting in each column.
    """
    kind, num = param
    measure = track.measures[mi]
    carry = None
    if kind in ("cc", "pitch"):
        for prev in track.measures[:mi]:
            for ev in prev:
                v = _param_value(ev, kind, num)
                if v is not None:
                    carry = v
    events = []
    pos = 0
    for ev in measure:
        v = _param_value(ev, kind, num)
        if v is not None:
            events.append((pos, v))
        pos += model.effective_st(ev)
    out = [None] * width
    if kind == "vel":
        for p, v in events:
            c = min(width - 1, p * width // max(1, mticks))
            out[c] = v if out[c] is None else max(out[c], v)
        return out
    cur = carry
    ei = 0
    for c in range(width):
        tick = c * mticks // max(1, width)
        while ei < len(events) and events[ei][0] <= tick:
            cur = events[ei][1]
            ei += 1
        out[c] = cur
    return out

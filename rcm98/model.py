"""Internal model for the RCM98-style sequencer.

The canonical representation is the RCP event stream itself (DESIGN.md §5):
each track is a list of measures, each measure a list of events.  An event is
a tuple of ints in the "extracted" form produced by :func:`extract_events`:

* note events:      ``(note_no, st, gt, vel)`` with ``note_no < 0x80``
* command events:   ``(cmd, st, param1, param2)``
* long events (Comment / TrExcl / ExtCmd concatenated with 0xF7 events):
  variable-length tuples ``(cmd, st_or_data, ...)``

``st`` is the step time (ticks, in the song time base) that elapses *after*
the event; the event itself sounds at the accumulated position before its
``st`` is added.  Events with ``cmd >= 0xF5`` (MusicKey, Comment) and the
measure/track terminators carry no step time during conversion, mirroring
rcm2smf's ``convertRcmToSeq``.

The expansion logic in this module is a faithful port of the semantics of
shingo45endo's rcm2smf (MIT) ``rcm_converter.js`` so that note counts and
total tick counts agree with the SMF files it produces (DESIGN.md §9).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# RCP event command codes (EVENT_RCP in rcm_converter.js)
# ---------------------------------------------------------------------------
USR_EXC0 = 0x90
USR_EXC1 = 0x91
USR_EXC2 = 0x92
USR_EXC3 = 0x93
USR_EXC4 = 0x94
USR_EXC5 = 0x95
USR_EXC6 = 0x96
USR_EXC7 = 0x97
TR_EXCL = 0x98
EXT_CMD = 0x99
DX7FUNC = 0xC0
DX_PARA = 0xC1
DX_PERF = 0xC2
TX_FUNC = 0xC3
FB_01_P = 0xC5
FB_01_S = 0xC6
TX81Z_V = 0xC7
TX81Z_A = 0xC8
TX81Z_P = 0xC9
TX81Z_S = 0xCA
TX81Z_E = 0xCB
DX7_2_R = 0xCC
DX7_2_A = 0xCD
DX7_2_P = 0xCE
TX802_P = 0xCF
YAM_BASE = 0xD0
YAM_PARA = 0xD1
YAM_DEV = 0xD2
XG_PARA = 0xD3
MKS_7 = 0xDC
ROL_BASE = 0xDD
ROL_PARA = 0xDE
ROL_DEV = 0xDF
BANK_PRG_L = 0xE1
BANK_PRG = 0xE2
KEY_SCAN = 0xE5
MIDI_CH = 0xE6
TEMPO = 0xE7
AFTER_C = 0xEA
CONTROL = 0xEB
PROGRAM = 0xEC
AFTER_K = 0xED
PITCH = 0xEE
MUSIC_KEY = 0xF5
COMMENT = 0xF6
SECOND_EVT = 0xF7
LOOP_END = 0xF8
LOOP_START = 0xF9
SAME_MEAS = 0xFC
MEAS_END = 0xFD
TRACK_END = 0xFE

EVENT_NAMES = {
    TR_EXCL: "TrExcl", EXT_CMD: "ExtCmd",
    DX7FUNC: "DX7FUNC", DX_PARA: "DX_PARA", DX_PERF: "DX_PERF",
    TX_FUNC: "TX_FUNC", FB_01_P: "FB-01 P", FB_01_S: "FB-01 S",
    TX81Z_V: "TX81Z V", TX81Z_A: "TX81Z A", TX81Z_P: "TX81Z P",
    TX81Z_S: "TX81Z S", TX81Z_E: "TX81Z E", DX7_2_R: "DX7-2 R",
    DX7_2_A: "DX7-2 A", DX7_2_P: "DX7-2 P", TX802_P: "TX802 P",
    YAM_BASE: "YamBase", YAM_PARA: "YamPara", YAM_DEV: "YamDev",
    XG_PARA: "XGPara", MKS_7: "MKS-7", ROL_BASE: "RolBase",
    ROL_PARA: "RolPara", ROL_DEV: "RolDev",
    BANK_PRG_L: "BankPrgL", BANK_PRG: "BankPrg", KEY_SCAN: "KeyScan",
    MIDI_CH: "MIDI CH", TEMPO: "TEMPO", AFTER_C: "AFTER C",
    CONTROL: "CONTROL", PROGRAM: "PROGRAM", AFTER_K: "AFTER K",
    PITCH: "PITCH", MUSIC_KEY: "MusicKey", COMMENT: "Comment",
    LOOP_END: "LoopEnd", LOOP_START: "LoopStart",
    SAME_MEAS: "SameMeas", MEAS_END: "MeasEnd", TRACK_END: "TrackEnd",
}
for _i in range(8):
    EVENT_NAMES[USR_EXC0 + _i] = f"UsrExc{_i}"

NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def note_name(note_no: int) -> str:
    """MIDI note number -> 'C4' style name (C4 = 60)."""
    return f"{NOTE_NAMES[note_no % 12]}{note_no // 12 - 1}"


def key_name(key_byte: int) -> str:
    """RCP key byte -> key signature name (same encoding as rcm2smf)."""
    tmp = key_byte & 0x0F
    sf = tmp if tmp < 8 else 8 - tmp
    minor = (key_byte & 0x10) != 0
    major = {0: "C", 1: "G", 2: "D", 3: "A", 4: "E", 5: "B", 6: "F#", 7: "C#",
             -1: "F", -2: "Bb", -3: "Eb", -4: "Ab", -5: "Db", -6: "Gb", -7: "Cb"}
    minors = {0: "Am", 1: "Em", 2: "Bm", 3: "F#m", 4: "C#m", 5: "G#m", 6: "D#m",
              7: "A#m", -1: "Dm", -2: "Gm", -3: "Cm", -4: "Fm", -5: "Bbm",
              -6: "Ebm", -7: "Abm"}
    return (minors if minor else major).get(sf, "C")


_KEY_NAME_TO_BYTE = {}
for _kb in list(range(0, 16)) + list(range(16, 32)):
    _kn = key_name(_kb)
    _KEY_NAME_TO_BYTE.setdefault(_kn.lower(), _kb)


def parse_key_name(text: str) -> int:
    """Parse a key signature name (e.g. 'C', 'F#m', 'Bb') into an RCP key byte."""
    s = text.strip().lower()
    if s in _KEY_NAME_TO_BYTE:
        return _KEY_NAME_TO_BYTE[s]
    raise ValueError(f"unknown key signature: {text!r}")


def nominal_measure_ticks(song: Song) -> int:
    """Nominal measure length in ticks from time_base and time signature."""
    return max(1, song.beat_n * song.time_base * 4 // max(1, song.beat_d))


def new_song(title: str = "UNTITLED", tracks: int = 18, time_base: int = 48,
             tempo: int = 120, beat_n: int = 4, beat_d: int = 4,
             key: int = 0) -> Song:
    """Create a blank Song ready for step entry (Phase 5a)."""
    song = Song(
        title=title.encode("cp932", errors="replace")[:64],
        memo_lines=[b"" for _ in range(12)],
        time_base=time_base,
        tempo=tempo,
        beat_n=beat_n,
        beat_d=beat_d,
        key=key,
        play_bias=0,
        user_sysex=[(b"", b"") for _ in range(8)],
        rhythm_assigns=[{"name": b"", "note_no": 0, "gate_time": 0}
                        for _ in range(32)],
    )
    for i in range(tracks):
        t = Track(
            track_no=i,
            midi_ch=i if i < 16 else -1,
            memo=b"Drums" if i == 9 else b"",
            measures=[[]],
        )
        rebuild_extracted(t)
        song.tracks.append(t)
    return song


class RcmError(Exception):
    """Raised when a file cannot be parsed (message is user-displayable)."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class Track:
    track_no: int = 0
    track_type: int = 0
    midi_ch: int = -1            # -1 = OFF; may exceed 15 (port encoded)
    key_shift: int = 0           # raw byte from the track header
    st_shift: int = 0            # ST+ (signed, -99..+99 typical)
    mode: int = 0                # bit0 set = muted
    solo: bool = False           # Phase 6: solo flag (UI/playback)
    memo: bytes = b""
    size_bytes: int = 0          # raw block size in the source file
    raw_events: list = field(default_factory=list)        # native records
    extracted_events: list = field(default_factory=list)  # after extraction
    measures: list = field(default_factory=list)          # split extracted

    @property
    def ch_no(self) -> int:
        return (self.midi_ch % 16) if self.midi_ch >= 0 else -1

    @property
    def port_no(self) -> int:
        return (self.midi_ch // 16) if self.midi_ch >= 0 else 0

    @property
    def muted(self) -> bool:
        return (self.mode & 0x01) != 0

    def memo_text(self) -> str:
        return self.memo.decode("cp932", errors="replace").strip()

    def measure_count(self) -> int:
        return len(self.measures)


@dataclass
class AudioClip:
    path: str = ""                     # relative (to sidecar) or absolute path
    start_meas: int = 0                # 0-based start measure
    start_tick: int = 0                # tick offset within start_meas (>= 0)
    offset_ms: float = 0.0             # fine alignment (ms; negative trims head)
    trim_in_sec: float = 0.0           # source start trim (sec >= 0)
    trim_out_sec: float | None = None  # source end trim (sec; None = EOF)
    fade_in_sec: float = 0.0           # fade-in duration (sec >= 0)
    fade_out_sec: float = 0.0          # fade-out duration (sec >= 0)
    gain_db: float = 0.0               # clip gain (-60..+12 dB)


@dataclass
class AudioTrack:
    name: str = ""
    muted: bool = False
    solo: bool = False
    gain_db: float = 0.0               # track gain (-60..+12 dB)
    pan: float = 0.0                   # -1.0 (L) .. 0.0 (C) .. +1.0 (R)
    clips: list[AudioClip] = field(default_factory=list)


def _clone_audio_track(at: AudioTrack) -> AudioTrack:
    return AudioTrack(
        name=at.name,
        muted=bool(at.muted),
        solo=bool(at.solo),
        gain_db=float(at.gain_db),
        pan=float(at.pan),
        clips=[
            AudioClip(
                path=c.path,
                start_meas=int(c.start_meas),
                start_tick=int(c.start_tick),
                offset_ms=float(c.offset_ms),
                trim_in_sec=float(c.trim_in_sec),
                trim_out_sec=None if c.trim_out_sec is None else float(c.trim_out_sec),
                fade_in_sec=float(c.fade_in_sec),
                fade_out_sec=float(c.fade_out_sec),
                gain_db=float(c.gain_db),
            )
            for c in at.clips
        ],
    )


@dataclass
class Song:
    title: bytes = b""
    memo_lines: list = field(default_factory=list)
    time_base: int = 48
    tempo: int = 120             # BPM
    beat_n: int = 4
    beat_d: int = 4
    key: int = 0
    play_bias: int = 0
    is_f: bool = False           # RCP F-series (36 tracks / signed ST+)
    is_g: bool = False           # G36 format
    tracks: list = field(default_factory=list)
    user_sysex: list = field(default_factory=list)   # [(memo bytes, data bytes)] x8
    rhythm_assigns: list = field(default_factory=list)
    ctrl_names: dict = field(default_factory=dict)   # kind -> raw filename bytes
    ctrl_sysex: dict = field(default_factory=dict)   # kind -> [sysex bytes]
    gsd_part_tones: dict = field(default_factory=dict)
    # GSD part tones {channel: tone number}: the instruments a GS song
    # keeps in its GSD file instead of in-track program changes.
    gsd_part_bends: dict = field(default_factory=dict)
    # GSD part bend ranges {channel: semitones}: the BEND block of
    # each GSD part patch (file offset 0x42 in the part block, stored
    # as 64 + semitones).  GS songs carry no RPN bend range, so this
    # is the only source of their intended bend width.
    smf_tempo_events: list = field(default_factory=list)  # for SMF imports
    audio_tracks: list[AudioTrack] = field(default_factory=list)
    audio_offset_ms: float = 0.0     # global audio alignment offset (e.g. Suno stems)
    audio_latency_ms: float = 0.0    # realtime playback latency compensation (Phase A2)
    warnings: list = field(default_factory=list)
    source_path: str = ""
    source_format: str = "rcp"   # "rcp" | "g36" | "smf"

    def title_text(self) -> str:
        return self.title.decode("cp932", errors="replace").strip()

    def max_measures(self) -> int:
        return max((t.measure_count() for t in self.tracks), default=0)


def any_solo(song: Song) -> bool:
    """Return True when any MIDI track or AudioTrack is soloed."""
    return (any(t.solo for t in song.tracks)
            or any(a.solo for a in song.audio_tracks))


def track_audible(song: Song, tidx: int) -> bool:
    """Return True if MIDI track `tidx` should be heard under MUTE/SOLO."""
    if tidx < 0 or tidx >= len(song.tracks):
        return False
    t = song.tracks[tidx]
    if t.muted:
        return False
    if any_solo(song) and not t.solo:
        return False
    return True


def audio_track_audible(song: Song, aidx: int) -> bool:
    """Return True if AudioTrack `aidx` should be heard under MUTE/SOLO."""
    if aidx < 0 or aidx >= len(song.audio_tracks):
        return False
    a = song.audio_tracks[aidx]
    if a.muted:
        return False
    if any_solo(song) and not a.solo:
        return False
    return True


# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------
def effective_st(event) -> int:
    """Step time an event consumes during conversion (rcm2smf rules)."""
    cmd = event[0]
    if cmd in (MEAS_END, TRACK_END, MUSIC_KEY, COMMENT,
               SAME_MEAS, LOOP_START, LOOP_END):
        return 0
    if cmd >= 0xF0:
        # Unknown >= 0xF0 events have no step time; known ones keep theirs.
        if cmd in EVENT_NAMES:
            return event[1] if len(event) > 1 else 0
        return 0
    return event[1] if len(event) > 1 else 0


def measure_ticks(measure) -> int:
    """Total step time of one measure (guessStMeasures rule: cmd < 0xF5)."""
    return sum(e[1] for e in measure if e[0] < 0xF5 and len(e) > 1)


def split_measures(extracted_events) -> list:
    """Split an extracted event list into measures (terminators removed)."""
    measures = []
    current = []
    for event in extracted_events:
        if event[0] in (MEAS_END, TRACK_END):
            measures.append(current)
            current = []
            if event[0] == TRACK_END:
                break
        else:
            current.append(event)
    if current:
        measures.append(current)
    return measures


# ---------------------------------------------------------------------------
# Edit API (Phase 2)
#
# Editing operates on track.measures (extracted event tuples, terminators
# removed).  After any edit the caller must rebuild track.extracted_events
# with rebuild_extracted() so expansion (playback / export) sees the change.
# ---------------------------------------------------------------------------
def field_limit(song: Song) -> int:
    """Largest ST/GT value an event field can hold in this song's format."""
    return 0xFFFF if song.is_g else 0xFF


def _clamp(value, lo, hi) -> int:
    return max(lo, min(hi, int(value)))


def event_fields(event) -> list:
    """Editable fields of an event, in display (column) order.

    Fields are drawn from {"note", "st", "gt", "vel"}; the meaning of
    "gt"/"vel" depends on the event kind (see set_event_field).  Events
    whose payload carries no step time (MusicKey / Comment) have none.
    """
    cmd = event[0]
    if cmd < 0x80:
        return ["note", "st", "gt", "vel"]
    if cmd in (PROGRAM, PITCH, MIDI_CH, AFTER_C):
        return ["st", "gt"]
    if cmd in (CONTROL, TEMPO, BANK_PRG, BANK_PRG_L, AFTER_K):
        return ["st", "gt", "vel"]
    if cmd in (MUSIC_KEY, COMMENT, LOOP_START):
        return []
    if cmd == SAME_MEAS:
        return ["st"]  # target measure index (0-based)
    if cmd == LOOP_END:
        return ["st"]  # loop count (0 = infinite)
    return ["st"]


def set_event_field(song: Song, track: Track, mi: int, ei: int,
                    field: str, value: int):
    """Set one field of track.measures[mi][ei], clamped to its range.

    Field meanings by event kind:
      note (cmd < 0x80): "note" 0..127, "vel" 0..127,
                         "st"/"gt" 0..field_limit(song)
      PROGRAM:           "gt" is the program number 0..127, plus "st"
      CONTROL:           "gt" is the CC number 0..127, "vel" its value
                         0..127, plus "st"
      PITCH:             "gt" is the full 14-bit bend value 0..16383
                         (stored split as gt=low 7 bits, vel=high 7 bits),
                         plus "st"
      TEMPO:             "gt" is relative multiplier 1..255 (64 = 1.0x),
                         "vel" is graduation 0..255, plus "st"
      BANK_PRG(_L):      "gt" is program 0..127, "vel" is bank 0..127, plus "st"
      MIDI_CH:           "gt" is channel 0..32 (0=OFF, 1..16=CH1..16), plus "st"
      AFTER_C:           "gt" is pressure 0..127, plus "st"
      AFTER_K:           "gt" is note 0..127, "vel" is pressure 0..127, plus "st"
      everything else:   "st" only

    Returns the new event tuple.  Raises ValueError when the field does
    not apply to the event.
    """
    measure = track.measures[mi]
    ev = tuple(measure[ei])
    if field not in event_fields(ev):
        raise ValueError(f"field {field!r} is not editable for event {ev!r}")
    limit = field_limit(song)
    cmd = ev[0]
    if cmd < 0x80:
        note, st, gt, vel = (ev + (0, 0, 0, 0))[:4]
        if field == "note":
            note = _clamp(value, 0, 127)
        elif field == "st":
            st = _clamp(value, 0, limit)
        elif field == "gt":
            gt = _clamp(value, 0, limit)
        else:  # vel
            vel = _clamp(value, 0, 127)
        new = (note, st, gt, vel)
    elif cmd == PITCH and field == "gt":
        v = _clamp(value, 0, 16383)
        new = (cmd, ev[1], v & 0x7F, (v >> 7) & 0x7F)
    else:
        idx = {"st": 1, "gt": 2, "vel": 3}[field]
        lo = 0
        if field == "st":
            hi = limit
        elif cmd == TEMPO:
            lo = 1 if field == "gt" else 0
            hi = 255
        elif cmd == MIDI_CH and field == "gt":
            hi = 32
        else:
            hi = 127
        parts = list(ev)
        while len(parts) <= idx:
            parts.append(0)
        parts[idx] = _clamp(value, lo, hi)
        new = tuple(parts)
    measure[ei] = new
    return new


# ---------------------------------------------------------------------------
# Phase 5 Edit API: special events, measure operations, range ops, undo/redo
# ---------------------------------------------------------------------------
SPECIAL_EVENT_SPECS = [
    ("p", "PROGRAM",    (PROGRAM, 0, 0, 0)),
    ("c", "CONTROL",    (CONTROL, 0, 11, 100)),
    ("b", "PITCH",      (PITCH, 0, 0, 64)),
    ("t", "TEMPO",      (TEMPO, 0, 64, 0)),
    ("k", "BANK_PRG",   (BANK_PRG, 0, 0, 0)),
    ("l", "BANK_PRG_L", (BANK_PRG_L, 0, 0, 0)),
    ("m", "MIDI_CH",    (MIDI_CH, 0, 1, 0)),
    ("a", "AFTER_C",    (AFTER_C, 0, 0, 0)),
    ("K", "AFTER_K",    (AFTER_K, 0, 60, 0)),
    ("M", "MUSIC_KEY",  (MUSIC_KEY, 0, 0, 0)),
    ("/", "COMMENT",    (COMMENT, 0x20, 0x20)),
    ("[", "LoopStart",  (LOOP_START, 0, 0, 0)),
    ("]", "LoopEnd",    (LOOP_END, 2, 0, 0)),
]


def insert_event_after(track: Track, mi: int, ei: int, event: tuple) -> int:
    """Insert an arbitrary event tuple after ei in track.measures[mi]."""
    measure = track.measures[mi]
    at = 0 if (not measure or ei < 0) else min(ei + 1, len(measure))
    measure.insert(at, tuple(event))
    return at


def insert_measure(track: Track, mi: int, before: bool = False) -> int:
    """Insert a blank measure before or after mi. Returns the new index."""
    if not track.measures:
        track.measures.append([])
        return 0
    mi = _clamp(mi, 0, len(track.measures) - 1)
    at = mi if before else mi + 1
    track.measures.insert(at, [])
    return at


def delete_measure(track: Track, mi: int) -> int:
    """Delete measure mi; keeps at least one (empty) measure."""
    if not track.measures:
        track.measures.append([])
        return 0
    mi = _clamp(mi, 0, len(track.measures) - 1)
    if len(track.measures) <= 1:
        track.measures[0] = []
        return 0
    del track.measures[mi]
    return min(mi, len(track.measures) - 1)


def clear_measure(track: Track, mi: int):
    """Remove all events from measure mi."""
    if 0 <= mi < len(track.measures):
        track.measures[mi] = []


def copy_measure(track: Track, mi: int) -> list:
    """Return a shallow copy of the event list of measure mi."""
    if 0 <= mi < len(track.measures):
        return list(track.measures[mi])
    return []


def paste_measure(track: Track, mi: int, events: list):
    """Replace measure mi's events with a copy of `events`."""
    if 0 <= mi < len(track.measures):
        track.measures[mi] = [tuple(ev) for ev in events]


def copy_range(track: Track, mi: int, start: int, end: int) -> list:
    """Copy events in inclusive range [min(start,end)..max(start,end)]."""
    measure = track.measures[mi]
    if not measure:
        return []
    lo, hi = sorted((_clamp(start, 0, len(measure) - 1),
                     _clamp(end, 0, len(measure) - 1)))
    return [tuple(ev) for ev in measure[lo:hi + 1]]


def delete_range(song: Song, track: Track, mi: int, start: int,
                 end: int) -> int:
    """Delete events in inclusive range [lo..hi] preserving measure timing."""
    measure = track.measures[mi]
    if not measure:
        return 0
    lo, hi = sorted((_clamp(start, 0, len(measure) - 1),
                     _clamp(end, 0, len(measure) - 1)))
    for ei in range(hi, lo - 1, -1):
        delete_event(song, track, mi, ei)
    return _clamp(lo, 0, max(0, len(track.measures[mi]) - 1))


def paste_events_after(track: Track, mi: int, ei: int, events: list) -> int:
    """Insert a list of events after ei in measure mi. Returns first index."""
    if not events:
        return max(0, ei)
    measure = track.measures[mi]
    at = 0 if (not measure or ei < 0) else min(ei + 1, len(measure))
    for offset, ev in enumerate(events):
        measure.insert(at + offset, tuple(ev))
    return at


def duplicate_event(track: Track, mi: int, ei: int) -> int:
    """Duplicate track.measures[mi][ei] directly after itself."""
    measure = track.measures[mi]
    if not measure:
        return 0
    ei = _clamp(ei, 0, len(measure) - 1)
    measure.insert(ei + 1, tuple(measure[ei]))
    return ei + 1


class UndoStack:
    """Lightweight song-state undo/redo stack (Phase 5d)."""

    def __init__(self, max_depth: int = 100):
        self.max_depth = max_depth
        self._undo = []
        self._redo = []

    @staticmethod
    def _capture(song: Song) -> dict:
        return {
            "title": song.title,
            "time_base": song.time_base,
            "tempo": song.tempo,
            "beat_n": song.beat_n,
            "beat_d": song.beat_d,
            "key": song.key,
            "play_bias": song.play_bias,
            "rhythm_assigns": [dict(a) for a in song.rhythm_assigns],
            "user_sysex": list(song.user_sysex),
            "tracks": [
                (t.midi_ch, t.key_shift, t.st_shift, t.mode, t.solo, t.memo,
                 [list(m) for m in t.measures])
                for t in song.tracks
            ],
            "audio_offset_ms": float(song.audio_offset_ms),
            "audio_latency_ms": float(song.audio_latency_ms),
            "audio_tracks": [_clone_audio_track(a) for a in song.audio_tracks],
        }

    @staticmethod
    def _restore(song: Song, snap: dict):
        song.title = snap["title"]
        song.time_base = snap["time_base"]
        song.tempo = snap["tempo"]
        song.beat_n = snap["beat_n"]
        song.beat_d = snap["beat_d"]
        song.key = snap["key"]
        song.play_bias = snap["play_bias"]
        if "rhythm_assigns" in snap:
            song.rhythm_assigns = [dict(a) for a in snap["rhythm_assigns"]]
        if "user_sysex" in snap:
            song.user_sysex = list(snap["user_sysex"])
        if "audio_offset_ms" in snap:
            song.audio_offset_ms = float(snap["audio_offset_ms"])
        if "audio_latency_ms" in snap:
            song.audio_latency_ms = float(snap["audio_latency_ms"])
        if "audio_tracks" in snap:
            song.audio_tracks = [_clone_audio_track(a) for a in snap["audio_tracks"]]
        snap_tracks = snap["tracks"]
        while len(song.tracks) < len(snap_tracks):
            nt = Track(track_no=len(song.tracks), midi_ch=-1, measures=[[]])
            rebuild_extracted(nt)
            song.tracks.append(nt)
        if len(song.tracks) > len(snap_tracks):
            del song.tracks[len(snap_tracks):]
        for t, (ch, ks, st, mode, solo, memo, measures) in zip(
                song.tracks, snap_tracks):
            t.midi_ch = ch
            t.key_shift = ks
            t.st_shift = st
            t.mode = mode
            t.solo = solo
            t.memo = memo
            t.measures = [list(m) for m in measures]
            rebuild_extracted(t)

    def clear(self):
        self._undo.clear()
        self._redo.clear()

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def push(self, song: Song, label: str = ""):
        self._undo.append((label, self._capture(song)))
        if len(self._undo) > self.max_depth:
            del self._undo[0]
        self._redo.clear()

    def undo(self, song: Song):
        if not self._undo:
            return None
        label, snap = self._undo.pop()
        self._redo.append((label, self._capture(song)))
        self._restore(song, snap)
        return label

    def redo(self, song: Song):
        if not self._redo:
            return None
        label, snap = self._redo.pop()
        self._undo.append((label, self._capture(song)))
        self._restore(song, snap)
        return label


# ---------------------------------------------------------------------------
# Phase 6 Edit API: step-entry presets, chord/rest, batch transforms,
# and track management (copy / clear / swap / merge)
# ---------------------------------------------------------------------------
def note_step_presets(time_base: int, gate_ratio: float = 0.9) -> list:
    """Standard RCM98 note-length presets for `time_base`.

    Returns list of (shortcut, label, st, gt).
    """
    tb = max(4, int(time_base))
    raw = [
        ("1", "1/1",   tb * 4),
        ("2", "1/2",   tb * 2),
        ("4", "1/4",   tb),
        ("8", "1/8",   max(1, tb // 2)),
        ("6", "1/16",  max(1, tb // 4)),
        ("3", "1/32",  max(1, tb // 8)),
        ("d", "1/4.",  max(1, tb * 3 // 2)),
        ("e", "1/8.",  max(1, tb * 3 // 4)),
        ("t", "1/8T",  max(1, tb // 3)),
        ("s", "1/16T", max(1, tb // 6)),
    ]
    out = []
    for key, label, st in raw:
        gt = max(1, int(round(st * gate_ratio)))
        out.append((key, label, st, gt))
    return out


def insert_step_note(song: Song, track: Track, mi: int, ei: int,
                     st: int | None = None, gt: int | None = None,
                     vel: int | None = None, chord: bool = False) -> int:
    """Insert a note after ei with preset or inherited ST/GT/VEL.

    When `chord=True`, ST is forced to 0 (stacked on the same tick) and
    GT/VEL inherit from the previous note (or preset) when omitted.
    """
    measure = track.measures[mi]
    limit = field_limit(song)
    pitch = 60
    ref_st = song.time_base
    ref_gt = max(1, int(round(song.time_base * 0.9)))
    ref_vel = 100
    at = 0
    if measure and ei >= 0:
        ei = _clamp(ei, 0, len(measure) - 1)
        ref = measure[ei]
        if ref[0] < 0x80:
            pitch = ref[0]
            if ref[1] > 0:
                ref_st = ref[1]
            if ref[2] > 0:
                ref_gt = ref[2]
            if ref[3] > 0:
                ref_vel = ref[3]
        at = ei + 1
    use_st = 0 if chord else _clamp(ref_st if st is None else st, 0, limit)
    use_gt = _clamp(ref_gt if gt is None else gt, 0, limit)
    use_vel = _clamp(ref_vel if vel is None else vel, 0, 127)
    measure.insert(at, (pitch, use_st, use_gt, use_vel))
    return at


def insert_rest(song: Song, track: Track, mi: int, ei: int, ticks: int) -> int:
    """Add a rest of `ticks` after ei.

    If ei points to an event whose raw ST can absorb `ticks`, extend its ST;
    otherwise insert a VEL=0 rest dummy note carrying `ticks` as ST.
    """
    measure = track.measures[mi]
    limit = field_limit(song)
    ticks = _clamp(ticks, 1, limit)
    if measure and ei >= 0:
        ei = _clamp(ei, 0, len(measure) - 1)
        ev = measure[ei]
        if len(ev) > 1 and effective_st(ev) == ev[1] and ev[1] + ticks <= limit:
            measure[ei] = ev[:1] + (ev[1] + ticks,) + ev[2:]
            return ei
        at = ei + 1
        measure.insert(at, (60, ticks, 0, 0))
        return at
    measure.insert(0, (60, ticks, 0, 0))
    return 0


def _norm_range(measure: list, lo: int, hi: int):
    if not measure:
        return None
    a, b = sorted((_clamp(lo, 0, len(measure) - 1),
                   _clamp(hi, 0, len(measure) - 1)))
    return a, b


def transform_transpose(track: Track, mi: int, lo: int, hi: int,
                        semitones: int) -> int:
    """Shift pitch of note events in [lo..hi] by `semitones`. Returns count."""
    measure = track.measures[mi]
    rng = _norm_range(measure, lo, hi)
    if rng is None:
        return 0
    a, b = rng
    changed = 0
    for i in range(a, b + 1):
        ev = measure[i]
        if ev[0] < 0x80:
            np = _clamp(ev[0] + semitones, 0, 127)
            measure[i] = (np,) + ev[1:]
            changed += 1
    return changed


def transform_velocity_offset(track: Track, mi: int, lo: int, hi: int,
                              delta: int) -> int:
    """Offset velocity of sounding notes in [lo..hi] by `delta` (1..127)."""
    measure = track.measures[mi]
    rng = _norm_range(measure, lo, hi)
    if rng is None:
        return 0
    a, b = rng
    changed = 0
    for i in range(a, b + 1):
        ev = measure[i]
        if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
            nv = _clamp(ev[3] + delta, 1, 127)
            measure[i] = (ev[0], ev[1], ev[2], nv)
            changed += 1
    return changed


def transform_velocity_ramp(track: Track, mi: int, lo: int, hi: int,
                            start_vel: int, end_vel: int) -> int:
    """Linearly interpolate velocity across sounding notes in [lo..hi]."""
    measure = track.measures[mi]
    rng = _norm_range(measure, lo, hi)
    if rng is None:
        return 0
    a, b = rng
    start_vel = _clamp(start_vel, 1, 127)
    end_vel = _clamp(end_vel, 1, 127)
    indices = [i for i in range(a, b + 1)
               if measure[i][0] < 0x80 and len(measure[i]) > 3
               and measure[i][2] > 0 and measure[i][3] > 0]
    if not indices:
        return 0
    n = len(indices)
    for k, i in enumerate(indices):
        ev = measure[i]
        v = start_vel if n == 1 else int(round(
            start_vel + (end_vel - start_vel) * k / (n - 1)))
        measure[i] = (ev[0], ev[1], ev[2], _clamp(v, 1, 127))
    return n


def transform_gate_ratio(song: Song, track: Track, mi: int, lo: int, hi: int,
                         percent: int) -> int:
    """Scale GT of sounding notes in [lo..hi] to `percent`% of ST (or GT if ST=0)."""
    measure = track.measures[mi]
    rng = _norm_range(measure, lo, hi)
    if rng is None:
        return 0
    a, b = rng
    limit = field_limit(song)
    percent = _clamp(percent, 1, 400)
    changed = 0
    for i in range(a, b + 1):
        ev = measure[i]
        if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
            base = ev[1] if ev[1] > 0 else ev[2]
            ngt = _clamp(max(1, int(round(base * percent / 100.0))), 1, limit)
            measure[i] = (ev[0], ev[1], ngt, ev[3])
            changed += 1
    return changed


def transform_quantize(song: Song, track: Track, mi: int, lo: int, hi: int,
                       grid: int) -> int:
    """Quantize start positions of events in [lo..hi] to multiples of `grid`,
    preserving the measure's total step time."""
    measure = track.measures[mi]
    rng = _norm_range(measure, lo, hi)
    if rng is None or grid <= 1:
        return 0
    a, b = rng
    limit = field_limit(song)
    positions = []
    pos = 0
    for ev in measure:
        positions.append(pos)
        pos += effective_st(ev)
    total = pos

    new_pos = list(positions)
    changed = 0
    for i in range(a, b + 1):
        q = int(round(positions[i] / grid)) * grid
        q = _clamp(q, 0, total)
        if q != positions[i]:
            changed += 1
        new_pos[i] = q

    # Enforce monotonic order
    for i in range(1, len(new_pos)):
        if new_pos[i] < new_pos[i - 1]:
            new_pos[i] = new_pos[i - 1]

    # Recompute STs for events whose raw ST carries their effective ST
    for i in range(len(measure)):
        nxt = new_pos[i + 1] if i + 1 < len(measure) else total
        st = _clamp(nxt - new_pos[i], 0, limit)
        ev = measure[i]
        if len(ev) > 1 and effective_st(ev) == ev[1]:
            measure[i] = ev[:1] + (st,) + ev[2:]
    return changed


def copy_track_data(track: Track) -> dict:
    """Return a portable snapshot of a track's editable contents."""
    return {
        "midi_ch": track.midi_ch,
        "key_shift": track.key_shift,
        "st_shift": track.st_shift,
        "mode": track.mode,
        "memo": track.memo,
        "measures": [list(m) for m in track.measures],
    }


def paste_track_data(track: Track, data: dict):
    """Apply a track snapshot from copy_track_data onto `track`."""
    track.midi_ch = data["midi_ch"]
    track.key_shift = data["key_shift"]
    track.st_shift = data["st_shift"]
    track.mode = data["mode"]
    track.memo = data["memo"]
    track.measures = [list(m) for m in data["measures"]] or [[]]
    rebuild_extracted(track)


def clear_track(track: Track):
    """Clear all measures of a track to a single empty measure."""
    track.measures = [[]]
    rebuild_extracted(track)


def swap_tracks(song: Song, idx_a: int, idx_b: int):
    """Swap two tracks in song.tracks and keep track_no aligned."""
    if not (0 <= idx_a < len(song.tracks) and 0 <= idx_b < len(song.tracks)):
        return
    if idx_a == idx_b:
        return
    song.tracks[idx_a], song.tracks[idx_b] = (
        song.tracks[idx_b], song.tracks[idx_a])
    song.tracks[idx_a].track_no = idx_a
    song.tracks[idx_b].track_no = idx_b


def merge_tracks(song: Song, dst_track: Track, src_measures: list):
    """Merge `src_measures` (list of event lists) into `dst_track` measure by
    measure, preserving event start positions and total step times."""
    limit = field_limit(song)
    n_meas = max(len(dst_track.measures), len(src_measures))
    while len(dst_track.measures) < n_meas:
        dst_track.measures.append([])
    for mi in range(n_meas):
        m_dst = dst_track.measures[mi]
        m_src = src_measures[mi] if mi < len(src_measures) else []
        if not m_src:
            continue
        items = []  # (pos, origin, seq, ev)
        for origin, m in ((0, m_dst), (1, m_src)):
            pos = 0
            for seq, ev in enumerate(m):
                items.append((pos, origin, seq, ev))
                pos += effective_st(ev)
        total = max(measure_ticks(m_dst), measure_ticks(m_src))
        items.sort(key=lambda it: (it[0], it[1], it[2]))
        merged = []
        for idx, (pos, _orig, _seq, ev) in enumerate(items):
            nxt = items[idx + 1][0] if idx + 1 < len(items) else total
            st = _clamp(max(0, nxt - pos), 0, limit)
            if len(ev) > 1 and effective_st(ev) == ev[1]:
                merged.append(ev[:1] + (st,) + ev[2:])
            else:
                merged.append(tuple(ev))
        dst_track.measures[mi] = merged
    rebuild_extracted(dst_track)


def insert_note_after(song: Song, track: Track, mi: int, ei: int) -> int:
    """Insert a new note event after index ei in track.measures[mi].

    With an empty measure (or ei < 0) the note goes to index 0.  The new
    note takes the pitch of the event at ei when that is a note (else
    middle C), st=0 (so following events keep their timing), gt=one beat
    and vel=100.  Returns the new event's index.
    """
    measure = track.measures[mi]
    pitch = 60
    at = 0
    if measure and ei >= 0:
        ref = measure[ei]
        if ref[0] < 0x80:
            pitch = ref[0]
        at = ei + 1
    measure.insert(at, (pitch, 0, song.time_base, 100))
    return at


def insert_note_at(song: Song, track: Track, mi: int, tick: int,
                   note: int, gt: int, vel: int, tail_st: int) -> int:
    """Insert a note event at absolute tick `tick` within measure mi by
    splitting the step time of the event before that position (Phase 3b).

    The previous event's step time is split into (tick - its position),
    which stays with the previous event, and the remainder, which the
    new event carries -- so the new event starts exactly at `tick` and
    nothing after it moves.  Inserting at an existing event's position
    is the special case delta == 0 (the ST=0 chord rule): the previous
    event's step becomes 0 and the new event carries it.

    The measure's total step time never changes: a position at or
    beyond the measure's end is refused with ValueError, because there
    is no rest after the last event to split -- extending the measure
    would shift every later measure.  (To lengthen a measure, edit
    the last event's ST in the list.)  An empty measure accepts a
    note at tick 0 with st=tail_st.

    Positions are expansion positions (effective_st based), matching
    playback.  Returns the new event's index.  The caller must
    rebuild_extracted() afterwards.
    """
    measure = track.measures[mi]
    note = _clamp(note, 0, 127)
    gt = _clamp(gt, 0, field_limit(song))
    vel = _clamp(vel, 0, 127)
    limit = field_limit(song)
    tail_st = _clamp(tail_st, 0, limit)

    if not measure:
        if tick > 0:
            raise ValueError("beyond the end of an empty measure")
        measure.append((note, tail_st, gt, vel))
        return 0

    positions = []
    pos = 0
    for ev in measure:
        positions.append(pos)
        pos += effective_st(ev)
    total = pos

    if tick >= total:
        raise ValueError("beyond measure end")

    # The split target is the last event whose span covers tick; when
    # trailing events start at or before tick (ST=0 heads), that is the
    # final event and the new event lands at the very end.
    fi = next((i for i, p in enumerate(positions) if p > tick),
              len(measure))
    prev_i = fi - 1
    prev = measure[prev_i]
    delta = tick - positions[prev_i]
    eff = effective_st(prev)
    measure[prev_i] = prev[:1] + (delta,) + prev[2:]
    measure.insert(fi, (note, eff - delta, gt, vel))
    return fi


def delete_event(song: Song, track: Track, mi: int, ei: int):
    """Delete track.measures[mi][ei], preserving the timing of everything
    after it:

    * if the previous event's raw st fully accounts for its step time
      and can absorb the deleted event's step time (<= field limit), the
      step time is merged into the previous event and the event removed;
    * otherwise it is replaced by a VEL=0 dummy note carrying the same
      step time (and the deleted note's gt when it was a note).  This
      includes the only event of a measure: a measure's total step
      time is never destroyed by a deletion, so later measures keep
      their alignment.
    """
    measure = track.measures[mi]
    deleted = measure[ei]
    d_st = effective_st(deleted)
    if ei > 0:
        prev = measure[ei - 1]
        if (len(prev) > 1 and effective_st(prev) == prev[1]
                and effective_st(prev) + d_st <= field_limit(song)):
            measure[ei - 1] = prev[:1] + (prev[1] + d_st,) + prev[2:]
            del measure[ei]
            return
    pitch = deleted[0] if deleted[0] < 0x80 else 60
    gt = deleted[2] if deleted[0] < 0x80 and len(deleted) > 2 \
        else song.time_base
    measure[ei] = (pitch, d_st, gt, 0)


def set_same_measure(track: Track, mi: int, target_meas: int):
    """Turn measure mi into a SameMeas reference to `target_meas` (0-based)."""
    if not (0 <= mi < len(track.measures)):
        raise ValueError("measure index out of range")
    if not (0 <= target_meas < len(track.measures)) or target_meas == mi:
        raise ValueError("invalid SameMeas target measure")
    track.measures[mi] = [(SAME_MEAS, target_meas, 0)]


def expand_same_measure(track: Track, mi: int) -> bool:
    """Materialize a SameMeas measure into a concrete copy of its target."""
    if not (0 <= mi < len(track.measures)):
        return False
    m = track.measures[mi]
    if len(m) == 1 and m[0][0] == SAME_MEAS:
        target = m[0][1]
        hops = 0
        while (0 <= target < len(track.measures)
               and len(track.measures[target]) == 1
               and track.measures[target][0][0] == SAME_MEAS
               and hops < 32):
            target = track.measures[target][0][1]
            hops += 1
        if 0 <= target < len(track.measures) and target != mi:
            track.measures[mi] = [tuple(ev) for ev in track.measures[target]]
            return True
    return False


def _expand_structured_measures(measures: list) -> list:
    """Expand a measure list that contains SAME_MEAS / LOOP_START / LOOP_END
    into a flat extracted_events list suitable for playback / SMF export."""
    # First build a linear stream with measure-start indices.
    stream = []
    meas_start = []
    for m in measures:
        meas_start.append(len(stream))
        if len(m) == 1 and m[0][0] == SAME_MEAS:
            stream.append(m[0])
        else:
            stream.extend(m)
            stream.append((MEAS_END, 0, 0, 0))
    stream.append((TRACK_END, 0, 0, 0))

    extracted = []
    stacks = []
    last_index = -1
    index = 0
    n = len(stream)
    steps = 0
    max_steps = max(200_000, n * 32)
    while index < n and steps < max_steps:
        steps += 1
        ev = stream[index]
        cmd = ev[0]
        if cmd == SAME_MEAS:
            if last_index >= 0:
                index = last_index + 1
                last_index = -1
                extracted.append((MEAS_END, 0, 0xFC, 1))
            else:
                last_index = index
                hops = 0
                cur = index
                while cur < n and stream[cur][0] == SAME_MEAS and hops < 100:
                    target = stream[cur][1]
                    if not (0 <= target < len(meas_start)):
                        break
                    cur = meas_start[target]
                    hops += 1
                index = cur if hops < 100 else last_index + 1
                if hops >= 100:
                    last_index = -1
            continue
        if cmd == LOOP_START:
            if len(stacks) < MAX_LOOP_NEST:
                stacks.append({"index": index, "last_index": last_index,
                               "count": -1})
            index += 1
            continue
        if cmd == LOOP_END:
            if stacks:
                top = stacks[-1]
                if top["count"] < 0:
                    cnt = ev[1] if len(ev) > 1 and ev[1] > 0 else INFINITY_LOOP_COUNT
                    top["count"] = cnt
                top["count"] -= 1
                if top["count"] > 0:
                    index = top["index"] + 1
                    last_index = top["last_index"]
                else:
                    stacks.pop()
                    index += 1
            else:
                index += 1
            continue
        if cmd in (MEAS_END, TRACK_END):
            if cmd == TRACK_END:
                stacks.clear()
            if last_index >= 0:
                index = last_index + 1
                last_index = -1
            else:
                index += 1
            extracted.append(tuple(ev))
            if cmd == TRACK_END and last_index < 0:
                break
            continue
        extracted.append(tuple(ev))
        index += 1
    if not extracted or extracted[-1][0] != TRACK_END:
        extracted.append((TRACK_END, 0, 0, 0))
    return extracted


def rebuild_extracted(track: Track):
    """Rebuild track.extracted_events from track.measures.

    Measures are joined with (MEAS_END, 0, 0, 0) records and the list is
    terminated with (TRACK_END, 0, 0, 0).  When any measure contains
    SAME_MEAS / LOOP_START / LOOP_END, those structural events are
    expanded into the flat extracted stream while keeping track.measures
    intact for editing and RCP/G36 export.
    """
    has_struct = any(
        ev[0] in (SAME_MEAS, LOOP_START, LOOP_END)
        for m in track.measures for ev in m
    )
    if has_struct:
        track.extracted_events = _expand_structured_measures(track.measures)
        return
    flat = []
    for measure in track.measures:
        flat.extend(measure)
        flat.append((MEAS_END, 0, 0, 0))
    flat.append((TRACK_END, 0, 0, 0))
    track.extracted_events = flat


def convert_event_4byte(raw):
    """rcm2smf convertEvent4byte."""
    b0, b1, b2, b3 = raw
    if b0 in (COMMENT, SECOND_EVT):
        return (b0, b2, b3)
    if b0 == SAME_MEAS:
        measure = b1 | ((b2 & 0x03) << 8)
        offset = (b2 & 0xFC) | (b3 << 8)
        return (b0, measure, offset)
    return (b0, b1, b2, b3)


def convert_event_6byte(raw):
    """rcm2smf convertEvent6byte (G36)."""
    b0, b1, b2, b3, b4, b5 = raw
    if b0 in (COMMENT, SECOND_EVT):
        return tuple(raw)
    if b0 == SAME_MEAS:
        measure = b2 | (b3 << 8)
        offset = (b4 | (b5 << 8)) * 6 - 0xF2
        return (b0, measure, offset)
    return (b0, b2 | (b3 << 8), b4 | (b5 << 8), b1)


MAX_LOOP_NEST = 5
INFINITY_LOOP_COUNT = 2
LOOP_BOMB_THRESHOLD = 4000


def extract_events(events, time_base, event_len, warnings):
    """Port of rcm2smf extractEvents (RCP/G36 path).

    Resolves Same Measure references and expands loops.
    Raises RcmError for an invalid Same Measure reference (rcm2smf throws).
    """
    if not events:
        return []
    convert = convert_event_4byte if event_len == 4 else convert_event_6byte
    header_length = 44 if event_len == 4 else 46

    extracted = []
    stacks = []
    last_index = -1
    index = 0
    n = len(events)
    while index < n:
        event = convert(events[index])
        cmd = event[0]

        # --- Same Measure resolution -------------------------------------
        if cmd == SAME_MEAS:
            if last_index >= 0:
                # Leave Same Measure mode.
                index = last_index + 1
                last_index = -1
                extracted.append((MEAS_END, 0x00, 0xFC, 0x01))
            else:
                last_index = index
                if index > 0 and events[index - 1][0] not in (MEAS_END, SAME_MEAS):
                    extracted.append((MEAS_END, 0x00, 0xFC, 0x02))
                counter = 0
                while index < n and events[index][0] == SAME_MEAS:
                    _c, _measure, offset = convert(events[index])
                    rel = offset - header_length
                    if rel % event_len != 0:
                        raise RcmError(
                            f"Invalid Same Measure event: [{_c}, {_measure}, {offset}]")
                    new_index = rel // event_len
                    if not (0 <= new_index < n):
                        raise RcmError(
                            f"Invalid Same Measure event: [{_c}, {_measure}, {offset}]")
                    index = new_index
                    counter += 1
                    if counter >= 100:
                        warnings.append("Detected an infinity Same Measure reference. Skipped.")
                        break
            continue

        # --- Other events -------------------------------------------------
        if cmd == LOOP_START:
            if len(stacks) < MAX_LOOP_NEST:
                stacks.append({
                    "index": index,
                    "last_index": last_index,
                    "count": -1,
                    "extracted_index": len(extracted) - 1 if extracted else 0,
                })
            else:
                warnings.append(
                    f"Detected more than {MAX_LOOP_NEST}-level of nested loops. Skipped.")
            index += 1

        elif cmd == LOOP_END:
            if stacks:
                top = stacks[-1]
                if top["count"] < 0:
                    if event[1] > 0:
                        top["count"] = event[1]
                    else:
                        warnings.append(
                            f"Detected an infinite loop. Set number of loops to {INFINITY_LOOP_COUNT}.")
                        top["count"] = INFINITY_LOOP_COUNT
                    beat_num = sum(
                        e[1] for e in extracted[top["extracted_index"]:]
                        if e[0] < 0xF5) / time_base
                    if (beat_num * top["count"] >= LOOP_BOMB_THRESHOLD
                            and top["count"] > INFINITY_LOOP_COUNT):
                        warnings.append(
                            f"Detected a loop bomb. Set number of loops to {INFINITY_LOOP_COUNT}.")
                        top["count"] = INFINITY_LOOP_COUNT
                top["count"] -= 1
                if top["count"] > 0:
                    index = top["index"] + 1
                    last_index = top["last_index"]
                else:
                    stacks.pop()
                    index += 1
            else:
                warnings.append("Detected a dangling Loop End event. Skipped.")
                index += 1

        elif cmd in (MEAS_END, TRACK_END):
            if cmd == TRACK_END and stacks:
                warnings.append(f"Detected {len(stacks)}-level of unclosed loop. Skipped.")
                stacks.clear()
            if last_index >= 0:
                index = last_index + 1
                last_index = -1
            else:
                index += 1
            extracted.append(tuple(event))

        elif cmd in (TR_EXCL, EXT_CMD, COMMENT):
            long_event = list(event)
            index += 1
            if index < n and events[index][0] != SECOND_EVT and cmd == TR_EXCL:
                warnings.append("Detected an empty Tr.Excl event.")
            while index < n and events[index][0] == SECOND_EVT:
                long_event.extend(convert(events[index])[1:])
                index += 1
            end = len(long_event)
            while end > 0 and long_event[end - 1] == 0xF7:
                end -= 1
            extracted.append(tuple(long_event[:end]))

        elif cmd == SECOND_EVT:
            warnings.append("Detected an unexpected F7 event. Ignored.")
            index += 1

        else:
            extracted.append(tuple(event))
            index += 1

    return extracted


# ---------------------------------------------------------------------------
# SysEx construction (rcm2smf convertSysEx)
# ---------------------------------------------------------------------------
def convert_sysex(template, ch, gt, vel):
    """Expand an RCP SysEx template (0x80=[gt], 0x81=[vel], 0x82=[ch],
    0x83=[checksum start], 0x84=[checksum], 0xf7=end). Returns bytes or None."""
    out = bytearray(b"\xf0")
    checksum = 0
    for byte in template:
        value = byte
        if byte == 0x80:
            value = gt
        elif byte == 0x81:
            value = vel
        elif byte == 0x82:
            if ch < 0:
                return None
            value = ch
        elif byte == 0x83:
            checksum = 0
            continue
        elif byte == 0x84:
            value = (0x80 - checksum) & 0x7F
        elif byte == 0xF7:
            break
        if value & ~0x7F:
            return None
        out.append(value)
        checksum = (checksum + value) & 0x7F
    out.append(0xF7)
    return bytes(out)


def _roland_checksum(payload) -> int:
    return (0x80 - (sum(payload) & 0x7F)) & 0x7F


# ---------------------------------------------------------------------------
# Control-file SysEx setup measure (rcm2smf calcSetupMeasureTick/spaceEachSysEx)
# ---------------------------------------------------------------------------
def calc_setup_measure_tick(beat_n, beat_d, time_base, min_tick):
    required = time_base * 3 if (beat_n, beat_d) in ((3, 4), (6, 8)) else time_base * 4
    unit = beat_n * time_base * 4 // beat_d
    setup = unit * (required // unit)
    while setup < required or setup < min_tick:
        setup += unit
    return setup


def space_each_sysex(sysexs, max_tick, time_base, extra_wait=True):
    """Distribute SysEx messages over the setup measure.

    Returns a list of dicts {sysex, tick, usec_per_beat} whose ticks sum to
    max_tick.  Port of rcm2smf spaceEachSysEx (extraSysexWait=True).
    """
    timings = []
    for sx in sysexs:
        usec = len(sx) * 10 * 1000 * 1000 / 31250.0
        is_reset = False
        if len(sx) >= 6 and sx[1] == 0x41 and sx[2] == 0x10 and sx[4] == 0x12:
            model_id, addr_h, addr_m, addr_l = sx[3], sx[5], sx[6], sx[7]
            if model_id == 0x16:  # MT-32 / CM-64
                if addr_h == 0x7F:
                    usec += (420 if extra_wait else 50) * 1000
                    is_reset = True
                elif 0x00 < addr_h <= 0x20 and extra_wait:
                    usec += 40 * 1000
                else:
                    usec += 20 * 1000
            elif model_id == 0x42:  # GS
                if (addr_h, addr_m, addr_l) == (0x40, 0x00, 0x7F):
                    usec += 50 * 1000
                    is_reset = True
                else:
                    usec += 20 * 1000
        timings.append({"sysex": sx, "usec": usec, "is_reset": is_reset})

    total_usec = sum(t["usec"] for t in timings)
    for t in timings:
        t["tick"] = max(int(t["usec"] * max_tick / total_usec), 1)
        t["usec_per_beat"] = t["usec"] * time_base / t["tick"]

    def total_tick():
        return sum(t["tick"] for t in timings)

    while total_tick() > max_tick:
        cand = [t for t in timings if t["tick"] > 1]
        if not cand:
            break
        min_upb = min(t["usec_per_beat"] for t in cand)
        for t in cand:
            if t["usec_per_beat"] == min_upb:
                t["tick"] -= 1
                t["usec_per_beat"] = t["usec"] * time_base / t["tick"]
    while total_tick() < max_tick:
        max_upb = max(t["usec_per_beat"] for t in timings)
        elems = [t for t in timings if t["usec_per_beat"] == max_upb]
        if total_tick() + len(elems) > max_tick:
            break
        for t in elems:
            t["tick"] += 1
            t["usec_per_beat"] = t["usec"] * time_base / t["tick"]
    return timings


# ---------------------------------------------------------------------------
# Tempo map (rcm2smf addTempoEvents, including graduation)
# ---------------------------------------------------------------------------
_GRAD_STEPS = [
    None, 255, 225, 208, 195, 186, 178, 171, 165, 160, 156, 151, 148, 144, 141, 138,
    135, 132, 130, 128, 125, 123, 121, 119, 117, 116, 114, 112, 111, 109, 108, 106,
    105, 104, 102, 101, 100, 99, 98, 96, 95, 94, 93, 92, 91, 90, 89, 88,
    87, 86, 86, 85, 84, 83, 82, 81, 81, 80, 79, 78, 78, 77, 76, 76,
    75, 74, 74, 73, 72, 72, 71, 70, 70, 69, 69, 68, 67, 67, 66, 66,
    65, 65, 64, 64, 63, 63, 62, 62, 61, 61, 60, 60, 59, 59, 58, 58,
    57, 57, 56, 56, 56, 55, 55, 54, 54, 53, 53, 53, 52, 52, 51, 51,
    51, 50, 50, 49, 49, 49, 48, 48, 48, 47, 47, 47, 46, 46, 45, 45,
    45, 44, 44, 44, 43, 43, 43, 42, 42, 42, 42, 41, 41, 41, 40, 40,
    40, 39, 39, 39, 38, 38, 38, 38, 37, 37, 37, 36, 36, 36, 36, 35,
    35, 35, 35, 34, 34, 34, 33, 33, 33, 33, 32, 32, 32, 32, 31, 31,
    31, 31, 30, 30, 30, 30, 29, 29, 29, 29, 29, 28, 28, 28, 28, 27,
    27, 27, 27, 26, 26, 26, 26, 26, 25, 25, 25, 25, 25, 24, 24, 24,
    24, 23, 23, 23, 23, 23, 22, 22, 22, 22, 22, 21, 21, 21, 21, 21,
    20, 20, 20, 20, 20, 20, 19, 19, 19, 19, 19, 18, 18, 18, 18, 18,
    17, 17, 17, 17, 17, 17, 16, 16, 16, 16, 16, 16, 15, 15, 15, 15,
]


def build_tempo_events(song, tempo_event_map, max_duration):
    """Port of rcm2smf addTempoEvents.

    tempo_event_map: {tick: TEMPO event tuple}.  Returns a sorted list of
    (tick, usec_per_beat) including the initial tempo at tick 0.
    """
    base_tempo = song.tempo
    result = {0: 60_000_000.0 / base_tempo}
    current_tempo = float(base_tempo)
    grad_map = None
    for timestamp in range(max_duration):
        old_tempo = current_tempo
        if timestamp in tempo_event_map:
            _cmd, _st, gt, vel = tempo_event_map[timestamp]
            if vel == 0:
                grad_map = None
                current_tempo = float(math.trunc(base_tempo * gt / 64.0))
            else:
                target = math.trunc(base_tempo * gt / 64.0)
                grad_st = _GRAD_STEPS[vel] if vel < len(_GRAD_STEPS) else None
                if grad_st:
                    grad_map = {}
                    i = 0
                    while i < grad_st:
                        g_ts = timestamp + math.trunc(i * song.time_base / 48.0)
                        grad_map[g_ts] = math.trunc(
                            current_tempo + (target - current_tempo) * i / grad_st)
                        i += 2
                    grad_map[timestamp + math.trunc(grad_st * song.time_base / 48.0)] = target
        if grad_map and timestamp in grad_map:
            current_tempo = float(grad_map[timestamp])
        if current_tempo != old_tempo and current_tempo > 0:
            result[timestamp] = 60_000_000.0 / current_tempo
    return sorted(result.items())


# ---------------------------------------------------------------------------
# Expansion to absolute-tick events (rcm2smf convertRcmToSeq)
# ---------------------------------------------------------------------------
@dataclass
class Expanded:
    start_time: int = 0                       # setup-measure ticks (ctrl SysEx)
    total_ticks: int = 0
    note_on_count: int = 0
    tempo_events: list = field(default_factory=list)   # [(tick, usec_per_beat)]
    sysex_events: list = field(default_factory=list)   # [(tick, bytes)]
    events: list = field(default_factory=list)         # [(tick, event_tuple)]
    # Source track index for each entry of `events` (same order/length).
    event_tracks: list = field(default_factory=list)
    measure_offsets: list = field(default_factory=list)  # music-tick per measure


def _fold_note_no(note_no: int) -> int:
    while note_no < 0:
        note_no += 12
    while note_no > 0x7F:
        note_no -= 12
    return note_no


def _is_7bit(*values) -> bool:
    return all((v & ~0x7F) == 0 for v in values)


def expand_song(song: Song, include_muted: bool = False) -> Expanded:
    """Expand a Song to absolute-tick events with rcm2smf semantics.

    Event tuples in the result:
      ('note_on', ch, note, vel) / ('note_off', ch, note)
      ('control', ch, ctrl, val) / ('program', ch, prog)
      ('pitch', ch, value14)     / ('after_ch', ch, val)
      ('after_key', ch, note, val)
      ('sysex', bytes)

    With include_muted=False (the playback default) muted tracks are
    skipped entirely; with True they are converted like any other track.
    The result's ``event_tracks`` list is aligned with ``events`` and
    gives the index of the source track (into song.tracks) per event.
    """
    warnings = song.warnings
    exp = Expanded()
    time_base = song.time_base
    usec_per_beat = 60_000_000.0 / song.tempo

    # --- control-file SysEx setup measure --------------------------------
    all_sysex = []
    if song.ctrl_sysex.get("GSD"):
        all_sysex.append(bytes([0xF0, 0x41, 0x10, 0x42, 0x12, 0x40, 0x00, 0x7F,
                                0x00, 0x41, 0xF7]))  # GS reset (resetBeforeCtrl)
        all_sysex.extend(song.ctrl_sysex["GSD"])
    if song.ctrl_sysex.get("GSD2"):
        all_sysex.extend(song.ctrl_sysex["GSD2"])
    if song.ctrl_sysex.get("CM6"):
        all_sysex.append(bytes([0xF0, 0x41, 0x10, 0x16, 0x12, 0x7F, 0x00, 0x00,
                                0x00, 0x01, 0xF7]))  # MT reset (resetBeforeCtrl)
        all_sysex.extend(song.ctrl_sysex["CM6"])
    # NOTE: rcm2smf additionally drops factory-default SysEx messages
    # (optimizeCtrl).  That filter never changes the setup-measure length
    # for timeBase >= 48 because the unfiltered count stays below the
    # minimum setup length, so tick totals are unaffected.

    start_time = 0
    setup_tempo = None
    if all_sysex:
        beat = (song.beat_n, song.beat_d)
        if not (song.beat_n > 0 and song.beat_d > 0
                and (song.beat_d & (song.beat_d - 1)) == 0):
            beat = (4, 4)
        extra = calc_setup_measure_tick(beat[0], beat[1], time_base, len(all_sysex))
        timings = space_each_sysex(all_sysex, extra, time_base, True)
        max_upb = max(t["usec_per_beat"] for t in timings)
        ts = 0
        for t in timings:
            exp.sysex_events.append((ts, t["sysex"]))
            ts += t["tick"]
        start_time = extra
        if max_upb > usec_per_beat:
            setup_tempo = max_upb
    exp.start_time = start_time

    # --- per-track conversion ---------------------------------------------
    tempo_event_map = {}
    max_duration = 0
    out_events = []  # (tick, seq, event) -- seq keeps generation order
    seq_tracks = []  # source track index for each seq (provenance)
    _cur_track = [-1]  # track index currently being converted (for emit)

    def emit(tick, event):
        out_events.append((max(tick, 0), len(out_events), event))
        seq_tracks.append(_cur_track[0])

    has_solo = any_solo(song)
    for track_idx, track in enumerate(song.tracks):
        _cur_track[0] = track_idx
        events = track.extracted_events
        if not events or len(events) <= 1:
            continue
        if not include_muted:
            if track.muted:
                continue
            if has_solo and not track.solo:
                continue
        note_gts = [-1] * 128
        if track.key_shift & 0x80:
            key_shift = 0
        else:
            key_shift = song.play_bias + track.key_shift - (
                0x80 if track.key_shift >= 0x40 else 0)
        timestamp = start_time + track.st_shift
        ch_no = track.ch_no
        midi_ch = track.midi_ch
        rol_dev = rol_base = yam_dev = yam_base = None

        for event in events:
            cmd = event[0]
            st = event[1] if len(event) > 1 else 0
            gt = event[2] if len(event) > 2 else 0
            vel = event[3] if len(event) > 3 else 0

            if cmd < 0x80:
                # Note event (with tie handling)
                if ch_no >= 0 and gt > 0 and vel > 0:
                    velocity = vel & 0x7F
                    if velocity > 0:
                        note_no = cmd + key_shift
                        if 0 <= note_no < 0x80:
                            if note_gts[note_no] < 0:
                                emit(timestamp, ("note_on", ch_no, note_no, velocity))
                                exp.note_on_count += 1
                            note_gts[note_no] = gt
                        else:
                            warnings.append(
                                f"Note No. out of range due to KEY+/PLAY BIAS: ({cmd} -> {note_no}) Ignored.")
            else:
                if cmd == CONTROL:
                    if ch_no >= 0:
                        emit(timestamp, ("control", ch_no, gt & 0x7F, vel & 0x7F))
                elif cmd == PITCH:
                    if ch_no >= 0:
                        emit(timestamp, ("pitch", ch_no,
                                         (gt & 0x7F) | ((vel & 0x7F) << 7)))
                elif cmd == AFTER_C:
                    if ch_no >= 0:
                        emit(timestamp, ("after_ch", ch_no, gt & 0x7F))
                elif cmd == AFTER_K:
                    if ch_no >= 0:
                        emit(timestamp, ("after_key", ch_no,
                                         _fold_note_no(gt + key_shift), vel & 0x7F))
                elif cmd == PROGRAM:
                    if ch_no >= 0 and _is_7bit(gt):
                        emit(timestamp, ("program", ch_no, gt))
                elif cmd == BANK_PRG:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        emit(timestamp, ("control", ch_no, 0, vel))
                        emit(timestamp, ("control", ch_no, 32, 0))
                        emit(timestamp, ("program", ch_no, gt))
                elif cmd == BANK_PRG_L:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        emit(timestamp, ("control", ch_no, 0, 0))
                        emit(timestamp, ("control", ch_no, 32, vel))
                        emit(timestamp, ("program", ch_no, gt))
                elif USR_EXC0 <= cmd <= USR_EXC7:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        idx = cmd - USR_EXC0
                        if idx < len(song.user_sysex):
                            _memo, template = song.user_sysex[idx]
                            sx = convert_sysex(template, ch_no, gt, vel)
                            if sx is not None and _is_7bit(*sx[1:-1]):
                                emit(timestamp, ("sysex", sx))
                elif cmd == TR_EXCL:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        body = event[4:]
                        if body:
                            sx = convert_sysex(body, ch_no, gt, vel)
                            if sx is not None and _is_7bit(*sx[1:-1]):
                                emit(timestamp, ("sysex", sx))
                elif cmd == ROL_BASE:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        rol_base = (gt, vel)
                elif cmd == ROL_DEV:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        rol_dev = (gt, vel)
                elif cmd == ROL_PARA:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        if rol_dev is None:
                            rol_dev = (0x10, 0x16)
                        if rol_base is None:
                            rol_base = (0x00, 0x10)
                        sx = convert_sysex(
                            (0x41, rol_dev[0], rol_dev[1], 0x12, 0x83,
                             rol_base[0], rol_base[1], 0x80, 0x81, 0x84), 0, gt, vel)
                        if sx is not None:
                            emit(timestamp, ("sysex", sx))
                elif cmd == YAM_BASE:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        yam_base = (gt, vel)
                elif cmd == YAM_DEV:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        yam_dev = (gt, vel)
                elif cmd == YAM_PARA:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        if yam_dev is None:
                            yam_dev = (0x10, 0x4C)
                        if yam_base is None:
                            yam_base = (0x00, 0x00)
                        sx = convert_sysex(
                            (0x43, yam_dev[0], yam_dev[1], 0x83,
                             yam_base[0], yam_base[1], 0x80, 0x81, 0x84), 0, gt, vel)
                        if sx is not None:
                            emit(timestamp, ("sysex", sx))
                elif cmd == XG_PARA:
                    if ch_no >= 0 and _is_7bit(gt, vel):
                        if yam_dev is None:
                            yam_dev = (0x10, 0x4C)
                        if yam_base is None:
                            yam_base = (0x00, 0x00)
                        emit(timestamp, ("sysex", bytes(
                            [0xF0, 0x43, yam_dev[0], yam_dev[1],
                             yam_base[0], yam_base[1], gt, vel, 0xF7])))
                elif cmd == MIDI_CH:
                    if 0 <= gt <= 32:
                        midi_ch = gt - 1
                        ch_no = (midi_ch % 16) if midi_ch >= 0 else -1
                elif cmd == TEMPO:
                    if gt > 0:
                        if timestamp < 0:
                            warnings.append(
                                "A tempo event appeared previous to the zero point due to ST+. Adjusted it to zero.")
                        tempo_event_map[max(timestamp, 0)] = event
                elif cmd == MUSIC_KEY:
                    st = 0
                elif cmd == COMMENT:
                    st = 0
                elif cmd in (EXT_CMD, KEY_SCAN):
                    pass
                elif cmd == MEAS_END:
                    st = 0
                elif cmd == TRACK_END:
                    st = max(max(note_gts), 0)
                elif cmd in (SECOND_EVT, LOOP_END, LOOP_START, SAME_MEAS):
                    warnings.append(f"Unexpected event in conversion: {event!r}")
                elif cmd in (DX7FUNC, DX_PARA, DX_PERF, TX_FUNC, FB_01_P,
                             FB_01_S, TX81Z_V, TX81Z_A, TX81Z_P, TX81Z_S,
                             TX81Z_E, DX7_2_R, DX7_2_A, DX7_2_P, TX802_P, MKS_7):
                    if ch_no >= 0:
                        sx = _device_sysex(cmd, ch_no, gt, vel)
                        if sx is not None:
                            emit(timestamp, ("sysex", sx))
                else:
                    warnings.append(f"Unknown event: {event!r}. Ignored.")
                    if cmd >= 0xF0:
                        st = 0

            # Note-off pass (rcm2smf: gt <= st, or TrackEnd forces all off)
            if ch_no >= 0:
                for note_no in range(128):
                    note_gt = note_gts[note_no]
                    if note_gt < 0:
                        continue
                    if note_gt <= st or cmd == TRACK_END:
                        emit(timestamp + note_gt, ("note_off", ch_no, note_no))
                        note_gts[note_no] = -1
                    else:
                        note_gts[note_no] = note_gt - st
            timestamp += st

        # Notes left on at the end of the event list
        if ch_no >= 0:
            max_gt = max(max(note_gts), 0)
            for note_no in range(128):
                if note_gts[note_no] >= 0:
                    emit(timestamp + note_gts[note_no], ("note_off", ch_no, note_no))
                    note_gts[note_no] = -1
            timestamp += max_gt

        if timestamp > max_duration:
            max_duration = timestamp

    exp.total_ticks = max(max_duration, start_time)
    out_events.sort(key=lambda e: (e[0], e[1]))
    exp.events = [(tick, ev) for tick, _seq, ev in out_events]
    exp.event_tracks = [seq_tracks[seq] for _tick, seq, _ev in out_events]

    # --- tempo events ------------------------------------------------------
    if song.smf_tempo_events:
        exp.tempo_events = sorted(song.smf_tempo_events)
        if not exp.tempo_events or exp.tempo_events[0][0] > 0:
            exp.tempo_events.insert(0, (0, usec_per_beat))
    else:
        tempo_events = dict(build_tempo_events(song, tempo_event_map, max_duration))
        if setup_tempo is not None:
            tempo_events[0] = setup_tempo
            if start_time > 0:
                tempo_events[start_time] = usec_per_beat
        exp.tempo_events = sorted(tempo_events.items())

    # --- measure offsets (from the track with the most measures) ----------
    offsets = []
    if song.tracks:
        ref = max(song.tracks, key=lambda t: t.measure_count())
        pos = 0
        for measure in ref.measures:
            offsets.append(pos)
            pos += measure_ticks(measure)
    exp.measure_offsets = offsets
    return exp


def _device_sysex(cmd, ch_no, gt, vel):
    """1-byte parameter SysEx for Yamaha/Roland devices (rcm2smf table)."""
    g7, v7 = gt & 0x7F, vel & 0x7F
    table = {
        DX7FUNC: [0xF0, 0x43, 0x10 | ch_no, 0x08 | (gt >> 7), g7, v7, 0xF7],
        DX_PARA: [0xF0, 0x43, 0x10 | ch_no, 0x00 | (gt >> 7), g7, v7, 0xF7],
        DX_PERF: [0xF0, 0x43, 0x10 | ch_no, 0x04 | (gt >> 7), g7, v7, 0xF7],
        TX_FUNC: [0xF0, 0x43, 0x10 | ch_no, 0x11, g7, v7, 0xF7],
        FB_01_P: [0xF0, 0x43, 0x10 | ch_no, 0x15, vel & 0x0F, vel >> 4, 0xF7],
        FB_01_S: [0xF0, 0x43, 0x75, ch_no, 0x10, g7, v7, 0xF7],
        TX81Z_V: [0xF0, 0x43, 0x10 | ch_no, 0x12, g7, v7, 0xF7],
        TX81Z_A: [0xF0, 0x43, 0x10 | ch_no, 0x13, g7, v7, 0xF7],
        TX81Z_P: [0xF0, 0x43, 0x10 | ch_no, 0x10, g7, v7, 0xF7],
        TX81Z_S: [0xF0, 0x43, 0x10 | ch_no, 0x10, 0x7B, g7, v7, 0xF7],
        TX81Z_E: [0xF0, 0x43, 0x10 | ch_no, 0x10, 0x7C, g7, v7, 0xF7],
        DX7_2_R: [0xF0, 0x43, 0x10 | ch_no, 0x1B, g7, v7, 0xF7],
        DX7_2_A: [0xF0, 0x43, 0x10 | ch_no, 0x18, g7, v7, 0xF7],
        DX7_2_P: [0xF0, 0x43, 0x10 | ch_no, 0x19, g7, v7, 0xF7],
        TX802_P: [0xF0, 0x43, 0x10 | ch_no, 0x1A, g7, v7, 0xF7],
        MKS_7:   [0xF0, 0x41, 0x32, ch_no, g7, v7, 0xF7],
    }
    data = table.get(cmd)
    return bytes(data) if data is not None else None

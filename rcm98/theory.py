"""Music theory utilities ported from GemJam's symbolic-midi-and-theory skill.

Provides:
  - Context-aware enharmonic pitch spelling (spell_pitch, pitch_label)
    respecting the 7-letter diatonic rule, tonal chromatic degrees, and
    written-letter octaves (e.g. MIDI 60 -> 'B#3' in C#, MIDI 59 -> 'Cb4' in Cb).
  - Enharmonic note-name parsing (note_name_to_midi).
  - Krumhansl-Schmuckler key detection (detect_key, detect_song_key)
    excluding drum channel 10 and silent events.
  - Compact LLM-friendly symbolic measure serialization (format_measure_compact).
"""

from __future__ import annotations

import math
import re

from . import model, mt32gm

VALID_MAJOR_KEYS = (
    "C", "G", "D", "A", "E", "B", "F#", "C#",
    "F", "Bb", "Eb", "Ab", "Db", "Gb", "Cb",
)
VALID_MINOR_KEYS = (
    "Am", "Em", "Bm", "F#m", "C#m", "G#m", "D#m", "A#m",
    "Dm", "Gm", "Cm", "Fm", "Bbm", "Ebm", "Abm",
)
MAJOR_ALIASES = {
    "G#": "Ab", "D#": "Eb", "A#": "Bb", "E#": "F", "B#": "C",
}
MINOR_ALIASES = {
    "Fbm": "Em", "Cbm": "Bm", "Gbm": "F#m", "Dbm": "C#m",
}
LETTERS = ("C", "D", "E", "F", "G", "A", "B")
NATURAL_PITCHES = (0, 2, 4, 5, 7, 9, 11)
SHARPS = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLATS = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")
FLAT_KEYS = {
    "F", "Bb", "Eb", "Ab", "Db", "Gb", "Cb",
    "Dm", "Gm", "Cm", "Fm", "Bbm", "Ebm", "Abm",
}
MAJOR_TONIC_NAMES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
MINOR_TONIC_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "G#", "A", "Bb", "B")
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

_NATURAL_OFFSET = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_SPELLING_CACHE: dict[str, tuple[str, ...]] = {}
_KEY_RE = re.compile(r"^([a-g])([#b]?)")
_NOTE_RE = re.compile(r"^([A-Ga-g])([#b♯♭]*)(-?\d+)$")


def _pitch_class(pitch: int) -> int:
    return ((pitch % 12) + 12) % 12


def parse_key_signature(key_str: str | None) -> str:
    """Normalize a key signature string (e.g. 'F minor', 'Bb') to canonical form."""
    if not key_str or not isinstance(key_str, str):
        return "C"
    cleaned = key_str.strip().lower()
    cleaned = re.sub(r"-?\s*flat|♭", "b", cleaned)
    cleaned = re.sub(r"-?\s*sharp|♯", "#", cleaned)
    cleaned = re.sub(r"\s+", "", cleaned)
    m = _KEY_RE.match(cleaned)
    if not m:
        return "C"
    root = m.group(1).upper() + m.group(2)
    is_minor = ("min" in cleaned) or cleaned.endswith("m")
    if is_minor:
        key = root + "m"
        return key if key in VALID_MINOR_KEYS else MINOR_ALIASES.get(key, "Am")
    return root if root in VALID_MAJOR_KEYS else MAJOR_ALIASES.get(root, "C")


def _alteration_for(letter_index: int, target: int) -> int:
    return ((target - NATURAL_PITCHES[letter_index] + 18) % 12) - 6


def _accidental_name(letter_index: int, target: int) -> str:
    alt = _alteration_for(letter_index, target)
    return LETTERS[letter_index] + ("b" * (-alt) if alt < 0 else "#" * alt)


def names_for_key(key: str) -> tuple[str, ...]:
    """Return the 12 pitch-class spellings for a canonical key signature."""
    cached = _SPELLING_CACHE.get(key)
    if cached is not None:
        return cached

    is_minor = key.endswith("m")
    root = key[:-1] if is_minor else key
    first_letter = LETTERS.index(root[0])
    tonic = NATURAL_PITCHES[first_letter] + (
        1 if len(root) > 1 and root[1] == "#"
        else -1 if len(root) > 1 and root[1] == "b" else 0
    )
    is_flat = key in FLAT_KEYS
    names = list(FLATS if is_flat else SHARPS)
    intervals = (0, 2, 3, 5, 7, 8, 10) if is_minor else (0, 2, 4, 5, 7, 9, 11)

    for degree, interval in enumerate(intervals):
        target = _pitch_class(tonic + interval)
        names[target] = _accidental_name((first_letter + degree) % 7, target)

    chromatic = (
        ((1, 1), (4, 2), (6, 3), (9, 5))
        if is_minor
        else ((1, 1 if is_flat else 0), (3, 2 if is_flat else 1),
              (6, 3), (8, 5 if is_flat else 4), (10, 6))
    )
    for interval, degree in chromatic:
        target = _pitch_class(tonic + interval)
        li = (first_letter + degree) % 7
        if abs(_alteration_for(li, target)) <= 1:
            names[target] = _accidental_name(li, target)

    if is_minor:
        lt = _pitch_class(tonic + 11)
        names[lt] = _accidental_name((first_letter + 6) % 7, lt)

    result = tuple(names)
    _SPELLING_CACHE[key] = result
    return result


def spell_pitch(pitch: int, key_signature: str | None = None) -> tuple[str, int]:
    """Return (note_name, written_octave) for a MIDI pitch in `key_signature`."""
    name = (names_for_key(parse_key_signature(key_signature))[_pitch_class(pitch)]
            if key_signature else SHARPS[_pitch_class(pitch)])
    letter = LETTERS.index(name[0])
    alteration = sum(1 if c == "#" else -1 for c in name[1:])
    octave = (pitch - NATURAL_PITCHES[letter] - alteration) // 12 - 1
    return name, octave


def pitch_label(pitch: int, key_signature: str | None = None) -> str:
    """Key-aware scientific pitch notation label (e.g. 'Eb4', 'B#3', 'Cb4')."""
    name, octave = spell_pitch(pitch, key_signature)
    return f"{name}{octave}"


def note_name_to_midi(label: str) -> int | None:
    """Parse an enharmonic note label (e.g. 'B#3', 'Cb4', 'F##4') to MIDI pitch."""
    m = _NOTE_RE.match(label.strip())
    if not m:
        return None
    letter = m.group(1).upper()
    accs = m.group(2).replace("♯", "#").replace("♭", "b")
    octave = int(m.group(3))
    alt = sum(1 if c == "#" else -1 for c in accs)
    return (octave + 1) * 12 + _NATURAL_OFFSET[letter] + alt


def _pearson(a: list[float], b: list[float]) -> float:
    n = len(a)
    mean_a = sum(a) / n
    mean_b = sum(b) / n
    num = da = db = 0.0
    for x, y in zip(a, b):
        dx = x - mean_a
        dy = y - mean_b
        num += dx * dy
        da += dx * dx
        db += dy * dy
    den = math.sqrt(da * db)
    return 0.0 if den == 0.0 else num / den


def detect_key_with_score(notes: list[tuple[int, float]]) -> tuple[str, float] | None:
    """Krumhansl-Schmuckler key detection on [(midi_pitch, duration_beats)].

    Returns (canonical_key, pearson_score) such as ('Eb', 0.91) or ('Cm', 0.87),
    or None when fewer than 3 notes are provided.
    """
    if len(notes) < 3:
        return None
    hist = [0.0] * 12
    for pitch, dur in notes:
        hist[_pitch_class(pitch)] += max(0.1, float(dur))

    best_key = None
    best_score = -math.inf
    for tonic in range(12):
        for is_minor, profile in ((False, MAJOR_PROFILE), (True, MINOR_PROFILE)):
            rotated = [profile[(i - tonic) % 12] for i in range(12)]
            score = _pearson(hist, rotated)
            if score > best_score:
                best_score = score
                best_key = (MINOR_TONIC_NAMES[tonic] + "m"
                            if is_minor else MAJOR_TONIC_NAMES[tonic])
    if best_key is None:
        return None
    return best_key, best_score


def detect_key(notes: list[tuple[int, float]]) -> str | None:
    """Return canonical key name (e.g. 'C', 'Eb', 'F#m') or None."""
    res = detect_key_with_score(notes)
    return res[0] if res is not None else None


def detect_song_key(song: model.Song) -> tuple[str, float] | None:
    """Detect the musical key of a Song from its non-drum sounding notes."""
    tb = max(1, song.time_base)
    notes: list[tuple[int, float]] = []
    for track in song.tracks:
        if track.muted or track.ch_no < 0 or track.ch_no == mt32gm.DRUM_CHANNEL:
            continue
        if track.key_shift & 0x80:
            ks = 0
        else:
            ks = song.play_bias + track.key_shift - (
                0x80 if track.key_shift >= 0x40 else 0)
        for ev in track.extracted_events:
            if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
                pitch = ev[0] + ks
                if 0 <= pitch < 128:
                    notes.append((pitch, ev[2] / tb))
    return detect_key_with_score(notes)


def format_measure_compact(song: model.Song, track: model.Track, mi: int) -> str:
    """Serialize one measure into GemJam compact symbolic notation for LLM prompts.

    Example: "C4@0:1 v100, E4@1:0.5 v90"
    """
    if not (0 <= mi < len(track.measures)):
        return "(empty)"
    tb = max(1, song.time_base)
    ks_name = model.key_name(song.key)
    pos = 0
    tokens = []
    for ev in track.measures[mi]:
        if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
            lbl = pitch_label(ev[0], ks_name)
            sb = round(pos / tb, 3)
            db = round(ev[2] / tb, 3)
            tokens.append(f"{lbl}@{sb:g}:{db:g} v{ev[3]}")
        pos += model.effective_st(ev)
    return ", ".join(tokens) if tokens else "(empty)"

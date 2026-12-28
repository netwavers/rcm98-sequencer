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


# ---------------------------------------------------------------------------
# Scale helpers (Phase 4 cleanup) & track quality diagnostics (Phase 5)
# ---------------------------------------------------------------------------
_SCALE_CACHE: dict[str, tuple[int, frozenset[int], bool]] = {}


def _key_tonic_and_mode(key_signature: str | None) -> tuple[int, frozenset[int], bool]:
    canonical = parse_key_signature(key_signature)
    cached = _SCALE_CACHE.get(canonical)
    if cached is not None:
        return cached
    is_minor = canonical.endswith("m")
    root = canonical[:-1] if is_minor else canonical
    tonic = _NATURAL_OFFSET[root[0]] + (
        1 if len(root) > 1 and root[1] == "#"
        else -1 if len(root) > 1 and root[1] == "b" else 0
    )
    tonic = _pitch_class(tonic)
    intervals = (0, 2, 3, 5, 7, 8, 10) if is_minor else (0, 2, 4, 5, 7, 9, 11)
    pcs = frozenset(_pitch_class(tonic + iv) for iv in intervals)
    val = (tonic, pcs, is_minor)
    _SCALE_CACHE[canonical] = val
    return val


def scale_pitch_classes(key_signature: str | None) -> frozenset[int]:
    """Return the 7 diatonic pitch classes (0..11) for `key_signature`."""
    _tonic, pcs, _is_minor = _key_tonic_and_mode(key_signature)
    return pcs


def is_in_scale(pitch: int, key_signature: str | None) -> bool:
    """Return True if MIDI `pitch` belongs to the diatonic scale of `key_signature`."""
    return _pitch_class(int(pitch)) in scale_pitch_classes(key_signature)


def nearest_scale_pitch(pitch: int, key_signature: str | None) -> int:
    """Snap MIDI `pitch` to the nearest diatonic scale degree (0..127).

    On equidistant ties (+/-1 semitone), prefers the degree with higher
    Krumhansl-Schmuckler tonal stability weight.
    """
    p = max(0, min(127, int(pitch)))
    tonic, pcs, is_minor = _key_tonic_and_mode(key_signature)
    if _pitch_class(p) in pcs:
        return p
    profile = MINOR_PROFILE if is_minor else MAJOR_PROFILE
    for dist in range(1, 12):
        cands = []
        if p - dist >= 0 and _pitch_class(p - dist) in pcs:
            cands.append(p - dist)
        if p + dist <= 127 and _pitch_class(p + dist) in pcs:
            cands.append(p + dist)
        if len(cands) == 1:
            return cands[0]
        if len(cands) == 2:
            lo, hi = cands
            w_lo = profile[(_pitch_class(lo) - tonic) % 12]
            w_hi = profile[(_pitch_class(hi) - tonic) % 12]
            return hi if w_hi > w_lo else lo
    return p


def analyze_measures_quality(
    measures: list,
    *,
    time_base: int = model.INTERNAL_TIME_BASE,
    is_drums: bool = False,
    reference_key: str | None = None,
    short_ticks: int | None = None,
    split_gap_ticks: int | None = None,
) -> dict:
    """Compute note-quality metrics on a list of measure event lists."""
    tb = max(1, int(time_base))
    short_thr = max(1, tb // 8) if short_ticks is None else max(1, int(short_ticks))
    split_thr = max(1, tb // 8) if split_gap_ticks is None else max(0, int(split_gap_ticks))

    note_count = 0
    meas_with_notes = 0
    pitch_min = None
    pitch_max = None
    short_count = 0
    split_candidates = 0
    ks_notes: list[tuple[int, float]] = []
    all_pitches: list[int] = []

    for m in measures:
        pos = 0
        m_has_note = False
        last_end_by_pitch: dict[int, int] = {}
        for ev in m:
            cmd = ev[0]
            if cmd < 0x80 and len(ev) >= 4 and ev[2] > 0 and ev[3] > 0:
                p = int(cmd)
                gt = int(ev[2])
                m_has_note = True
                note_count += 1
                all_pitches.append(p)
                ks_notes.append((p, gt / float(tb)))
                if pitch_min is None or p < pitch_min:
                    pitch_min = p
                if pitch_max is None or p > pitch_max:
                    pitch_max = p
                if gt < short_thr:
                    short_count += 1
                if p in last_end_by_pitch and (pos - last_end_by_pitch[p]) <= split_thr:
                    split_candidates += 1
                last_end_by_pitch[p] = max(last_end_by_pitch.get(p, pos + gt), pos + gt)
            pos += model.effective_st(ev)
        if m_has_note:
            meas_with_notes += 1

    det = None if is_drums else detect_key_with_score(ks_notes)
    detected_key = det[0] if det is not None else None
    key_score = round(det[1], 4) if det is not None else None
    ref_key = parse_key_signature(reference_key) if reference_key else detected_key

    if is_drums or ref_key is None or note_count == 0:
        oos_count = None
        oos_ratio = None
    else:
        pcs = scale_pitch_classes(ref_key)
        oos_count = sum(1 for p in all_pitches if _pitch_class(p) not in pcs)
        oos_ratio = round(oos_count / float(note_count), 4)

    total_meas = len(measures)
    density = round(note_count / float(max(1, total_meas)), 2) if note_count else 0.0
    return {
        "is_drums": bool(is_drums),
        "note_count": note_count,
        "measures_with_notes": meas_with_notes,
        "total_measures": total_meas,
        "density_notes_per_bar": density,
        "pitch_min": pitch_min,
        "pitch_max": pitch_max,
        "detected_key": detected_key,
        "key_score": key_score,
        "reference_key": ref_key,
        "out_of_scale_count": oos_count,
        "out_of_scale_ratio": oos_ratio,
        "short_note_count": short_count,
        "split_candidate_count": split_candidates,
    }


def analyze_track_quality(
    song: model.Song,
    track_idx: int,
    *,
    key_sig: str | None = None,
    short_ticks: int | None = None,
    split_gap_ticks: int | None = None,
) -> dict:
    """Return quality report dict for 0-based `track_idx` in `song`."""
    if not (0 <= track_idx < len(song.tracks)):
        raise ValueError(f"track_idx out of range: {track_idx}")
    tr = song.tracks[track_idx]
    is_drums = (tr.ch_no == mt32gm.DRUM_CHANNEL)
    ref_key = key_sig if key_sig is not None else model.key_name(song.key)
    report = analyze_measures_quality(
        tr.measures,
        time_base=song.time_base,
        is_drums=is_drums,
        reference_key=ref_key,
        short_ticks=short_ticks,
        split_gap_ticks=split_gap_ticks,
    )
    report["track"] = track_idx + 1
    report["memo"] = tr.memo_text()
    return report


# ---------------------------------------------------------------------------
# Per-measure chord detection (Phase 6)
# ---------------------------------------------------------------------------
# (quality_suffix, {interval_semitone: weight}, complexity_penalty)
CHORD_TEMPLATES: tuple[tuple[str, dict[int, float], float], ...] = (
    ("",     {0: 1.0, 4: 0.90, 7: 0.85},           0.0),
    ("m",    {0: 1.0, 3: 0.90, 7: 0.85},           0.0),
    ("dim",  {0: 1.0, 3: 0.90, 6: 0.85},           0.0),
    ("aug",  {0: 1.0, 4: 0.90, 8: 0.85},           0.0),
    ("maj7", {0: 1.0, 4: 0.88, 7: 0.80, 11: 0.78}, 0.015),
    ("m7",   {0: 1.0, 3: 0.88, 7: 0.80, 10: 0.78}, 0.015),
    ("7",    {0: 1.0, 4: 0.88, 7: 0.80, 10: 0.78}, 0.015),
    ("m7b5", {0: 1.0, 3: 0.88, 6: 0.80, 10: 0.78}, 0.015),
    ("sus4", {0: 1.0, 5: 0.90, 7: 0.85},           0.04),
    ("6",    {0: 1.0, 4: 0.85, 7: 0.80, 9: 0.76},  0.04),
    ("m6",   {0: 1.0, 3: 0.85, 7: 0.80, 9: 0.76},  0.04),
    ("add9", {0: 1.0, 4: 0.85, 7: 0.80, 2: 0.74},  0.04),
)

_EXTENDED_QUALITIES = frozenset({"6", "m6", "add9"})


def _is_bass_track(track: model.Track, ks: int) -> bool:
    memo_low = track.memo_text().lower()
    if "bass" in memo_low:
        return True
    pitches = []
    for m in track.measures:
        for ev in m:
            if ev[0] == model.PROGRAM and len(ev) > 2:
                if 32 <= (ev[2] & 0x7F) <= 39:
                    return True
            elif ev[0] < 0x80 and len(ev) >= 4 and ev[2] > 0 and ev[3] > 0:
                p = ev[0] + ks
                if 0 <= p < 128:
                    pitches.append(p)
    if len(pitches) >= 4:
        pitches.sort()
        if pitches[len(pitches) // 2] < 52:
            return True
    return False


def _resolve_measure_events(track: model.Track, mi: int) -> list:
    if not (0 <= mi < len(track.measures)):
        return []
    cur = mi
    hops = 0
    while 0 <= cur < len(track.measures) and hops < 32:
        m = track.measures[cur]
        if len(m) == 1 and m[0][0] == model.SAME_MEAS:
            tgt = m[0][1]
            if tgt == cur or not (0 <= tgt < len(track.measures)):
                return []
            cur = tgt
            hops += 1
            continue
        return m
    return []


def _diatonic_chords(key_signature: str) -> set[tuple[int, str]]:
    tonic, _pcs, is_minor = _key_tonic_and_mode(key_signature)
    if is_minor:
        triads = ((0, "m"), (2, "dim"), (3, ""), (5, "m"), (7, "m"), (8, ""), (10, ""))
        sevenths = ((0, "m7"), (2, "m7b5"), (3, "maj7"), (5, "m7"), (7, "m7"), (8, "maj7"), (10, "7"))
    else:
        triads = ((0, ""), (2, "m"), (4, "m"), (5, ""), (7, ""), (9, "m"), (11, "dim"))
        sevenths = ((0, "maj7"), (2, "m7"), (4, "m7"), (5, "maj7"), (7, "7"), (9, "m7"), (11, "m7b5"))
    out: set[tuple[int, str]] = set()
    for iv, q in triads + sevenths:
        out.add((_pitch_class(tonic + iv), q))
    return out


def _measure_split_tick(song: model.Song) -> int | None:
    nominal = model.nominal_measure_ticks(song)
    if nominal <= 1:
        return None
    beat_n = int(song.beat_n)
    if beat_n >= 2 and beat_n % 2 == 0:
        return nominal // 2
    if beat_n == 3:
        return (nominal * 2) // 3
    if beat_n == 5:
        return (nominal * 3) // 5
    return None


def _extract_window_features(
    track_meta: list[tuple[int, model.Track, int, bool]],
    mi: int,
    win_lo: int,
    win_hi: int,
    tb: int,
) -> dict:
    combined_hist = [0.0] * 12
    upper_hist = [0.0] * 12
    bass_hist = [0.0] * 12
    low_notes: list[tuple[int, int, float]] = []  # (pitch, pc, weight)

    for _ti, tr, ks, is_bass in track_meta:
        m = _resolve_measure_events(tr, mi)
        if not m:
            continue
        mult = 1.5 if is_bass else 1.0
        pos = 0
        for ev in m:
            if ev[0] < 0x80 and len(ev) >= 4 and ev[2] > 0 and ev[3] > 0:
                gt = int(ev[2])
                ov = max(0, min(pos + gt, win_hi) - max(pos, win_lo))
                if ov > 0:
                    p = ev[0] + ks
                    if 0 <= p < 128:
                        pc = _pitch_class(p)
                        w = (float(ov) / float(tb)) * (float(ev[3]) / 127.0)
                        combined_hist[pc] += w * mult
                        if is_bass:
                            bass_hist[pc] += w
                        else:
                            upper_hist[pc] += w
                        if p <= 55:
                            low_notes.append((p, pc, w))
            if ev[0] < 0xF5 and len(ev) > 1:
                pos += int(ev[1])

    bass_total = sum(bass_hist)
    if bass_total >= 0.05:
        bpc: int | None = max(range(12), key=lambda pc: bass_hist[pc])
        bass_clarity = bass_hist[bpc] / bass_total
    elif low_notes:
        min_p = min(ln[0] for ln in low_notes)
        cand_w: dict[int, float] = {}
        for p, pc, w in low_notes:
            if p <= min_p + 7:
                cand_w[pc] = cand_w.get(pc, 0.0) + w
        cw_total = sum(cand_w.values())
        bpc = max(cand_w, key=cand_w.get)  # type: ignore[arg-type]
        bass_clarity = (cand_w[bpc] / cw_total) if cw_total > 0 else 0.0
    else:
        bpc = None
        bass_clarity = 0.0

    return {
        "combined_hist": combined_hist,
        "upper_hist": upper_hist,
        "bass_hist": bass_hist,
        "bass_pc": bpc,
        "bass_clarity": bass_clarity,
        "total_w": sum(combined_hist),
        "upper_total": sum(upper_hist),
    }


_HYBRID_SLASH_QUALITIES = frozenset({"", "m", "maj7", "m7", "7"})


def _score_window(
    feat: dict,
    states: list[tuple[int, str, tuple[float, ...], frozenset[int], float, bool, bool]],
    scale_pcs: set[int],
    include_slash: bool,
) -> tuple[list[float], list[bool]]:
    hist = feat["combined_hist"]
    total_w = feat["total_w"]
    u_hist = feat["upper_hist"]
    u_total = feat["upper_total"]
    bpc = feat["bass_pc"]
    bass_clarity = feat["bass_clarity"]

    h_norm = math.sqrt(sum(x * x for x in hist)) or 1.0
    v_norm = [x / h_norm for x in hist]

    hybrid_ok = (
        include_slash
        and bpc is not None
        and bpc in scale_pcs
        and bass_clarity >= 0.60
        and u_total >= 0.25
    )
    if hybrid_ok:
        u_norm = math.sqrt(sum(x * x for x in u_hist)) or 1.0
        vu_norm = [x / u_norm for x in u_hist]
    else:
        vu_norm = []

    scores: list[float] = []
    hybrid_flags: list[bool] = []
    for root, qual, nvec, fpcs, pen, is_dia, in_scl in states:
        cos = sum(a * b for a, b in zip(v_norm, nvec))
        out_w = sum(hist[pc] for pc in range(12) if pc not in fpcs) / total_w
        sc_a = cos - 0.15 * out_w - pen
        if bpc is not None:
            if bpc == root:
                sc_a += 0.18
            elif bpc in fpcs:
                sc_a += 0.04
            else:
                sc_a -= 0.08
        if is_dia:
            sc_a += 0.08
        elif in_scl:
            sc_a += 0.04

        sc = sc_a
        is_hyb = False
        if hybrid_ok and bpc not in fpcs and is_dia and qual in _HYBRID_SLASH_QUALITIES:
            cos_u = sum(a * b for a, b in zip(vu_norm, nvec))
            out_u = sum(u_hist[pc] for pc in range(12) if pc not in fpcs) / u_total
            if cos_u >= 0.85 and out_u <= 0.15:
                sc_b = cos_u - 0.15 * out_u - pen + 0.08 + 0.12
                if sc_b > sc_a:
                    sc = sc_b
                    is_hyb = True

        scores.append(sc)
        hybrid_flags.append(is_hyb)
    return scores, hybrid_flags


def _format_segment_label(
    state: tuple[int, str, tuple[float, ...], frozenset[int], float, bool, bool],
    pc_names: list[str],
    bpc: int | None,
    bass_clarity: float,
    is_hybrid: bool,
    include_slash: bool,
) -> tuple[str, str, str, str | None]:
    root, qual, _nvec, fpcs, _pen, _is_dia, _in_scl = state
    root_name = pc_names[root]
    bass_name = pc_names[bpc] if bpc is not None else None
    lbl = f"{root_name}{qual}"
    if (
        include_slash
        and bpc is not None
        and bpc != root
        and bass_clarity >= 0.50
        and (bpc in fpcs or is_hybrid)
    ):
        lbl = f"{lbl}/{bass_name}"
    return lbl, root_name, qual, bass_name


def _confidence_from_scores(em_sc: list[float]) -> float:
    ranked = sorted(em_sc, reverse=True)
    top_sc = ranked[0]
    sec_sc = ranked[1] if len(ranked) > 1 else top_sc
    return max(0.0, min(1.0, (top_sc / 1.25) * 0.75 + min(1.0, max(0.0, (top_sc - sec_sc) * 3.0)) * 0.25))


def detect_song_chords(
    song: model.Song,
    *,
    start_meas: int = 0,
    end_meas: int | None = None,
    key_sig: str | None = None,
    tracks: list[int] | None = None,
    include_slash: bool = True,
    simple: bool = False,
    split_bars: str = "auto",
) -> dict:
    """Detect per-measure chords (with adaptive half-bar splits & slash chords).

    Separates upper-structure and bass pitch-class histograms to recognize both
    chord inversions (e.g. C/E, F#/A#) and hybrid non-chord-tone slash chords
    (e.g. B/C#, F/G), resolves 6th/add9 vs relative m7 ambiguity via bass note
    alignment and diatonic prior, and smooths the resulting segment sequence
    with lightweight Viterbi continuity.
    """
    split_mode = str(split_bars).strip().lower()
    if split_mode not in ("auto", "none", "half"):
        raise ValueError(f"invalid split_bars {split_bars!r} (expected 'auto'|'none'|'half')")

    tb = max(1, int(song.time_base))
    max_m = song.max_measures()
    if key_sig is not None:
        ref_key = parse_key_signature(key_sig)
    elif song.key != 0:
        ref_key = parse_key_signature(model.key_name(song.key))
    else:
        det = detect_song_key(song)
        ref_key = det[0] if (det is not None and det[1] >= 0.65) else "C"

    pc_names = names_for_key(ref_key)
    scale_pcs = scale_pitch_classes(ref_key)
    diatonic = _diatonic_chords(ref_key)

    if tracks is not None:
        cand_indices = [ti for ti in tracks if 0 <= ti < len(song.tracks)]
    else:
        cand_indices = [
            ti for ti, tr in enumerate(song.tracks)
            if not tr.muted and tr.ch_no != mt32gm.DRUM_CHANNEL
        ]

    track_meta: list[tuple[int, model.Track, int, bool]] = []
    bass_tracks_1based: list[int] = []
    for ti in cand_indices:
        tr = song.tracks[ti]
        if tr.key_shift & 0x80:
            ks = 0
        else:
            ks = song.play_bias + tr.key_shift - (0x80 if tr.key_shift >= 0x40 else 0)
        is_bass = _is_bass_track(tr, ks)
        if is_bass:
            bass_tracks_1based.append(ti + 1)
        track_meta.append((ti, tr, ks, is_bass))

    if max_m == 0:
        return {
            "key": ref_key,
            "start_meas": 1,
            "end_meas": 0,
            "simple": bool(simple),
            "include_slash": bool(include_slash),
            "split_bars": split_mode,
            "bass_tracks": bass_tracks_1based,
            "measures": [],
            "summary": {
                "top_chords": [],
                "progression": "",
                "non_empty_measures": 0,
                "split_measures": 0,
            },
        }

    sm = max(0, min(int(start_meas), max_m - 1))
    em = (max_m - 1) if end_meas is None else max(sm, min(int(end_meas), max_m - 1))

    active_tpls = [
        t for t in CHORD_TEMPLATES if not (simple and t[0] in _EXTENDED_QUALITIES)
    ]
    states: list[tuple[int, str, tuple[float, ...], frozenset[int], float, bool, bool]] = []
    for root in range(12):
        for qual, iv_w, pen in active_tpls:
            vec = [0.0] * 12
            pcs_set = set()
            for iv, wt in iv_w.items():
                pc = (root + iv) % 12
                vec[pc] = wt
                pcs_set.add(pc)
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            nvec = tuple(v / norm for v in vec)
            fpcs = frozenset(pcs_set)
            is_dia = (root, qual) in diatonic
            in_scl = fpcs.issubset(scale_pcs)
            states.append((root, qual, nvec, fpcs, pen, is_dia, in_scl))

    nominal = model.nominal_measure_ticks(song)
    split_tick = _measure_split_tick(song)
    beats_per_bar = float(nominal) / float(tb)
    split_beat = (float(split_tick) / float(tb)) if split_tick is not None else None
    n_states = len(states)

    # Build per-bar segment proposals and flatten them for Viterbi smoothing.
    # Each bar record is None (empty) or a dict with whole-bar info + segment indices.
    bar_records: list[dict | None] = []
    flat_segs: list[dict | None] = []

    for mi in range(sm, em + 1):
        feat_w = _extract_window_features(track_meta, mi, 0, nominal, tb)
        if feat_w["total_w"] < 0.15:
            bar_records.append(None)
            flat_segs.append(None)  # Break continuity across empty N.C. bars.
            continue

        sc_w, hy_w = _score_window(feat_w, states, scale_pcs, include_slash)
        do_split = False
        feat_1 = feat_2 = None
        sc_1 = sc_2 = hy_1 = hy_2 = None

        if split_mode != "none" and split_tick is not None and split_beat is not None:
            feat_1 = _extract_window_features(track_meta, mi, 0, split_tick, tb)
            feat_2 = _extract_window_features(track_meta, mi, split_tick, nominal, tb)
            has_notes = (
                (feat_1["total_w"] > 0.0 and feat_2["total_w"] > 0.0)
                if split_mode == "half"
                else (feat_1["total_w"] >= 0.15 and feat_2["total_w"] >= 0.15)
            )
            if has_notes:
                sc_1, hy_1 = _score_window(feat_1, states, scale_pcs, include_slash)
                sc_2, hy_2 = _score_window(feat_2, states, scale_pcs, include_slash)
                if split_mode == "half":
                    do_split = True
                else:
                    si_w = max(range(n_states), key=lambda i: sc_w[i])
                    si_1 = max(range(n_states), key=lambda i: sc_1[i])
                    si_2 = max(range(n_states), key=lambda i: sc_2[i])
                    lbl_1 = _format_segment_label(
                        states[si_1], pc_names, feat_1["bass_pc"],
                        feat_1["bass_clarity"], hy_1[si_1], include_slash,
                    )[0]
                    lbl_2 = _format_segment_label(
                        states[si_2], pc_names, feat_2["bass_pc"],
                        feat_2["bass_clarity"], hy_2[si_2], include_slash,
                    )[0]
                    if lbl_1 != lbl_2:
                        tw = feat_1["total_w"] + feat_2["total_w"]
                        s_split = (feat_1["total_w"] * sc_1[si_1] + feat_2["total_w"] * sc_2[si_2]) / tw
                        margin = 0.03 if feat_1["bass_pc"] != feat_2["bass_pc"] else 0.08
                        if s_split >= sc_w[si_w] + margin:
                            do_split = True

        seg_indices: list[int] = []
        if do_split and feat_1 is not None and feat_2 is not None and sc_1 is not None and sc_2 is not None and hy_1 is not None and hy_2 is not None and split_beat is not None:
            seg_indices.append(len(flat_segs))
            flat_segs.append({
                "start_beat": 0.0,
                "end_beat": split_beat,
                "scores": sc_1,
                "hybrid": hy_1,
                "bass_pc": feat_1["bass_pc"],
                "bass_clarity": feat_1["bass_clarity"],
            })
            seg_indices.append(len(flat_segs))
            flat_segs.append({
                "start_beat": split_beat,
                "end_beat": beats_per_bar,
                "scores": sc_2,
                "hybrid": hy_2,
                "bass_pc": feat_2["bass_pc"],
                "bass_clarity": feat_2["bass_clarity"],
            })
        else:
            seg_indices.append(len(flat_segs))
            flat_segs.append({
                "start_beat": 0.0,
                "end_beat": beats_per_bar,
                "scores": sc_w,
                "hybrid": hy_w,
                "bass_pc": feat_w["bass_pc"],
                "bass_clarity": feat_w["bass_clarity"],
            })

        bar_records.append({
            "meas": mi + 1,
            "whole_scores": sc_w,
            "whole_hybrid": hy_w,
            "whole_bass_pc": feat_w["bass_pc"],
            "whole_bass_clarity": feat_w["bass_clarity"],
            "seg_indices": seg_indices,
        })

    # Lightweight Viterbi continuity smoothing (+0.025 bonus for staying on same chord).
    n_flat = len(flat_segs)
    stay_bonus = 0.025
    chosen_idx: list[int | None] = [None] * n_flat
    prev_dp: list[float] | None = None
    backptrs: list[list[int]] = []

    for fi in range(n_flat):
        seg = flat_segs[fi]
        if seg is None:
            prev_dp = None
            backptrs.append([])
            continue
        em_sc = seg["scores"]
        if prev_dp is None:
            prev_dp = list(em_sc)
            backptrs.append([-1] * n_states)
        else:
            best_prev = max(prev_dp)
            best_prev_i = prev_dp.index(best_prev)
            cur_dp = [0.0] * n_states
            bp = [0] * n_states
            for s in range(n_states):
                stay_v = prev_dp[s] + stay_bonus
                if stay_v >= best_prev:
                    cur_dp[s] = em_sc[s] + stay_v
                    bp[s] = s
                else:
                    cur_dp[s] = em_sc[s] + best_prev
                    bp[s] = best_prev_i
            prev_dp = cur_dp
            backptrs.append(bp)

        if fi == n_flat - 1 or flat_segs[fi + 1] is None:
            cur_s = prev_dp.index(max(prev_dp))
            k = fi
            while k >= 0 and flat_segs[k] is not None:
                chosen_idx[k] = cur_s
                cur_s = backptrs[k][cur_s]
                k -= 1
                if cur_s < 0:
                    break

    measures_out: list[dict] = []
    counts: dict[str, int] = {}
    prog_labels: list[str] = []
    non_empty_measures = 0
    split_measures = 0

    for bi, rec in enumerate(bar_records):
        mi = sm + bi
        if rec is None:
            measures_out.append({
                "meas": mi + 1,
                "chord": "N.C.",
                "root": None,
                "quality": None,
                "bass": None,
                "confidence": 0.0,
                "alternatives": [],
                "segments": [],
            })
            continue

        segs_out: list[dict] = []
        primary_si: int | None = None
        for fi in rec["seg_indices"]:
            seg = flat_segs[fi]
            si = chosen_idx[fi]
            if seg is None or si is None:
                continue
            if primary_si is None:
                primary_si = si
            lbl, root_name, qual, bass_name = _format_segment_label(
                states[si], pc_names, seg["bass_pc"],
                seg["bass_clarity"], seg["hybrid"][si], include_slash,
            )
            segs_out.append({
                "start_beat": round(seg["start_beat"], 3),
                "end_beat": round(seg["end_beat"], 3),
                "chord": lbl,
                "root": root_name,
                "quality": qual,
                "bass": bass_name,
                "confidence": round(_confidence_from_scores(seg["scores"]), 4),
            })

        if not segs_out or primary_si is None:
            measures_out.append({
                "meas": mi + 1,
                "chord": "N.C.",
                "root": None,
                "quality": None,
                "bass": None,
                "confidence": 0.0,
                "alternatives": [],
                "segments": [],
            })
            continue

        # Merge split segments back if Viterbi smoothing produced identical labels.
        if len(segs_out) == 2 and segs_out[0]["chord"] == segs_out[1]["chord"]:
            segs_out = [{
                "start_beat": 0.0,
                "end_beat": round(beats_per_bar, 3),
                "chord": segs_out[0]["chord"],
                "root": segs_out[0]["root"],
                "quality": segs_out[0]["quality"],
                "bass": segs_out[0]["bass"],
                "confidence": round(_confidence_from_scores(rec["whole_scores"]), 4),
            }]

        non_empty_measures += 1
        if len(segs_out) >= 2:
            split_measures += 1
            chord_label = f"{segs_out[0]['chord']} -> {segs_out[1]['chord']}"
            conf_val = round((segs_out[0]["confidence"] + segs_out[1]["confidence"]) / 2.0, 4)
        else:
            chord_label = segs_out[0]["chord"]
            conf_val = segs_out[0]["confidence"]

        whole_sc = rec["whole_scores"]
        ranked = sorted(range(n_states), key=lambda idx: whole_sc[idx], reverse=True)
        alts: list[str] = []
        for r_i in ranked:
            if r_i == primary_si:
                continue
            r_lbl = f"{pc_names[states[r_i][0]]}{states[r_i][1]}"
            if r_lbl != segs_out[0]["chord"] and r_lbl not in alts:
                alts.append(r_lbl)
            if len(alts) >= 2:
                break

        for sg in segs_out:
            counts[sg["chord"]] = counts.get(sg["chord"], 0) + 1
            prog_labels.append(sg["chord"])

        measures_out.append({
            "meas": mi + 1,
            "chord": chord_label,
            "root": segs_out[0]["root"],
            "quality": segs_out[0]["quality"],
            "bass": segs_out[0]["bass"],
            "confidence": conf_val,
            "alternatives": alts,
            "segments": segs_out,
        })

    top_chords = [
        {"chord": c, "count": cnt}
        for c, cnt in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:8]
    ]
    compact_prog: list[str] = []
    for lbl in prog_labels:
        if not compact_prog or compact_prog[-1] != lbl:
            compact_prog.append(lbl)
    return {
        "key": ref_key,
        "start_meas": sm + 1,
        "end_meas": em + 1,
        "simple": bool(simple),
        "include_slash": bool(include_slash),
        "split_bars": split_mode,
        "bass_tracks": bass_tracks_1based,
        "measures": measures_out,
        "summary": {
            "top_chords": top_chords,
            "progression": " - ".join(compact_prog[:16]),
            "non_empty_measures": non_empty_measures,
            "split_measures": split_measures,
        },
    }


def compare_midi_takes(
    song: model.Song,
    track_a_idx: int,
    track_b_idx: int,
    *,
    start_meas: int = 0,
    end_meas: int | None = None,
    key_sig: str | None = None,
) -> dict:
    """Compare two MIDI tracks measure-by-measure using scale purity and short artifacts."""
    if not (0 <= track_a_idx < len(song.tracks)):
        raise ValueError(f"track_a out of range: {track_a_idx}")
    if not (0 <= track_b_idx < len(song.tracks)):
        raise ValueError(f"track_b out of range: {track_b_idx}")

    if key_sig is not None:
        ref_key = parse_key_signature(key_sig)
    elif song.key != 0:
        ref_key = parse_key_signature(model.key_name(song.key))
    else:
        det = detect_song_key(song)
        ref_key = det[0] if (det is not None and det[1] >= 0.5) else "C"

    tr_a = song.tracks[track_a_idx]
    tr_b = song.tracks[track_b_idx]
    max_m = max(1, len(tr_a.measures), len(tr_b.measures))
    sm = max(0, min(int(start_meas), max_m - 1))
    em = (max_m - 1) if end_meas is None else max(sm, min(int(end_meas), max_m - 1))
    is_drums = (tr_a.ch_no == mt32gm.DRUM_CHANNEL and tr_b.ch_no == mt32gm.DRUM_CHANNEL)

    measures_out: list[dict] = []
    a_wins = b_wins = ties = 0
    for mi in range(sm, em + 1):
        ma = tr_a.measures[mi] if mi < len(tr_a.measures) else []
        mb = tr_b.measures[mi] if mi < len(tr_b.measures) else []
        qa = analyze_measures_quality([ma], time_base=song.time_base, is_drums=is_drums, reference_key=ref_key)
        qb = analyze_measures_quality([mb], time_base=song.time_base, is_drums=is_drums, reference_key=ref_key)
        na, nb = qa["note_count"], qb["note_count"]
        oosa = qa["out_of_scale_ratio"]
        oosb = qb["out_of_scale_ratio"]
        sa, sb = qa["short_note_count"], qb["short_note_count"]

        if na == 0 and nb > 0:
            rec, reason = "B", "active notes"
        elif nb == 0 and na > 0:
            rec, reason = "A", "active notes"
        elif na == 0 and nb == 0:
            rec, reason = "tie", "both empty"
        elif (oosa is not None and oosb is not None) and abs(oosa - oosb) >= 0.03:
            rec = "A" if oosa < oosb else "B"
            reason = "fewer out-of-scale notes"
        elif sa != sb:
            rec = "A" if sa < sb else "B"
            reason = "fewer short artifacts"
        else:
            rec, reason = "tie", "similar quality"

        if rec == "A":
            a_wins += 1
        elif rec == "B":
            b_wins += 1
        else:
            ties += 1
        measures_out.append({
            "meas": mi + 1,
            "recommended": rec,
            "reason": reason,
            "notes_a": na,
            "notes_b": nb,
            "out_of_scale_rate_a": oosa,
            "out_of_scale_rate_b": oosb,
            "short_notes_a": sa,
            "short_notes_b": sb,
        })

    return {
        "key": ref_key,
        "track_a": track_a_idx + 1,
        "track_b": track_b_idx + 1,
        "start_meas": sm + 1,
        "end_meas": em + 1,
        "measures": measures_out,
        "summary": {
            "a_wins": a_wins,
            "b_wins": b_wins,
            "ties": ties,
            "total": len(measures_out),
        },
    }

"""AI accompaniment generation and reharmonization via Gemini (Interactions API).

Uses rcm98.theory.format_measure_compact to feed compact symbolic context to
Gemini and enforces structured JSON output matching REVISION_SCHEMA.  All note
output is validated and converted back to ST/GT measure events preserving the
song's nominal measure length (ΣST invariance).

The `google-genai` SDK is imported lazily and `GEMINI_API_KEY` is only needed
for live calls, so the sequencer and offline prompt export work without it.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field

from . import model, mt32gm, theory
from .instnames import GM_NAMES

DEFAULT_MODEL = os.environ.get("RCM98_GEMINI_MODEL", "gemini-helium")
DEFAULT_TIMEOUT = float(os.environ.get("RCM98_GEMINI_TIMEOUT", "180"))
DEFAULT_THINKING = os.environ.get("RCM98_GEMINI_THINKING", "low")
DEFAULT_PROMPT_FILE = "rcm98_ai_prompt.txt"
DEFAULT_RESULT_FILE = "rcm98_ai_result.json"
MAX_BAR_CHARS = 240
MAX_PROMPT_CHARS = 4500

SYSTEM_INSTRUCTION = """You are an expert MIDI arranger and music theory assistant for an RCM98-style step sequencer.
Return ONLY valid JSON matching the requested schema. No markdown fences.

Musical rules:
- Use MIDI pitch numbers (0-127, where 60 = C4) and velocities (1-127).
- Use 0-based quarter-note beats within each measure (`startBeat` in [0, beatsPerBar)).
- Every measure in your output must use the 1-based measure `index` requested.
- Carry the generated phrase through to a coherent musical conclusion with proper cadential resolution; never stop awkwardly mid-phrase.
- For bass lines, stay mainly in MIDI 28-55 and lock with the harmonic rhythm.
- For chord backing / pads, voice-lead smoothly (avoid unnecessary jumps).
- For drum tracks (CH 10), use General MIDI drum notes (36=Bass Drum, 38=Snare, 42=Closed Hi-Hat, 46=Open Hi-Hat, 49=Crash, 51=Ride).
- Keep `explanation` concise (1-2 short sentences, suitable for an 80-column terminal)."""

REVISION_SCHEMA = {
    "type": "object",
    "required": ["title", "explanation", "measures"],
    "properties": {
        "title": {"type": "string"},
        "explanation": {"type": "string"},
        "measures": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["index", "notes"],
                "properties": {
                    "index": {"type": "integer"},
                    "notes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": [
                                "pitch", "startBeat", "durationBeats", "velocity"
                            ],
                            "properties": {
                                "pitch": {"type": "integer"},
                                "startBeat": {"type": "number"},
                                "durationBeats": {"type": "number"},
                                "velocity": {"type": "integer"},
                            },
                        },
                    },
                },
            },
        },
    },
}


@dataclass
class AiRevision:
    title: str
    explanation: str
    measures: list = field(default_factory=list)  # [{"index": int, "notes": [...]}]


def _beats_per_bar(song: model.Song) -> float:
    return song.beat_n * 4.0 / max(1, song.beat_d)


def _track_summary(song: model.Song, ti: int) -> str:
    tr = song.tracks[ti]
    ch = "OFF" if tr.midi_ch < 0 else str(tr.ch_no + 1)
    memo = tr.memo_text() or f"Track {ti + 1}"
    prg = ""
    for m in tr.measures:
        for ev in m:
            if ev[0] == model.PROGRAM and len(ev) > 2:
                p = ev[2] & 0x7F
                if tr.ch_no == mt32gm.DRUM_CHANNEL:
                    prg = f", PRG {p} Drums"
                else:
                    prg = f", PRG {p} {GM_NAMES[p]}"
                break
        if prg:
            break
    return f"TRK{ti + 1} [{memo}] (CH{ch}{prg})"


def build_context_prompt(song: model.Song, mode: str,
                         start_meas: int, end_meas: int,
                         target_track_idx: int,
                         instruction: str = "") -> str:
    """Build a compact symbolic prompt using theory.format_measure_compact.

    `start_meas` and `end_meas` are 0-based inclusive measure indices.
    """
    a, b = sorted((max(0, start_meas), max(0, end_meas)))
    bpb = _beats_per_bar(song)
    key_str = model.key_name(song.key)
    det = theory.detect_song_key(song)
    if det is not None:
        dkey, dscore = det
        key_info = (f"{key_str} (detected: {dkey}, r={dscore:.2f})"
                    if dkey != key_str else f"{key_str} (r={dscore:.2f})")
    else:
        key_info = key_str

    title = song.title_text() or "UNTITLED"
    lines = [
        f'Song: "{title}" | Tempo: {song.tempo} BPM | '
        f'TimeSig: {song.beat_n}/{song.beat_d} ({bpb:g} beats/bar) | '
        f'Key: {key_info}',
        f'Target Range: Meas {a + 1}-{b + 1} ({b - a + 1} bars)',
        "",
        "Reference tracks (compact note@startBeat:durationBeats vVelocity):",
    ]

    ref_count = 0
    for ti, tr in enumerate(song.tracks):
        if ti == target_track_idx and mode == "accompaniment":
            continue
        bar_lines = []
        for mi in range(a, b + 1):
            if mi >= len(tr.measures):
                continue
            compact = theory.format_measure_compact(song, tr, mi)
            if compact != "(empty)":
                if len(compact) > MAX_BAR_CHARS:
                    cut = compact.rfind(",", 0, MAX_BAR_CHARS)
                    compact = compact[:cut if cut > 0 else MAX_BAR_CHARS] + ", ..."
                bar_lines.append(f"  Bar {mi + 1}: {compact}")
        if bar_lines:
            lines.append(f"- {_track_summary(song, ti)}:")
            lines.extend(bar_lines)
            ref_count += 1
            if ref_count >= 4:
                break
            if sum(len(x) + 1 for x in lines) >= MAX_PROMPT_CHARS:
                lines.append("  (additional tracks truncated for speed)")
                break

    if ref_count == 0:
        lines.append("  (no reference notes in this range)")

    target_desc = _track_summary(song, target_track_idx)
    lines.append("")
    if mode == "accompaniment":
        style = instruction.strip() or "walking bass line"
        lines.append(f"Task: Generate an accompaniment part ({style}) "
                     f"for Meas {a + 1}-{b + 1}, complementing the reference tracks.")
    elif mode == "reharmonize":
        style = instruction.strip() or "jazzy reharmonization with 7th and 9th tensions"
        lines.append(f"Task: Reharmonize {target_desc} over Meas {a + 1}-{b + 1} "
                     f"using style: {style}. Return the complete revised notes.")
    elif mode == "continue":
        style = instruction.strip() or "natural melodic/harmonic continuation resolving to the tonic"
        out_start = b + 2
        out_end = b + 1 + (b - a + 1)
        lines.append(f"Task: Continue after Meas {a + 1}-{b + 1} by generating "
                     f"new Meas {out_start}-{out_end} ({style}).")
    else:
        task = instruction.strip() or "Generate musical material matching the song."
        lines.append(f"Task ({target_desc}, Meas {a + 1}-{b + 1}): {task}")

    lines.append(
        "Return JSON with keys: title, explanation, measures=[{index, notes:[{pitch,startBeat,durationBeats,velocity}]}]."
    )
    return "\n".join(lines)


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    return t


def parse_revision_text(text: str, song: model.Song) -> AiRevision:
    """Parse an AiRevision JSON object from raw text or CLI output.

    Tolerates markdown code fences and brief leading/trailing prose emitted
    by agent CLIs by locating the outermost JSON object braces when direct
    JSON parsing fails.
    """
    cleaned = _strip_fence(text or "")
    if not cleaned:
        raise ValueError("AI output is empty")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("No JSON object found in AI output")
        parsed = json.loads(cleaned[start:end + 1])
    # Support agy --output-format json --json-schema envelope
    if isinstance(parsed, dict) and "measures" not in parsed:
        if isinstance(parsed.get("structured_output"), dict):
            parsed = parsed["structured_output"]
        elif isinstance(parsed.get("response"), str) and parsed["response"].strip():
            return parse_revision_text(parsed["response"], song)
    return validate_revision(parsed, song)


def load_revision_json(path: str, song: model.Song) -> AiRevision:
    """Load and validate an AiRevision JSON file (workflow A)."""
    with open(path, "r", encoding="utf-8") as fh:
        return parse_revision_text(fh.read(), song)


def validate_revision(raw_obj: dict, song: model.Song) -> AiRevision:
    """Validate parsed JSON into an AiRevision, clamping numeric bounds safely."""
    if not isinstance(raw_obj, dict):
        raise ValueError("AI response must be a JSON object")
    title = str(raw_obj.get("title") or "AI Part").strip()[:64]
    explanation = str(raw_obj.get("explanation") or "").strip()
    measures_raw = raw_obj.get("measures")
    if not isinstance(measures_raw, list) or not measures_raw:
        raise ValueError("AI response contains no measures")

    bpb = _beats_per_bar(song)
    cleaned_measures = []
    for item in measures_raw:
        if not isinstance(item, dict):
            raise ValueError("Each measure entry must be an object")
        idx = int(item.get("index", 1))
        notes_raw = item.get("notes", [])
        if not isinstance(notes_raw, list):
            raise ValueError(f"Measure {idx} notes must be a list")
        notes = []
        for n in notes_raw:
            if not isinstance(n, dict):
                continue
            pitch = int(n["pitch"])
            vel = int(n.get("velocity", 90))
            sb = float(n["startBeat"])
            db = float(n["durationBeats"])
            if not (0 <= pitch <= 127):
                continue
            if vel <= 0:
                continue
            vel = min(127, vel)
            if sb < 0 or sb >= bpb + 1e-6:
                continue
            if db <= 0:
                continue
            sb = min(sb, max(0.0, bpb - 1e-3))
            notes.append({
                "pitch": pitch,
                "startBeat": sb,
                "durationBeats": db,
                "velocity": vel,
            })
        notes.sort(key=lambda x: (x["startBeat"], x["pitch"]))
        cleaned_measures.append({"index": idx, "notes": notes})
    return AiRevision(title=title, explanation=explanation, measures=cleaned_measures)


def notes_to_rcm_measure(song: model.Song, notes: list) -> list:
    """Convert beat-based AI notes into an RCM98 ST/GT event list whose
    total ST equals model.nominal_measure_ticks(song)."""
    tb = max(1, song.time_base)
    nominal = model.nominal_measure_ticks(song)
    limit = model.field_limit(song)
    if not notes:
        return [(60, min(nominal, limit), 0, 0)]

    tick_items = []
    for n in notes:
        pos = max(0, min(nominal - 1, int(round(n["startBeat"] * tb))))
        gt = max(1, min(limit, int(round(n["durationBeats"] * tb))))
        pitch = max(0, min(127, int(n["pitch"])))
        vel = max(1, min(127, int(n["velocity"])))
        tick_items.append((pos, pitch, gt, vel))
    tick_items.sort(key=lambda it: (it[0], it[1]))

    events = []
    # Leading rest before first note
    if tick_items[0][0] > 0:
        events.append((60, min(tick_items[0][0], limit), 0, 0))

    for i, (pos, pitch, gt, vel) in enumerate(tick_items):
        nxt = tick_items[i + 1][0] if i + 1 < len(tick_items) else nominal
        st = max(0, min(limit, nxt - pos))
        events.append((pitch, st, gt, vel))
    return events


def find_empty_track(song: model.Song) -> int | None:
    """Return index of the first track with no sounding events, else None."""
    for i, tr in enumerate(song.tracks):
        has_note = any(
            ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0
            for m in tr.measures for ev in m
        )
        if not has_note:
            return i
    return None


def merge_notes_with_controls(song: model.Song, orig_measure: list,
                              notes: list) -> list:
    """Build an RCM98 measure combining AI `notes` with all non-note events
    (PROGRAM, CONTROL, PITCH, TEMPO, BANK_PRG, SysEx, COMMENT, etc.) from
    `orig_measure` at their original tick positions.

    Same-tick ordering places control events before note events so program
    changes and CC values take effect before the note sounds.  Total ST
    matches max(nominal, orig_total).
    """
    nominal = model.nominal_measure_ticks(song)
    orig_total = model.measure_ticks(orig_measure)
    total = max(nominal, orig_total)
    tb = max(1, song.time_base)
    limit = model.field_limit(song)

    items = []  # (pos, kind_order, seq, event)  kind_order: 0=control, 1=note
    pos = 0
    seq = 0
    for ev in orig_measure:
        if ev[0] >= 0x80 and ev[0] not in (model.MEAS_END, model.TRACK_END):
            items.append((pos, 0, seq, tuple(ev)))
            seq += 1
        pos += model.effective_st(ev)

    for n in notes:
        npos = max(0, min(total - 1, int(round(n["startBeat"] * tb))))
        gt = max(1, min(limit, int(round(n["durationBeats"] * tb))))
        pitch = max(0, min(127, int(n["pitch"])))
        vel = max(1, min(127, int(n["velocity"])))
        items.append((npos, 1, seq, (pitch, 0, gt, vel)))
        seq += 1

    if not items:
        return [(60, min(total, limit), 0, 0)]

    items.sort(key=lambda it: (it[0], it[1], it[2]))
    events = []
    if items[0][0] > 0:
        events.append((60, min(items[0][0], limit), 0, 0))

    for i, (ipos, _ko, _seq, ev) in enumerate(items):
        nxt = items[i + 1][0] if i + 1 < len(items) else total
        st = max(0, min(limit, nxt - ipos))
        if ev[0] in (model.MUSIC_KEY, model.COMMENT, model.SAME_MEAS,
                     model.LOOP_START, model.LOOP_END):
            events.append(ev)
        elif len(ev) > 1 and model.effective_st(ev) == ev[1]:
            events.append(ev[:1] + (st,) + ev[2:])
        else:
            events.append(ev)
    return events


def _initial_setup_events(src_track: model.Track, up_to_meas: int) -> list:
    """Collect initial PROGRAM/BANK_PRG/CONTROL events (at tick 0 / before
    target notes) so a reharmonized copy on an empty track keeps its tone."""
    seen_prg = False
    seen_ccs = set()
    setup = []
    for mi in range(min(up_to_meas + 1, len(src_track.measures))):
        for ev in src_track.measures[mi]:
            cmd = ev[0]
            if cmd in (model.PROGRAM, model.BANK_PRG, model.BANK_PRG_L):
                if not seen_prg:
                    setup.append((cmd, 0) + ev[2:])
                    seen_prg = True
            elif cmd == model.CONTROL and len(ev) > 3:
                cc = ev[2]
                if cc in (0, 7, 10, 11, 32, 91, 93) and cc not in seen_ccs:
                    setup.append((cmd, 0, cc, ev[3]))
                    seen_ccs.add(cc)
    return setup


def apply_revision(song: model.Song, revision: AiRevision,
                   target_track_idx: int,
                   preserve_controls: bool = True,
                   source_track_idx: int | None = None) -> tuple[int, int]:
    """Write `revision.measures` into `song.tracks[target_track_idx]`.

    When `preserve_controls=True` (default), all existing non-note events
    (PROGRAM, CONTROL, PITCH, TEMPO, BANK_PRG, SysEx, COMMENT, etc.) in each
    overwritten measure are preserved at their original tick positions.

    When copying to an empty track (`source_track_idx` differs from
    `target_track_idx`), the source track's MIDI channel and initial tone/CC
    setup events are cloned so the preview sounds with the intended instrument.
    """
    tr = song.tracks[target_track_idx]
    is_new_copy = (source_track_idx is not None
                   and source_track_idx != target_track_idx)
    if is_new_copy:
        src = song.tracks[source_track_idx]
        tr.midi_ch = src.midi_ch
        first_mi = max(0, revision.measures[0]["index"] - 1) if revision.measures else 0
        setup_evs = _initial_setup_events(src, first_mi)
    else:
        setup_evs = []

    written = 0
    total_notes = 0
    for idx_in_rev, item in enumerate(revision.measures):
        mi = max(0, item["index"] - 1)
        while len(tr.measures) <= mi:
            tr.measures.append([])
        if preserve_controls and not is_new_copy:
            tr.measures[mi] = merge_notes_with_controls(
                song, tr.measures[mi], item["notes"])
        elif idx_in_rev == 0 and setup_evs:
            tr.measures[mi] = merge_notes_with_controls(
                song, setup_evs, item["notes"])
        else:
            tr.measures[mi] = notes_to_rcm_measure(song, item["notes"])
        written += 1
        total_notes += len(item["notes"])
    model.rebuild_extracted(tr)
    return written, total_notes


def preview_lines(song: model.Song, revision: AiRevision) -> list[str]:
    """Short terminal-friendly preview lines for an AiRevision."""
    ks = model.key_name(song.key)
    out = [
        f"Title: {revision.title}",
        f"Info:  {revision.explanation}" if revision.explanation else "Info:  (none)",
        "",
    ]
    for item in revision.measures:
        notes = item["notes"]
        if not notes:
            out.append(f"  Bar {item['index']:>3}: (empty)")
            continue
        toks = [
            f"{theory.pitch_label(n['pitch'], ks)}@{n['startBeat']:g}:{n['durationBeats']:g}"
            for n in notes[:10]
        ]
        more = f" (+{len(notes) - 10})" if len(notes) > 10 else ""
        out.append(f"  Bar {item['index']:>3}: " + ", ".join(toks) + more)
    return out


def save_prompt(prompt: str, dest_path: str) -> str:
    """Save the generated context prompt to disk for offline/manual LLM use."""
    full = f"=== SYSTEM ===\n{SYSTEM_INSTRUCTION}\n\n=== USER ===\n{prompt}\n"
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    with open(dest_path, "w", encoding="utf-8") as fh:
        fh.write(full)
    return dest_path


def _extract_model_output_texts(step) -> list[str]:
    """Extract text chunks from a ModelOutputStep (object or dict)."""
    stype = getattr(step, "type", None)
    if stype is None and isinstance(step, dict):
        stype = step.get("type")
    if stype != "model_output":
        return []
    content = getattr(step, "content", None)
    if content is None and isinstance(step, dict):
        content = step.get("content")
    if not content:
        return []
    out = []
    for item in content:
        itype = getattr(item, "type", None)
        if itype is None and isinstance(item, dict):
            itype = item.get("type")
        if itype == "text":
            txt = getattr(item, "text", None)
            if txt is None and isinstance(item, dict):
                txt = item.get("text")
            if txt:
                out.append(str(txt))
    return out


def _extract_stream_text(result, on_progress=None) -> str:
    """Read text from either a streamed Interaction event iterator or a
    non-streamed Interaction response object."""
    if hasattr(result, "output_text"):
        txt = getattr(result, "output_text", None) or ""
        if on_progress and txt:
            on_progress(len(txt))
        return txt
    parts = []
    total = 0
    seen_events = []
    status_seen = []

    def add(chunk: str):
        nonlocal total
        if chunk:
            parts.append(chunk)
            total += len(chunk)
            if on_progress:
                on_progress(total)

    for ev in result:
        etype = getattr(ev, "event_type", None)
        if etype:
            seen_events.append(str(etype))
        if etype == "error":
            err = getattr(ev, "error", None)
            raise RuntimeError(f"Gemini stream error: {err}")
        if etype == "interaction.status_update":
            st = getattr(ev, "status", None)
            if st:
                status_seen.append(str(st))
        elif etype == "step.start":
            step = getattr(ev, "step", None)
            stype = getattr(step, "type", None)
            if stype:
                seen_events.append(f"step:{stype}")
            for txt in _extract_model_output_texts(step):
                add(txt)
        elif etype == "step.delta":
            delta = getattr(ev, "delta", None)
            if getattr(delta, "type", None) == "text":
                add(getattr(delta, "text", None) or "")
        elif etype == "interaction.completed":
            inter = getattr(ev, "interaction", None)
            st = getattr(inter, "status", None)
            if st:
                status_seen.append(f"final:{st}")
            if not parts and inter is not None:
                txt = getattr(inter, "output_text", None) or ""
                if txt:
                    add(txt)
                else:
                    for step in getattr(inter, "steps", None) or []:
                        for stxt in _extract_model_output_texts(step):
                            add(stxt)
    text = "".join(parts)
    if not text.strip():
        summary = ", ".join(seen_events[-12:]) or "no events"
        st_sum = ", ".join(status_seen[-6:]) or "unknown"
        raise RuntimeError(
            f"Gemini returned an empty response (status=[{st_sum}], events=[{summary}])"
        )
    return text


def generate_with_gemini(prompt: str, song: model.Song,
                         model_name: str | None = None,
                         api_key: str | None = None,
                         timeout: float | None = None,
                         on_progress=None) -> AiRevision:
    """Call the Gemini Interactions API with streaming structured JSON output."""
    key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set (use option 5 to export prompt offline)"
        )
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError("google-genai is not installed in .venv") from exc

    use_timeout = DEFAULT_TIMEOUT if timeout is None else float(timeout)
    try:
        client = genai.Client(
            api_key=key,
            http_options={"retry_options": {"attempts": 2}},
        )
    except TypeError:
        client = genai.Client(api_key=key)
    kwargs = {
        "model": model_name or DEFAULT_MODEL,
        "system_instruction": SYSTEM_INSTRUCTION,
        "input": prompt,
        "store": False,
        "stream": True,
        "timeout": use_timeout,
        "automatic_continuation": False,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": REVISION_SCHEMA,
        },
    }
    if DEFAULT_THINKING:
        kwargs["generation_config"] = {"thinking_level": DEFAULT_THINKING}
    result = client.interactions.create(**kwargs)
    text = _extract_stream_text(result, on_progress=on_progress)
    if not text.strip():
        raise RuntimeError("Gemini returned an empty response")
    return parse_revision_text(text, song)


def generate_with_cmd(prompt: str, song: model.Song,
                      cmd_str: str | None = None,
                      timeout: float | None = None,
                      on_progress=None,
                      cancel_event=None) -> AiRevision:
    """Run an external CLI / local AI agent via stdin -> stdout (workflow B).

    Example RCM98_AI_CMD values:
      claude -p
      ollama run gemma4:e4b
    """
    raw_cmd = cmd_str if cmd_str is not None else os.environ.get("RCM98_AI_CMD", "")
    raw_cmd = raw_cmd.strip()
    if not raw_cmd:
        raise RuntimeError("RCM98_AI_CMD is not set")
    argv = shlex.split(raw_cmd)
    if not argv:
        raise RuntimeError("RCM98_AI_CMD is empty")

    use_timeout = DEFAULT_TIMEOUT if timeout is None else float(timeout)
    full_input = f"{SYSTEM_INSTRUCTION}\n\n{prompt}\n"
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    deadline = time.monotonic() + use_timeout
    try:
        assert proc.stdin is not None
        proc.stdin.write(full_input)
        proc.stdin.close()
    except OSError:
        pass

    chunks: list[str] = []
    total = 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise RuntimeError("AI command cancelled")
        if time.monotonic() > deadline:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise RuntimeError(f"AI command timed out after {use_timeout:.0f}s")
        # Read small chunks incrementally so progress & cancellation stay responsive.
        if proc.stdout is not None:
            buf = proc.stdout.read(256) if proc.poll() is not None else _read_nonblock(proc.stdout)
            if buf:
                chunks.append(buf)
                total += len(buf)
                if on_progress:
                    on_progress(total)
                continue
        if proc.poll() is not None:
            if proc.stdout is not None:
                rem = proc.stdout.read()
                if rem:
                    chunks.append(rem)
                    total += len(rem)
                    if on_progress:
                        on_progress(total)
            break
        time.sleep(0.05)

    stderr = proc.stderr.read().strip() if proc.stderr is not None else ""
    if proc.returncode != 0:
        detail = stderr or f"exit code {proc.returncode}"
        raise RuntimeError(f"AI command failed ({argv[0]}): {detail}")
    return parse_revision_text("".join(chunks), song)


def _read_nonblock(stream) -> str:
    """Read available UTF-8 text from a pipe without blocking."""
    import select
    try:
        r, _w, _x = select.select([stream], [], [], 0.05)
        if not r:
            return ""
        data = os.read(stream.fileno(), 4096)
        return data.decode("utf-8", errors="replace") if data else ""
    except (OSError, ValueError):
        return ""


def active_backend_label() -> str:
    cmd = os.environ.get("RCM98_AI_CMD", "").strip()
    if cmd:
        return f"CMD:{shlex.split(cmd)[0]}"
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return f"API:{DEFAULT_MODEL}"
    return "OFFLINE"


def generate_revision(prompt: str, song: model.Song,
                      timeout: float | None = None,
                      on_progress=None,
                      cancel_event=None) -> AiRevision:
    """Dispatch to RCM98_AI_CMD (workflow B) when set, else Gemini API."""
    if os.environ.get("RCM98_AI_CMD", "").strip():
        return generate_with_cmd(
            prompt, song, timeout=timeout,
            on_progress=on_progress, cancel_event=cancel_event)
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return generate_with_gemini(
            prompt, song, timeout=timeout, on_progress=on_progress)
    raise RuntimeError(
        "No AI backend: set RCM98_AI_CMD or GEMINI_API_KEY, "
        "or use 5:EXP-PRM / 6:IMP-JSON"
    )

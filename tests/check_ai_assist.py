#!/usr/bin/env python3
"""Checks for rcm98.ai_assist (Gemini Interactions API accompaniment / reharm).

No live API key required: tests prompt building, schema validation, ST/GT
conversion with ΣST invariance, mocked google-genai Interactions call, missing
API key handling, and 80x25 TUI offline prompt export.

Run: .venv/bin/python tests/check_ai_assist.py
"""

import fcntl
import json
import os
import pty
import select
import struct
import sys
import tempfile
import termios
import time
import types
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pyte  # noqa: E402

from rcm98 import ai_assist, model  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)


def _sample_song():
    song = model.new_song(title="AI DEMO", time_base=48, tempo=120,
                          beat_n=4, beat_d=4, key=model.parse_key_name("F"))
    tr = song.tracks[0]
    tr.memo = b"Melody"
    tr.measures = [
        [(65, 48, 44, 100), (69, 48, 44, 96), (70, 48, 44, 95), (72, 96 - 48, 44, 100)],
        [(74, 96, 90, 98), (72, 96, 90, 95)],
    ]
    model.rebuild_extracted(tr)
    return song


def check_prompt_and_conversion():
    song = _sample_song()
    prompt = ai_assist.build_context_prompt(
        song, "accompaniment", 0, 1, target_track_idx=1,
        instruction="walking bass line")
    assert "AI DEMO" in prompt and "Key: F" in prompt
    assert "Bb4@2:" in prompt  # key-aware flat spelling from format_measure_compact
    assert "walking bass line" in prompt

    # Conversion with leading rest + chord + exact ΣST invariance
    raw_notes = [
        {"pitch": 41, "startBeat": 0.5, "durationBeats": 0.5, "velocity": 95},
        {"pitch": 48, "startBeat": 0.5, "durationBeats": 0.5, "velocity": 90},  # chord
        {"pitch": 45, "startBeat": 2.0, "durationBeats": 1.0, "velocity": 100},
    ]
    evs = ai_assist.notes_to_rcm_measure(song, raw_notes)
    assert model.measure_ticks(evs) == model.nominal_measure_ticks(song) == 192
    assert evs[0] == (60, 24, 0, 0)  # leading 1/8 rest
    assert evs[1][1] == 0  # chord ST=0

    # Validation filters out invalid notes and preserves valid ones
    rev = ai_assist.validate_revision({
        "title": "Walk Bass",
        "explanation": "Simple F major walking line.",
        "measures": [{
            "index": 1,
            "notes": [
                {"pitch": 41, "startBeat": 0, "durationBeats": 1, "velocity": 95},
                {"pitch": 200, "startBeat": 1, "durationBeats": 1, "velocity": 90},  # invalid
                {"pitch": 45, "startBeat": 1, "durationBeats": 1, "velocity": 0},   # silent
                {"pitch": 48, "startBeat": 2, "durationBeats": 2, "velocity": 100},
            ],
        }],
    }, song)
    assert len(rev.measures[0]["notes"]) == 2
    empty = ai_assist.find_empty_track(song)
    assert empty == 1
    w, n = ai_assist.apply_revision(song, rev, empty)
    assert (w, n) == (1, 2)
    assert model.measure_ticks(song.tracks[empty].measures[0]) == 192
    assert model.expand_song(song).note_on_count == 8  # 6 melody + 2 bass

    # Overwrite preserves existing non-note/control events at original ticks
    s2 = _sample_song()
    tr0 = s2.tracks[0]
    tr0.measures[0] = [
        (model.PROGRAM, 0, 52, 0),       # tick 0: Choir Aahs
        (model.CONTROL, 0, 7, 100),      # tick 0: Volume 100
        (60, 96, 90, 90),                # tick 0: old note (replaced)
        (model.CONTROL, 0, 11, 80),      # tick 96: Expression 80
        (64, 96, 90, 90),                # tick 96: old note (replaced)
    ]
    model.rebuild_extracted(tr0)
    rev2 = ai_assist.validate_revision({
        "title": "Reharm",
        "explanation": "Keep controls",
        "measures": [{
            "index": 1,
            "notes": [
                {"pitch": 59, "startBeat": 0, "durationBeats": 4, "velocity": 85},
                {"pitch": 62, "startBeat": 0, "durationBeats": 4, "velocity": 85},
            ],
        }],
    }, s2)
    ai_assist.apply_revision(s2, rev2, 0, preserve_controls=True)
    m0 = tr0.measures[0]
    assert model.measure_ticks(m0) == 192
    ctrls = [(ev[0], ev[2] if len(ev) > 2 else None) for ev in m0 if ev[0] >= 0x80]
    assert ctrls == [(model.PROGRAM, 52), (model.CONTROL, 7), (model.CONTROL, 11)], ctrls
    # Controls at tick 0 come BEFORE notes at tick 0
    assert m0[0][0] == model.PROGRAM and m0[1][0] == model.CONTROL

    # Check tick position of CC#11 is preserved at tick 96
    pos = 0
    cc11_pos = None
    for ev in m0:
        if ev[0] == model.CONTROL and ev[2] == 11:
            cc11_pos = pos
        pos += model.effective_st(ev)
    assert cc11_pos == 96, cc11_pos

    # Empty-track clone inherits midi_ch and initial PROGRAM/CC setup
    dst = ai_assist.find_empty_track(s2)
    ai_assist.apply_revision(s2, rev2, dst, preserve_controls=True, source_track_idx=0)
    assert s2.tracks[dst].midi_ch == tr0.midi_ch
    dst_ctrls = [(ev[0], ev[2]) for ev in s2.tracks[dst].measures[0] if ev[0] >= 0x80]
    assert (model.PROGRAM, 52) in dst_ctrls and (model.CONTROL, 7) in dst_ctrls
    print("1) prompt, validation, ST/GT conversion, control preservation: PASS")


def check_mocked_gemini():
    song = _sample_song()
    prompt = ai_assist.build_context_prompt(song, "reharmonize", 0, 0, 0, "jazz")

    # Missing key fails gracefully
    with mock.patch.dict(os.environ, {}, clear=True):
        try:
            ai_assist.generate_with_gemini(prompt, song)
            raise AssertionError("expected RuntimeError when API key missing")
        except RuntimeError as exc:
            assert "GEMINI_API_KEY" in str(exc)

    # Mocked google.genai.Client.interactions.create
    captured = {}

    class FakeInteraction:
        output_text = json.dumps({
            "title": "Jazz Reharm",
            "explanation": "Adds maj7 color.",
            "measures": [{
                "index": 1,
                "notes": [
                    {"pitch": 65, "startBeat": 0, "durationBeats": 4, "velocity": 85},
                    {"pitch": 69, "startBeat": 0, "durationBeats": 4, "velocity": 80},
                    {"pitch": 72, "startBeat": 0, "durationBeats": 4, "velocity": 80},
                    {"pitch": 76, "startBeat": 0, "durationBeats": 4, "velocity": 78},
                ],
            }],
        })

    class FakeInteractions:
        def create(self, **kwargs):
            captured.update(kwargs)
            return FakeInteraction()

    class FakeClient:
        def __init__(self, api_key=None, http_options=None):
            captured["api_key"] = api_key
            captured["http_options"] = http_options
            self.interactions = FakeInteractions()

    fake_genai = types.SimpleNamespace(Client=FakeClient)
    fake_google = types.SimpleNamespace(genai=fake_genai)
    progress = []
    with mock.patch.dict(sys.modules, {"google": fake_google, "google.genai": fake_genai}):
        rev = ai_assist.generate_with_gemini(
            prompt, song, api_key="test-key", on_progress=progress.append)
    assert captured["api_key"] == "test-key"
    assert captured["model"] == ai_assist.DEFAULT_MODEL
    assert captured["store"] is False
    assert captured["stream"] is True
    assert captured["timeout"] == ai_assist.DEFAULT_TIMEOUT
    assert captured["automatic_continuation"] is False
    assert captured["generation_config"]["thinking_level"] == ai_assist.DEFAULT_THINKING
    assert captured["response_format"]["type"] == "text"
    assert captured["response_format"]["mime_type"] == "application/json"
    assert progress and progress[-1] > 0
    assert rev.title == "Jazz Reharm" and len(rev.measures[0]["notes"]) == 4

    # Also test streamed event iterator decoding (including step.start text)
    evs = [
        types.SimpleNamespace(
            event_type="step.start",
            step=types.SimpleNamespace(
                type="thought",
                content=[types.SimpleNamespace(type="text", text="ignore")],
            ),
        ),
        types.SimpleNamespace(
            event_type="step.start",
            step=types.SimpleNamespace(
                type="model_output",
                content=[types.SimpleNamespace(type="text", text='{"title":"S",')],
            ),
        ),
        types.SimpleNamespace(
            event_type="step.delta",
            delta=types.SimpleNamespace(type="text", text='"explanation":"ok","measures":[]}'),
        ),
    ]
    seen = []
    joined = ai_assist._extract_stream_text(iter(evs), on_progress=seen.append)
    assert json.loads(joined)["title"] == "S" and len(seen) == 2
    print("2) mocked Gemini Interactions API call & missing-key guard: PASS")


def check_agent_workflows():
    song = _sample_song()
    # Workflow A: parse JSON wrapped in prose and markdown fences + file load
    noisy = (
        "Here is your arrangement:\n```json\n"
        '{"title":"Agent Bass","explanation":"No API key needed.",'
        '"measures":[{"index":1,"notes":[{"pitch":41,"startBeat":0,'
        '"durationBeats":2,"velocity":95}]}]}\n```\nEnjoy!'
    )
    rev = ai_assist.parse_revision_text(noisy, song)
    assert rev.title == "Agent Bass" and len(rev.measures[0]["notes"]) == 1

    with tempfile.TemporaryDirectory() as tmp:
        jpath = os.path.join(tmp, ai_assist.DEFAULT_RESULT_FILE)
        with open(jpath, "w", encoding="utf-8") as fh:
            fh.write(noisy)
        rev_f = ai_assist.load_revision_json(jpath, song)
        assert rev_f.title == "Agent Bass"

    # Workflow B: RCM98_AI_CMD stdin -> stdout JSON
    prompt = ai_assist.build_context_prompt(song, "accompaniment", 0, 0, 1, "bass")
    mock_cmd = (
        f"{sys.executable} -c "
        "'import sys,json; _=sys.stdin.read(); "
        "print(json.dumps({\"title\":\"CLI Bass\",\"explanation\":\"from cmd\","
        "\"measures\":[{\"index\":1,\"notes\":[{\"pitch\":41,\"startBeat\":0,"
        "\"durationBeats\":4,\"velocity\":90}]}]}))'"
    )
    seen = []
    rev_b = ai_assist.generate_with_cmd(
        prompt, song, cmd_str=mock_cmd, timeout=10.0, on_progress=seen.append)
    assert rev_b.title == "CLI Bass" and seen

    # Workflow B cancellation stops long-running subprocess promptly
    import threading
    cancel_ev = threading.Event()
    slow_cmd = f"{sys.executable} -c 'import time; time.sleep(30)'"
    t = threading.Timer(0.2, cancel_ev.set)
    t.start()
    try:
        try:
            ai_assist.generate_with_cmd(
                prompt, song, cmd_str=slow_cmd, timeout=10.0, cancel_event=cancel_ev)
            raise AssertionError("expected cancel RuntimeError")
        except RuntimeError as exc:
            assert "cancelled" in str(exc).lower(), exc
    finally:
        t.cancel()
    print("2b) agent workflows A (file JSON) & B (RCM98_AI_CMD + cancel): PASS")


def check_tui():
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env.pop("GEMINI_API_KEY", None)
        env.pop("GOOGLE_API_KEY", None)
        env["TERM"] = "xterm-256color"

        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(tmp)
            os.execve(
                os.path.join(PROJECT, ".venv/bin/python"),
                [os.path.join(PROJECT, ".venv/bin/python"),
                 os.path.join(PROJECT, "main.py")],
                env,
            )
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
        screen = pyte.Screen(80, 25)
        stream = pyte.Stream(screen)

        def wait(sec):
            end = time.time() + sec
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.05)
                if fd in r:
                    try:
                        d = os.read(fd, 65536)
                    except OSError:
                        return
                    if d:
                        stream.feed(d.decode("utf-8", errors="replace"))

        def send(b, p=0.2):
            os.write(fd, b)
            wait(p)

        wait(1.0)
        # Offline prompt export via Ctrl+E -> 5 -> Enter
        send(b"\x05", 0.2)
        d = "\n".join(screen.display)
        assert "EXP-PRM" in d and "IMP-JSON" in d, d
        send(b"5", 0.2)
        send(b"\r", 0.3)
        prompt_path = os.path.join(tmp, "rcm98_ai_prompt.txt")
        assert os.path.exists(prompt_path), f"prompt not exported: {os.listdir(tmp)}"
        content = open(prompt_path, encoding="utf-8").read()
        assert "SYSTEM" in content and "walking bass line" in content

        # Workflow A import via Ctrl+E -> 6 -> Enter -> Preview -> O (apply)
        result_path = os.path.join(tmp, "rcm98_ai_result.json")
        with open(result_path, "w", encoding="utf-8") as fh:
            json.dump({
                "title": "Imported Pad",
                "explanation": "From local agent",
                "measures": [{
                    "index": 1,
                    "notes": [
                        {"pitch": 60, "startBeat": 0, "durationBeats": 4, "velocity": 90},
                    ],
                }],
            }, fh)
        send(b"\x05", 0.2)
        send(b"6", 0.2)
        send(b"\r", 0.3)
        dp = "\n".join(screen.display)
        assert "AI PREVIEW" in dp and "Imported Pad" in dp, dp
        send(b"o", 0.3)
        da = "\n".join(screen.display)
        assert "controls kept" in da, da

        # Missing API key handled gracefully via Ctrl+E -> 1 -> Enter
        send(b"\x05", 0.2)
        send(b"1", 0.2)
        send(b"\r", 0.5)
        d2 = "\n".join(screen.display)
        assert "No AI backend" in d2, d2

        send(b"q", 0.2)
        send(b"y", 0.3)
        deadline = time.time() + 2.5
        while time.time() < deadline:
            p, st = os.waitpid(pid, os.WNOHANG)
            if p != 0:
                break
            wait(0.1)
        assert p != 0 and os.waitstatus_to_exitcode(st) == 0
    print("3) TUI E2E (Ctrl+E menu, offline prompt export, missing-key error): PASS")


def main():
    check_prompt_and_conversion()
    check_mocked_gemini()
    check_agent_workflows()
    check_tui()
    print("AI ASSIST CHECKS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())

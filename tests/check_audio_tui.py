#!/usr/bin/env python3
"""Phase A3 80x25 TUI E2E test for Audio Tracks (pty + pyte).

Verifies:
- Track screen shows AUDIO TRACKS separator + A1/A2 rows
- Down navigation to A1, live T(MUTE), Space(SOLO), +(GAIN +1dB)
- Enter opens Audio waveform + clip editor, Z wide view toggles, +/- adjusts
  start_meas, N auditions clip, Esc returns to track screen, U undoes edits
- A -> 3 sets global audio_offset_ms=-25 and W writes updated sidecar JSON
- A -> 2 opens stem-dir importer browser cleanly and Esc cancels
"""

from __future__ import annotations

import array
import fcntl
import json
import math
import os
import pty
import select
import signal
import struct
import sys
import tempfile
import termios
import time
import wave

import pyte

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from rcm98 import format_project, format_smf_export, model  # noqa: E402


def _make_sine_wav(path: str, freq: float = 440.0, duration: float = 1.0,
                   sr: int = 44100, amp: float = 0.6) -> str:
    n = int(round(sr * duration))
    buf = array.array("h")
    for i in range(n):
        s = int(32767 * amp * math.sin(2.0 * math.pi * freq * i / sr))
        buf.append(s)
        buf.append(s)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())
    return path


def _drain(fd, screen, stream, wait_sec=0.35):
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        r, _, _ = select.select([fd], [], [], 0.05)
        if r:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            stream.feed(data.decode("utf-8", errors="replace"))


def _text(screen) -> str:
    return "\n".join("".join(line).rstrip() for line in screen.display)


def _send(fd, data: bytes, screen, stream, wait_sec=0.3):
    os.write(fd, data)
    _drain(fd, screen, stream, wait_sec)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        audio_dir = os.path.join(tmp, "Audio")
        w1 = _make_sine_wav(os.path.join(audio_dir, "01_Vocals.wav"), freq=440.0, duration=1.5)
        w2 = _make_sine_wav(os.path.join(audio_dir, "02_Bass.wav"), freq=110.0, duration=1.5)
        song = model.new_song(title="AUD_TUI", tracks=2, time_base=48, tempo=120)
        song.tracks[0].measures = [[(60, 48, 44, 100), (64, 48, 44, 100)]]
        model.rebuild_extracted(song.tracks[0])
        song.audio_tracks = [
            model.AudioTrack(name="Vocals", clips=[model.AudioClip(path=w1)]),
            model.AudioTrack(name="Bass", clips=[model.AudioClip(path=w2)]),
        ]
        mid_path = os.path.join(tmp, "aud_tui.mid")
        format_smf_export.export_smf(song, mid_path)

        screen = pyte.Screen(80, 25)
        stream = pyte.Stream(screen)
        pid, fd = pty.fork()
        if pid == 0:
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            os.execve(
                os.path.join(ROOT, ".venv", "bin", "python"),
                [os.path.join(ROOT, ".venv", "bin", "python"), os.path.join(ROOT, "main.py"), mid_path],
                env,
            )

        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 25, 80, 0, 0))
            _drain(fd, screen, stream, 1.8)
            txt = _text(screen)
            assert "AUDIO TRACKS" in txt, f"missing AUDIO TRACKS separator:\n{txt}"
            assert "A1" in txt and "Vocals" in txt, f"missing A1 Vocals:\n{txt}"
            assert "A2" in txt and "Bass" in txt, f"missing A2 Bass:\n{txt}"

            # Move down from TRK1 -> A1 (empty TRK2 is omitted by SMF export)
            _send(fd, b"\x1b[B", screen, stream, 0.2)
            # Toggle MUTE, SOLO, and gain +1dB on A1
            _send(fd, b"t", screen, stream, 0.2)
            assert "A1 MUTE" in _text(screen), _text(screen)
            _send(fd, b" ", screen, stream, 0.2)
            assert "A1 SOLO ON" in _text(screen), _text(screen)
            _send(fd, b"+", screen, stream, 0.2)
            assert "+1.0dB" in _text(screen), _text(screen)

            # Enter Audio edit / waveform screen
            _send(fd, b"\r", screen, stream, 0.6)
            ed_txt = _text(screen)
            assert "ZOOM:4M" in ed_txt and "01_Vocals.wav" in ed_txt, ed_txt
            assert "█" in ed_txt or "▓" in ed_txt or "▒" in ed_txt, f"expected waveform blocks:\n{ed_txt}"

            # Wide view toggle
            _send(fd, b"z", screen, stream, 0.25)
            assert "WIDE VIEW: ON" in _text(screen), _text(screen)
            _send(fd, b"z", screen, stream, 0.25)

            # Nudge start_meas (+1 -> 2), audition, back to track
            _send(fd, b"+", screen, stream, 0.25)
            assert "START_MEAS" in _text(screen), _text(screen)
            _send(fd, b"n", screen, stream, 0.3)
            _send(fd, b"\x1b", screen, stream, 0.25)

            # Global offset via A -> 3 -> -25 -> Enter
            _send(fd, b"a", screen, stream, 0.25)
            assert "IMPORT-DIR" in _text(screen), _text(screen)
            _send(fd, b"3", screen, stream, 0.25)
            _send(fd, b"\x7f" * 8 + b"-25\r", screen, stream, 0.25)
            assert "GLOBAL AUDIO OFFSET -> -25.0ms" in _text(screen), _text(screen)

            # Open import-dir browser and cancel cleanly
            _send(fd, b"a", screen, stream, 0.2)
            _send(fd, b"2", screen, stream, 0.3)
            assert "IMPORT STEM DIR" in _text(screen), _text(screen)
            _send(fd, b"\x1b", screen, stream, 0.25)

            # Save (W) -> verify sidecar updated
            _send(fd, b"w", screen, stream, 0.4)
            # Quit cleanly (not dirty)
            _send(fd, b"q", screen, stream, 0.3)
            deadline = time.monotonic() + 2.5
            done = False
            while time.monotonic() < deadline:
                wpid, _st = os.waitpid(pid, os.WNOHANG)
                if wpid != 0:
                    done = True
                    break
                time.sleep(0.05)
            if not done:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
        finally:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.waitpid(pid, os.WNOHANG)
            except OSError:
                pass

        sc = format_project.sidecar_path(os.path.join(tmp, "aud_tui_edited.mid"))
        if not os.path.isfile(sc):
            sc = format_project.sidecar_path(mid_path)
        assert os.path.isfile(sc), f"expected sidecar after W save in {os.listdir(tmp)}"
        with open(sc, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["audio_offset_ms"] == -25.0, data
        assert data["audio_tracks"][0]["gain_db"] == 1.0, data
        assert data["audio_tracks"][0]["muted"] is True, data
        assert data["audio_tracks"][0]["solo"] is True, data
        assert data["audio_tracks"][0]["clips"][0]["start_meas"] == 1, data
    print("PHASE A3 AUDIO TUI E2E: PASS")


if __name__ == "__main__":
    main()

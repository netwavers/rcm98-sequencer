#!/usr/bin/env python3
"""Subprocess runner for RCM98 FluidSynth plugin (plugin #1).

Subcommands:
  probe    -- Check fluidsynth binary and SoundFont availability
  render   -- Offline SMF -> WAV synthesis
  realtime -- Start ALSA-seq fluidsynth child, emit ready JSON, wait for quit
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import glob
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MANIFEST_PATH = os.path.join(SCRIPT_DIR, "plugin.json")


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _load_manifest() -> dict[str, Any]:
    try:
        with open(MANIFEST_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_preset_and_config(
    manifest: dict[str, Any],
    preset_id: str | None,
    config_json: str | None,
) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    base_caps = dict(manifest.get("capabilities") or {})
    pid = preset_id or manifest.get("default_preset")
    preset_cfg: dict[str, Any] = {}
    preset_caps: dict[str, Any] = {}
    for p in manifest.get("presets") or []:
        if p.get("id") == pid:
            preset_cfg = dict(p.get("config") or {})
            preset_caps = dict(p.get("capabilities") or {})
            break
    merged_caps = {**base_caps, **preset_caps}
    merged_cfg = dict(preset_cfg)
    if config_json:
        try:
            extra = json.loads(config_json)
            if isinstance(extra, dict):
                merged_cfg.update(extra)
        except Exception:
            pass
    return pid, merged_cfg, merged_caps


def _resolve_soundfont(preset_id: str | None, cfg: dict[str, Any]) -> str | None:
    explicit = cfg.get("soundfont")
    if explicit:
        path = os.path.abspath(os.path.expanduser(str(explicit)))
        return path if os.path.isfile(path) else None

    for pat in cfg.get("soundfont_candidates") or []:
        expanded = os.path.expanduser(str(pat))
        hits = sorted(glob.glob(expanded))
        for h in hits:
            if os.path.isfile(h):
                return os.path.abspath(h)

    if preset_id in (None, "fluidr3"):
        env_sf = os.environ.get("RCM98_SOUNDFONT", "").strip()
        if env_sf:
            p = os.path.abspath(os.path.expanduser(env_sf))
            if os.path.isfile(p):
                return p
        for pat in (
            "/usr/share/sounds/sf2/*.sf2",
            "/usr/share/soundfonts/*.sf2",
            os.path.expanduser("~/.local/share/soundfonts/*.sf2"),
        ):
            for h in sorted(glob.glob(pat)):
                if os.path.isfile(h):
                    return os.path.abspath(h)
    return None


def _find_libfluidsynth() -> str | None:
    for cand in ("libfluidsynth.so.3", "libfluidsynth.so"):
        try:
            ctypes.CDLL(cand)
            return cand
        except OSError:
            continue
    found = ctypes.util.find_library("fluidsynth")
    if found:
        try:
            ctypes.CDLL(found)
            return found
        except OSError:
            return None
    return None


def _is_synth_reset_sysex(payload: bytes) -> bool:
    """Return True for GM1/GM2/GS/XG System Reset SysEx payloads (without F0/F7)."""
    if payload == b"\x7E\x7F\x09\x01" or payload == b"\x7E\x7F\x09\x03":
        return True
    if len(payload) >= 8 and payload[:3] == b"\x41\x10\x42" and payload[4:8] == b"\x40\x00\x7F\x00":
        return True
    if len(payload) >= 7 and payload[:2] == b"\x43\x10" and payload[3:7] == b"\x00\x00\x7E\x00":
        return True
    return False


def cmd_probe(args: argparse.Namespace) -> int:
    manifest = _load_manifest()
    pid, cfg, caps = _resolve_preset_and_config(manifest, args.preset, args.config)
    exe = shutil.which("fluidsynth")
    if not exe:
        _emit({
            "ok": True,
            "available": False,
            "reason": "fluidsynth binary not found in PATH",
            "soundfont": None,
            "preset": pid,
            "capabilities": caps,
        })
        return 0
    sf2 = _resolve_soundfont(pid, cfg)
    if not sf2:
        _emit({
            "ok": True,
            "available": False,
            "reason": f"SoundFont not found for preset '{pid}'",
            "soundfont": None,
            "preset": pid,
            "capabilities": caps,
        })
        return 0
    caps["audio_return"] = "per_channel" if _find_libfluidsynth() else "none"
    _emit({
        "ok": True,
        "available": True,
        "reason": "",
        "soundfont": sf2,
        "preset": pid,
        "capabilities": caps,
    })
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    manifest = _load_manifest()
    pid, cfg, _caps = _resolve_preset_and_config(manifest, args.preset, args.config)
    exe = shutil.which("fluidsynth")
    if not exe:
        _emit({"ok": False, "error": "fluidsynth not found in PATH"})
        return 1
    sf2 = _resolve_soundfont(pid, cfg)
    if not sf2 or not os.path.isfile(sf2):
        _emit({"ok": False, "error": f"SoundFont not found for preset '{pid}'"})
        return 1
    mid_path = os.path.abspath(os.path.expanduser(args.mid))
    wav_path = os.path.abspath(os.path.expanduser(args.out))
    if not os.path.isfile(mid_path):
        _emit({"ok": False, "error": f"MIDI input not found: {mid_path}"})
        return 1
    os.makedirs(os.path.dirname(wav_path), exist_ok=True)
    gain = args.gain if args.gain is not None else float(cfg.get("gain", 0.6))
    sr = int(args.sr)
    cmd = [
        exe, "-ni", "-T", "wav",
        "-F", wav_path,
        "-r", str(sr),
        "-g", str(float(gain)),
        sf2,
        mid_path,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        _emit({"ok": False, "error": f"failed to launch fluidsynth: {exc}"})
        return 1
    if proc.returncode != 0 or not os.path.isfile(wav_path) or os.path.getsize(wav_path) <= 44:
        err = (proc.stderr or "").strip()[-400:]
        _emit({"ok": False, "error": f"fluidsynth render failed (rc={proc.returncode}): {err}"})
        return 1
    _emit({
        "ok": True,
        "wav": wav_path,
        "sample_rate": sr,
        "gain": float(gain),
        "soundfont": sf2,
        "preset": pid,
    })
    return 0


def _list_ports() -> list[str]:
    try:
        import mido
        return list(mido.get_output_names())
    except Exception:
        return []


def cmd_realtime(args: argparse.Namespace) -> int:
    manifest = _load_manifest()
    pid, cfg, caps = _resolve_preset_and_config(manifest, args.preset, args.config)
    exe = shutil.which("fluidsynth")
    if not exe:
        _emit({"ok": False, "error": "fluidsynth not found in PATH"})
        return 1
    sf2 = _resolve_soundfont(pid, cfg)
    if not sf2 or not os.path.isfile(sf2):
        _emit({"ok": False, "error": f"SoundFont not found for preset '{pid}'"})
        return 1

    gain = args.gain if args.gain is not None else float(cfg.get("gain", 0.6))
    before = set(_list_ports())
    # Omit -s/-i so FluidSynth never binds TCP port 9800; keep stdin pipe open instead.
    cmd = [exe, "-a", "alsa", "-m", "alsa_seq", "-g", str(float(gain)), sf2]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError as exc:
        _emit({"ok": False, "error": f"failed to launch fluidsynth: {exc}"})
        return 1

    stopping = False

    def _on_signal(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    port_name: str | None = None
    try:
        pid_tag = f"({proc.pid})"
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not stopping:
            if proc.poll() is not None:
                _emit({"ok": False, "error": f"fluidsynth exited early (rc={proc.returncode})"})
                return 1
            names = _list_ports()
            # 1) Exact PID match in ALSA sequencer client name (e.g. "FLUID Synth (12345):...")
            for n in names:
                if pid_tag in n:
                    port_name = n
                    break
            if port_name:
                break
            # 2) Newly appeared fluid/synth port not present before spawn
            for n in names:
                if n not in before and ("fluid" in n.lower() or "synth" in n.lower()):
                    port_name = n
                    break
            if port_name:
                break
            time.sleep(0.1)

        if not port_name:
            _emit({"ok": False, "error": "fluidsynth started but its ALSA MIDI port did not appear"})
            return 1

        time.sleep(0.15)
        if proc.poll() is not None:
            _emit({"ok": False, "error": f"fluidsynth exited after opening port (rc={proc.returncode})"})
            return 1

        _emit({
            "ok": True,
            "mode": "midi_port",
            "port": port_name,
            "pid": proc.pid,
            "soundfont": sf2,
            "preset": pid,
            "latency_ms": float(caps.get("latency_ms", 20.0)),
        })

        # Keep child alive until stdin EOF, quit command, signal, or child exit.
        while not stopping and proc.poll() is None:
            import select
            r, _w, _x = select.select([sys.stdin], [], [], 0.25)
            if r:
                line = sys.stdin.readline()
                if not line:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                    if isinstance(msg, dict) and msg.get("cmd") == "quit":
                        break
                except Exception:
                    if s.lower() == "quit":
                        break
        return 0
    finally:
        if proc.poll() is None and proc.stdin is not None:
            try:
                proc.stdin.write("quit\n")
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass


def _read_exact(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
    return bytes(buf)


def _bind_fluidsynth(lib_name: str):
    lib = ctypes.CDLL(lib_name)
    lib.new_fluid_settings.restype = ctypes.c_void_p
    lib.delete_fluid_settings.argtypes = [ctypes.c_void_p]
    lib.fluid_settings_setint.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.fluid_settings_setnum.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_double]
    lib.fluid_settings_setstr.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.new_fluid_synth.argtypes = [ctypes.c_void_p]
    lib.new_fluid_synth.restype = ctypes.c_void_p
    lib.delete_fluid_synth.argtypes = [ctypes.c_void_p]
    lib.fluid_synth_sfload.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.fluid_synth_sfload.restype = ctypes.c_int
    lib.fluid_synth_set_channel_type.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_bank_select.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_noteon.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_noteoff.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_cc.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_program_change.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_pitch_bend.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_channel_pressure.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_key_pressure.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.fluid_synth_sysex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
    ]
    lib.fluid_synth_system_reset.argtypes = [ctypes.c_void_p]
    lib.fluid_synth_count_audio_channels.argtypes = [ctypes.c_void_p]
    lib.fluid_synth_count_audio_channels.restype = ctypes.c_int
    lib.fluid_synth_count_effects_channels.argtypes = [ctypes.c_void_p]
    lib.fluid_synth_count_effects_channels.restype = ctypes.c_int
    lib.fluid_synth_count_effects_groups.argtypes = [ctypes.c_void_p]
    lib.fluid_synth_count_effects_groups.restype = ctypes.c_int
    lib.fluid_synth_process.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.fluid_synth_process.restype = ctypes.c_int
    return lib


def cmd_audio_return(args: argparse.Namespace) -> int:
    """Per-track audio-return FluidSynth server over binary stdin/stdout pipes.

    Protocol (little-endian):
      Ready line: UTF-8 JSON line on stdout.
      Commands:
        b'T' + uint16(n) + uint8[n]              -> configure drum_map, reply b'K'
        b'X'                                     -> system_reset + re-apply drum_map, reply b'K'
        b'R' + uint32(frames) + uint16(nevents)
             + nevents * (uint16(off), uint16(vch), uint16(len), bytes[len])
             -> render block, reply b'ARET' + uint16(n_act) + uint16[n_act]
                + float32[n_act, frames, 2]
        b'Q'                                     -> quit
    """
    import numpy as np

    manifest = _load_manifest()
    pid, cfg, caps = _resolve_preset_and_config(manifest, args.preset, args.config)
    lib_name = _find_libfluidsynth()
    if not lib_name:
        _emit({"ok": False, "error": "libfluidsynth shared library not found"})
        return 1
    sf2 = _resolve_soundfont(pid, cfg)
    if not sf2 or not os.path.isfile(sf2):
        _emit({"ok": False, "error": f"SoundFont not found for preset '{pid}'"})
        return 1

    sr = max(8000, min(192000, int(args.sr)))
    block_size = max(32, min(8192, int(args.block_size)))
    n_ch = max(1, min(64, int(args.channels)))
    gain = float(args.gain) if args.gain is not None else float(cfg.get("gain", 0.6))
    n_midi = max(16, ((n_ch + 15) // 16) * 16)

    lib = _bind_fluidsynth(lib_name)
    settings = lib.new_fluid_settings()
    synth = None
    try:
        lib.fluid_settings_setnum(settings, b"synth.sample-rate", float(sr))
        lib.fluid_settings_setnum(settings, b"synth.gain", float(gain))
        lib.fluid_settings_setint(settings, b"synth.midi-channels", int(n_midi))
        lib.fluid_settings_setint(settings, b"synth.audio-channels", int(n_ch))
        lib.fluid_settings_setint(settings, b"synth.audio-groups", int(n_ch))
        lib.fluid_settings_setint(settings, b"synth.effects-groups", int(n_ch))
        lib.fluid_settings_setint(settings, b"synth.reverb.active", 1)
        lib.fluid_settings_setnum(settings, b"synth.reverb.room-size", 0.78)
        lib.fluid_settings_setnum(settings, b"synth.reverb.damp", 0.25)
        lib.fluid_settings_setnum(settings, b"synth.reverb.width", 0.9)
        lib.fluid_settings_setnum(settings, b"synth.reverb.level", 1.0)
        lib.fluid_settings_setint(settings, b"synth.chorus.active", 1)
        lib.fluid_settings_setint(settings, b"synth.chorus.nr", 3)
        lib.fluid_settings_setnum(settings, b"synth.chorus.level", 1.5)
        lib.fluid_settings_setnum(settings, b"synth.chorus.speed", 0.35)
        lib.fluid_settings_setnum(settings, b"synth.chorus.depth", 6.0)
        synth = lib.new_fluid_synth(settings)
        if not synth:
            _emit({"ok": False, "error": "new_fluid_synth failed"})
            return 1
        sf_id = lib.fluid_synth_sfload(synth, sf2.encode("utf-8"), 1)
        if sf_id < 0:
            _emit({"ok": False, "error": f"fluid_synth_sfload failed for {sf2}"})
            return 1

        n_dry = int(lib.fluid_synth_count_audio_channels(synth)) * 2
        n_fx_ch = int(lib.fluid_synth_count_effects_channels(synth))
        n_fx_grp = int(lib.fluid_synth_count_effects_groups(synth))
        n_fx = n_fx_ch * n_fx_grp * 2
        eff_ch = min(n_ch, n_dry // 2)

        drum_map = [False] * n_ch
        if 9 < n_ch:
            drum_map[9] = True

        def _apply_channel_type(vch: int, is_drum: bool) -> None:
            if not (0 <= vch < n_midi):
                return
            lib.fluid_synth_set_channel_type(synth, vch, 1 if is_drum else 0)
            if is_drum:
                lib.fluid_synth_bank_select(synth, vch, 128)
                lib.fluid_synth_program_change(synth, vch, 0)
            else:
                lib.fluid_synth_bank_select(synth, vch, 0)

        def _apply_drum_map() -> None:
            for vch in range(min(len(drum_map), n_midi)):
                _apply_channel_type(vch, drum_map[vch])

        _apply_drum_map()

        dry_buf = np.zeros((n_dry, block_size), dtype=np.float32)
        fx_buf = np.zeros((n_fx, block_size), dtype=np.float32)
        out_stereo = np.zeros((eff_ch, block_size, 2), dtype=np.float32)

        def _ensure_capacity(frames: int) -> None:
            nonlocal dry_buf, fx_buf, out_stereo
            if frames > dry_buf.shape[1]:
                dry_buf = np.zeros((n_dry, frames), dtype=np.float32)
                fx_buf = np.zeros((n_fx, frames), dtype=np.float32)
                out_stereo = np.zeros((eff_ch, frames, 2), dtype=np.float32)

        def _dispatch_event(vch: int, raw: bytes) -> None:
            if not raw:
                return
            st = raw[0]
            if st == 0xFF and len(raw) >= 3 and raw[1] == 0x01:
                is_d = bool(raw[2])
                if 0 <= vch < len(drum_map):
                    drum_map[vch] = is_d
                _apply_channel_type(vch, is_d)
                return
            if st == 0xF0:
                payload = raw[1:-1] if (raw[:1] == b"\xF0" and raw[-1:] == b"\xF7") else raw[1:]
                if not payload:
                    return
                handled = ctypes.c_int(0)
                lib.fluid_synth_sysex(
                    synth, payload, len(payload), None, None, ctypes.byref(handled), 0
                )
                if _is_synth_reset_sysex(payload):
                    _apply_drum_map()
                return
            if not (0 <= vch < n_midi):
                return
            kind = st & 0xF0
            if kind == 0x90 and len(raw) >= 3:
                vel = raw[2] & 0x7F
                if vel == 0:
                    lib.fluid_synth_noteoff(synth, vch, raw[1] & 0x7F)
                else:
                    lib.fluid_synth_noteon(synth, vch, raw[1] & 0x7F, vel)
            elif kind == 0x80 and len(raw) >= 2:
                lib.fluid_synth_noteoff(synth, vch, raw[1] & 0x7F)
            elif kind == 0xB0 and len(raw) >= 3:
                lib.fluid_synth_cc(synth, vch, raw[1] & 0x7F, raw[2] & 0x7F)
            elif kind == 0xC0 and len(raw) >= 2:
                lib.fluid_synth_program_change(synth, vch, raw[1] & 0x7F)
            elif kind == 0xE0 and len(raw) >= 3:
                val = (raw[1] & 0x7F) | ((raw[2] & 0x7F) << 7)
                lib.fluid_synth_pitch_bend(synth, vch, val)
            elif kind == 0xD0 and len(raw) >= 2:
                lib.fluid_synth_channel_pressure(synth, vch, raw[1] & 0x7F)
            elif kind == 0xA0 and len(raw) >= 3:
                lib.fluid_synth_key_pressure(synth, vch, raw[1] & 0x7F, raw[2] & 0x7F)

        def _render_slice(pos: int, count: int) -> None:
            if count <= 0:
                return
            dry_ptrs = (ctypes.c_void_p * n_dry)(
                *[dry_buf[i, pos:].ctypes.data for i in range(n_dry)]
            )
            fx_ptrs = (ctypes.c_void_p * n_fx)(
                *[fx_buf[i, pos:].ctypes.data for i in range(n_fx)]
            )
            lib.fluid_synth_process(synth, count, n_fx, fx_ptrs, n_dry, dry_ptrs)

        stdin_b = sys.stdin.buffer
        stdout_b = sys.stdout.buffer

        ready = {
            "ok": True,
            "mode": "audio_return",
            "audio_return": "per_channel",
            "sample_rate": sr,
            "block_size": block_size,
            "return_channels": eff_ch,
            "soundfont": sf2,
            "preset": pid,
            "latency_ms": float(caps.get("latency_ms", 20.0)),
        }
        stdout_b.write((json.dumps(ready, ensure_ascii=False) + "\n").encode("utf-8"))
        stdout_b.flush()

        fx_stride = n_fx_ch * 2  # 4 for stereo reverb + stereo chorus
        while True:
            cmd_b = _read_exact(stdin_b, 1)
            if not cmd_b:
                break
            cmd = cmd_b[0]
            if cmd == ord("Q"):
                break
            if cmd == ord("T"):
                hdr = _read_exact(stdin_b, 2)
                if len(hdr) < 2:
                    break
                (count,) = struct.unpack("<H", hdr)
                flags = _read_exact(stdin_b, count)
                if len(flags) < count:
                    break
                for i in range(min(count, n_ch)):
                    drum_map[i] = bool(flags[i])
                _apply_drum_map()
                stdout_b.write(b"K")
                stdout_b.flush()
                continue
            if cmd == ord("X"):
                lib.fluid_synth_system_reset(synth)
                _apply_drum_map()
                stdout_b.write(b"K")
                stdout_b.flush()
                continue
            if cmd == ord("R"):
                hdr = _read_exact(stdin_b, 6)
                if len(hdr) < 6:
                    break
                frames, n_ev = struct.unpack("<IH", hdr)
                events: list[tuple[int, int, bytes]] = []
                ok_read = True
                for _ in range(n_ev):
                    eh = _read_exact(stdin_b, 6)
                    if len(eh) < 6:
                        ok_read = False
                        break
                    off, vch, rlen = struct.unpack("<HHH", eh)
                    raw = _read_exact(stdin_b, rlen) if rlen > 0 else b""
                    if len(raw) < rlen:
                        ok_read = False
                        break
                    events.append((min(max(0, off), max(0, frames - 1)), vch, raw))
                if not ok_read:
                    break

                _ensure_capacity(frames)
                if frames > 0:
                    dry_buf[:, :frames].fill(0.0)
                    fx_buf[:, :frames].fill(0.0)
                    # Events already arrive sorted; keep order stable for equal offsets.
                    pos = 0
                    for off, vch, raw in events:
                        if off > pos:
                            _render_slice(pos, off - pos)
                            pos = off
                        _dispatch_event(vch, raw)
                    if pos < frames:
                        _render_slice(pos, frames - pos)

                # Combine per-group dry + reverb + chorus into stereo (eff_ch, frames, 2)
                active_ids: list[int] = []
                active_bufs: list[Any] = []
                for vch in range(eff_ch):
                    l_ch = dry_buf[2 * vch, :frames]
                    r_ch = dry_buf[2 * vch + 1, :frames]
                    base_fx = vch * fx_stride
                    if base_fx + 1 < n_fx:
                        l_arr = l_ch + fx_buf[base_fx, :frames]
                        r_arr = r_ch + fx_buf[base_fx + 1, :frames]
                        if base_fx + 3 < n_fx:
                            l_arr += fx_buf[base_fx + 2, :frames]
                            r_arr += fx_buf[base_fx + 3, :frames]
                    else:
                        l_arr = l_ch
                        r_arr = r_ch
                    peak = max(float(np.max(np.abs(l_arr))), float(np.max(np.abs(r_arr)))) if frames > 0 else 0.0
                    if peak > 1e-7:
                        st_buf = out_stereo[vch, :frames]
                        st_buf[:, 0] = l_arr
                        st_buf[:, 1] = r_arr
                        active_ids.append(vch)
                        active_bufs.append(st_buf)

                n_act = len(active_ids)
                stdout_b.write(struct.pack("<4sH", b"ARET", n_act))
                if n_act > 0:
                    stdout_b.write(struct.pack(f"<{n_act}H", *active_ids))
                    for st_buf in active_bufs:
                        stdout_b.write(st_buf.tobytes())
                stdout_b.flush()
                continue
        return 0
    finally:
        if synth:
            lib.delete_fluid_synth(synth)
        if settings:
            lib.delete_fluid_settings(settings)


def main() -> int:
    parser = argparse.ArgumentParser(description="RCM98 FluidSynth plugin runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe")
    p_probe.add_argument("--preset", default=None)
    p_probe.add_argument("--config", default=None)

    p_render = sub.add_parser("render")
    p_render.add_argument("--mid", required=True)
    p_render.add_argument("--out", required=True)
    p_render.add_argument("--sr", type=int, default=44100)
    p_render.add_argument("--gain", type=float, default=None)
    p_render.add_argument("--preset", default=None)
    p_render.add_argument("--config", default=None)

    p_rt = sub.add_parser("realtime")
    p_rt.add_argument("--preset", default=None)
    p_rt.add_argument("--config", default=None)
    p_rt.add_argument("--gain", type=float, default=None)

    p_ar = sub.add_parser("audio_return")
    p_ar.add_argument("--preset", default=None)
    p_ar.add_argument("--config", default=None)
    p_ar.add_argument("--sr", type=int, default=44100)
    p_ar.add_argument("--block-size", type=int, default=512)
    p_ar.add_argument("--channels", type=int, default=19)
    p_ar.add_argument("--gain", type=float, default=None)

    args = parser.parse_args()
    if args.cmd == "probe":
        return cmd_probe(args)
    if args.cmd == "render":
        return cmd_render(args)
    if args.cmd == "realtime":
        return cmd_realtime(args)
    if args.cmd == "audio_return":
        return cmd_audio_return(args)
    _emit({"ok": False, "error": f"unknown subcommand: {args.cmd}"})
    return 1


if __name__ == "__main__":
    sys.exit(main())

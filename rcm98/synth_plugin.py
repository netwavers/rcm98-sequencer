"""Manifest + subprocess Synth Plugin host for RCM98.

Separates synth capabilities into ``realtime`` (MIDI input) and ``offline``
(SMF -> WAV synthesis), isolates external synths inside subprocesses, tracks
capability declarations (GM/GS/MT-32/bank/SysEx/bend/latency), and persists
per-song synth selection under ``song.sidecar_extras["synth"]``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import glob
import json
import os
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import mido

from . import model, mt32gm

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILTIN_PLUGINS_DIR = os.path.join(REPO_ROOT, "plugins")
USER_PLUGINS_DIR = os.path.expanduser("~/.config/rcm98/plugins")
DEFAULT_PLUGIN_ID = "fluidsynth"
DEFAULT_PRESET_ID = "fluidr3"


class SynthPluginError(RuntimeError):
    """Raised when a synth plugin cannot be resolved, started, or rendered."""


@dataclass
class SynthCapabilities:
    realtime: bool = False
    offline: bool = False
    gm: bool = True
    gs: bool = False
    mt32: bool = False
    bank_select: bool = True
    sysex_passthrough: bool = True
    bend_range_default: int = 2
    latency_ms: float = 0.0
    audio_return: str = "none"  # "none" | "stereo" | "per_channel"

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any] | None,
        base: SynthCapabilities | None = None,
    ) -> SynthCapabilities:
        b = base if base is not None else cls()
        d = data if isinstance(data, dict) else {}
        ar = str(d.get("audio_return", b.audio_return) or "none").strip().lower()
        if ar not in ("none", "stereo", "per_channel"):
            ar = "none"
        return cls(
            realtime=bool(d.get("realtime", b.realtime)),
            offline=bool(d.get("offline", b.offline)),
            gm=bool(d.get("gm", b.gm)),
            gs=bool(d.get("gs", b.gs)),
            mt32=bool(d.get("mt32", b.mt32)),
            bank_select=bool(d.get("bank_select", b.bank_select)),
            sysex_passthrough=bool(d.get("sysex_passthrough", b.sysex_passthrough)),
            bend_range_default=int(d.get("bend_range_default", b.bend_range_default)),
            latency_ms=float(d.get("latency_ms", b.latency_ms)),
            audio_return=ar,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "realtime": bool(self.realtime),
            "offline": bool(self.offline),
            "gm": bool(self.gm),
            "gs": bool(self.gs),
            "mt32": bool(self.mt32),
            "bank_select": bool(self.bank_select),
            "sysex_passthrough": bool(self.sysex_passthrough),
            "bend_range_default": int(self.bend_range_default),
            "latency_ms": float(self.latency_ms),
            "audio_return": str(self.audio_return),
        }

    def badges(self) -> str:
        parts: list[str] = []
        if self.realtime and self.offline:
            parts.append("RT/OFF")
        elif self.realtime:
            parts.append("RT")
        elif self.offline:
            parts.append("OFF")
        else:
            parts.append("NONE")
        if self.audio_return != "none":
            parts.append("RET")
        if self.gm:
            parts.append("GM")
        if self.gs:
            parts.append("GS")
        if self.mt32:
            parts.append("MT32")
        if self.latency_ms > 0:
            parts.append(f"{int(round(self.latency_ms))}ms")
        return " ".join(parts)


@dataclass
class SynthPreset:
    id: str
    name: str
    short_name: str
    config: dict[str, Any] = field(default_factory=dict)
    capabilities: SynthCapabilities = field(default_factory=SynthCapabilities)
    available: bool = True
    reason: str = ""
    resolved_soundfont: str | None = None


@dataclass
class SynthPlugin:
    id: str
    name: str
    version: str = "1.0.0"
    description: str = ""
    plugin_dir: str = ""
    executable: str = ""
    runtime: str = ""
    capabilities: SynthCapabilities = field(default_factory=SynthCapabilities)
    default_preset: str | None = None
    presets: list[SynthPreset] = field(default_factory=list)
    builtin: bool = False

    def get_preset(self, preset_id: str | None) -> SynthPreset | None:
        if not self.presets:
            return None
        pid = preset_id or self.default_preset
        if pid is not None:
            for p in self.presets:
                if p.id == pid:
                    return p
        return self.presets[0] if preset_id is None else None

    def effective_capabilities(self, preset_id: str | None = None) -> SynthCapabilities:
        preset = self.get_preset(preset_id)
        return preset.capabilities if preset is not None else self.capabilities

    def build_command(self, subcmd: str, *extra_args: str) -> list[str]:
        if not self.executable:
            raise SynthPluginError(f"plugin '{self.id}' has no executable")
        exe_path = (
            self.executable
            if os.path.isabs(self.executable)
            else os.path.join(self.plugin_dir, self.executable)
        )
        if self.runtime.lower() == "python":
            return [sys.executable, exe_path, subcmd, *extra_args]
        return [exe_path, subcmd, *extra_args]


def _resolve_sf_fast(preset_id: str | None, cfg: dict[str, Any]) -> str | None:
    explicit = cfg.get("soundfont")
    if explicit:
        p = os.path.abspath(os.path.expanduser(str(explicit)))
        return p if os.path.isfile(p) else None
    for pat in cfg.get("soundfont_candidates") or []:
        for h in sorted(glob.glob(os.path.expanduser(str(pat)))):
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


def _has_libfluidsynth() -> bool:
    for cand in ("libfluidsynth.so.3", "libfluidsynth.so"):
        try:
            ctypes.CDLL(cand)
            return True
        except OSError:
            continue
    found = ctypes.util.find_library("fluidsynth")
    if found:
        try:
            ctypes.CDLL(found)
            return True
        except OSError:
            return False
    return False


def _probe_plugin_preset(plugin: SynthPlugin, preset: SynthPreset | None) -> tuple[bool, str, str | None, dict[str, Any] | None]:
    # Fast local probe for built-in fluidsynth plugin (avoids spawning 3 python procs on startup).
    if plugin.id == "fluidsynth" and os.path.dirname(plugin.plugin_dir) == BUILTIN_PLUGINS_DIR:
        if not shutil.which("fluidsynth"):
            return False, "fluidsynth not found in PATH", None, None
        pid = preset.id if preset is not None else None
        cfg = preset.config if preset is not None else {}
        sf2 = _resolve_sf_fast(pid, cfg)
        if not sf2:
            return False, f"SoundFont not found for '{pid}'", None, None
        caps_ovr = {"audio_return": "per_channel" if _has_libfluidsynth() else "none"}
        return True, "", sf2, caps_ovr

    cmd_args: list[str] = []
    if preset is not None:
        cmd_args.extend(["--preset", preset.id])
        if preset.config:
            cmd_args.extend(["--config", json.dumps(preset.config, ensure_ascii=False)])
    try:
        cmd = plugin.build_command("probe", *cmd_args)
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2.5)
    except Exception as exc:
        return False, str(exc), None, None
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-200:]
        return False, err or f"probe exited {proc.returncode}", None, None
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return False, "probe produced no output", None, None
    try:
        data = json.loads(lines[-1])
    except Exception as exc:
        return False, f"invalid probe JSON: {exc}", None, None
    avail = bool(data.get("available", data.get("ok", False)))
    reason = str(data.get("reason", ""))
    sf2 = data.get("soundfont")
    caps_ovr = data.get("capabilities") if isinstance(data.get("capabilities"), dict) else None
    return avail, reason, (str(sf2) if sf2 else None), caps_ovr


def _plugin_search_dirs(extra_dirs: list[str] | None = None) -> list[str]:
    dirs: list[str] = []
    env_dirs = os.environ.get("RCM98_PLUGIN_DIRS", "")
    for part in env_dirs.split(os.pathsep):
        p = part.strip()
        if p:
            dirs.append(os.path.abspath(os.path.expanduser(p)))
    if extra_dirs:
        for p in extra_dirs:
            if p:
                dirs.append(os.path.abspath(os.path.expanduser(p)))
    dirs.append(os.path.abspath(USER_PLUGINS_DIR))
    dirs.append(os.path.abspath(BUILTIN_PLUGINS_DIR))
    return dirs


def _builtin_virtual_plugins() -> dict[str, SynthPlugin]:
    midi_caps = SynthCapabilities(
        realtime=True, offline=False, gm=True, gs=True, mt32=True,
        bank_select=True, sysex_passthrough=True, bend_range_default=2, latency_ms=5.0,
    )
    null_caps = SynthCapabilities(
        realtime=False, offline=False, gm=False, gs=False, mt32=False,
        bank_select=False, sysex_passthrough=False, bend_range_default=2, latency_ms=0.0,
    )
    return {
        "midi_port": SynthPlugin(
            id="midi_port",
            name="External MIDI Port",
            description="Direct ALSA/rtmidi output port (realtime only).",
            capabilities=midi_caps,
            builtin=True,
        ),
        "null": SynthPlugin(
            id="null",
            name="Null (No Sound)",
            description="Silent transport backend.",
            capabilities=null_caps,
            builtin=True,
        ),
    }


def discover_plugins(extra_dirs: list[str] | None = None) -> dict[str, SynthPlugin]:
    """Discover manifest-based synth plugins plus built-in virtual backends."""
    found: dict[str, SynthPlugin] = {}
    for root in _plugin_search_dirs(extra_dirs):
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            pdir = os.path.join(root, entry)
            manifest_path = os.path.join(pdir, "plugin.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue
            pid = str(raw.get("id") or "").strip()
            if not pid or pid in found:
                continue
            exe = str(raw.get("executable") or "").strip()
            if not exe:
                continue
            base_caps = SynthCapabilities.from_dict(raw.get("capabilities"))
            plugin = SynthPlugin(
                id=pid,
                name=str(raw.get("name") or pid),
                version=str(raw.get("version") or "1.0.0"),
                description=str(raw.get("description") or ""),
                plugin_dir=pdir,
                executable=exe,
                runtime=str(raw.get("runtime") or ""),
                capabilities=base_caps,
                default_preset=raw.get("default_preset"),
                presets=[],
                builtin=False,
            )
            raw_presets = raw.get("presets") or []
            for rp in raw_presets:
                if not isinstance(rp, dict):
                    continue
                pr_id = str(rp.get("id") or "").strip()
                if not pr_id:
                    continue
                pr_name = str(rp.get("name") or pr_id)
                pr_short = str(rp.get("short_name") or pr_name[:12])
                pr_cfg = dict(rp.get("config") or {})
                pr_caps = SynthCapabilities.from_dict(rp.get("capabilities"), base=base_caps)
                preset = SynthPreset(
                    id=pr_id,
                    name=pr_name,
                    short_name=pr_short,
                    config=pr_cfg,
                    capabilities=pr_caps,
                )
                avail, reason, sf2, caps_ovr = _probe_plugin_preset(plugin, preset)
                preset.available = avail
                preset.reason = reason
                preset.resolved_soundfont = sf2
                if caps_ovr:
                    preset.capabilities = SynthCapabilities.from_dict(caps_ovr, base=preset.capabilities)
                plugin.presets.append(preset)
            if not plugin.presets:
                avail, reason, sf2, caps_ovr = _probe_plugin_preset(plugin, None)
                if caps_ovr:
                    plugin.capabilities = SynthCapabilities.from_dict(caps_ovr, base=plugin.capabilities)
                plugin.presets.append(
                    SynthPreset(
                        id="default",
                        name=plugin.name,
                        short_name=plugin.name[:12],
                        config={},
                        capabilities=plugin.capabilities,
                        available=avail,
                        reason=reason,
                        resolved_soundfont=sf2,
                    )
                )
                if plugin.default_preset is None:
                    plugin.default_preset = "default"
            found[pid] = plugin

    for vid, vplug in _builtin_virtual_plugins().items():
        if vid not in found:
            found[vid] = vplug
    return found


# ---------------------------------------------------------------------------
# Subprocess realtime backend
# ---------------------------------------------------------------------------
def _read_json_line_timeout(pipe, timeout: float = 8.0) -> dict[str, Any]:
    fd = pipe.fileno()
    deadline = time.monotonic() + max(0.2, float(timeout))
    buf = ""
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        r, _w, _x = select.select([fd], [], [], rem)
        if not r:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk.decode("utf-8", errors="replace")
        if "\n" in buf:
            line = buf.split("\n", 1)[0].strip()
            if line:
                return json.loads(line)
    raise SynthPluginError(f"timed out waiting for plugin ready JSON (got {buf[:120]!r})")


class SubprocessSynthBackend:
    """Crash-isolated realtime synth backend backed by a plugin subprocess."""

    def __init__(
        self,
        plugin: SynthPlugin,
        preset: SynthPreset | None,
        config: dict[str, Any] | None = None,
        *,
        gain: float = 0.6,
        ready_timeout: float = 8.0,
    ):
        self.plugin_id = plugin.id
        self.preset_id = preset.id if preset is not None else None
        self.capabilities = preset.capabilities if preset is not None else plugin.capabilities
        self.short_label = (preset.short_name if preset is not None else plugin.name[:12])
        self.name = f"{plugin.name}: {preset.name}" if preset is not None else plugin.name
        self.latency_ms = float(self.capabilities.latency_ms)
        self.soundfont: str | None = preset.resolved_soundfont if preset is not None else None
        self.mode = ""
        self._lock = threading.Lock()
        self._mido_port = None
        self._proc: subprocess.Popen | None = None
        self._closed = False

        merged_cfg = dict(preset.config if preset is not None else {})
        if config:
            merged_cfg.update(config)

        args: list[str] = []
        if self.preset_id is not None and not (self.preset_id == "default" and len(plugin.presets) == 1):
            args.extend(["--preset", self.preset_id])
        elif self.preset_id is not None:
            args.extend(["--preset", self.preset_id])
        if merged_cfg:
            args.extend(["--config", json.dumps(merged_cfg, ensure_ascii=False)])
        args.extend(["--gain", str(float(gain))])

        cmd = plugin.build_command("realtime", *args)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise SynthPluginError(f"failed to launch plugin '{plugin.id}': {exc}") from exc
        self._proc = proc

        try:
            ready = _read_json_line_timeout(proc.stdout, timeout=ready_timeout)
        except Exception as exc:
            stderr_txt = ""
            try:
                proc.terminate()
                _out, stderr_txt = proc.communicate(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._proc = None
            detail = (stderr_txt or "").strip()[-200:]
            raise SynthPluginError(f"plugin '{plugin.id}' failed to start: {exc} {detail}".strip()) from exc

        if not isinstance(ready, dict) or not ready.get("ok"):
            err = ready.get("error", "plugin reported failure") if isinstance(ready, dict) else "invalid response"
            self.close()
            raise SynthPluginError(f"plugin '{plugin.id}' startup error: {err}")

        self.mode = str(ready.get("mode") or "midi_port")
        if ready.get("soundfont"):
            self.soundfont = str(ready["soundfont"])
        if ready.get("latency_ms") is not None:
            self.latency_ms = float(ready["latency_ms"])

        if self.mode == "midi_port":
            port_name = str(ready.get("port") or "")
            if not port_name:
                self.close()
                raise SynthPluginError(f"plugin '{plugin.id}' returned empty midi_port name")
            try:
                self._mido_port = mido.open_output(port_name)
            except Exception as exc:
                self.close()
                raise SynthPluginError(f"failed to open plugin MIDI port {port_name!r}: {exc}") from exc
        elif self.mode == "stdio_midi":
            self._mido_port = None
        else:
            self.close()
            raise SynthPluginError(f"unsupported plugin realtime mode: {self.mode!r}")

    def send(self, msg) -> None:
        if self._closed:
            return
        if self._mido_port is not None:
            self._mido_port.send(msg)
            return
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        line = json.dumps({"cmd": "midi", "bytes": [int(b) for b in msg.bytes()]}) + "\n"
        with self._lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def send_sysex(self, data: bytes) -> None:
        if self._closed:
            return
        raw = bytes(data)
        if self._mido_port is not None:
            payload = raw[1:-1] if (raw[:1] == b"\xF0" and raw[-1:] == b"\xF7") else raw
            self._mido_port.send(mido.Message("sysex", data=list(payload)))
            return
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return
        line = json.dumps({"cmd": "sysex", "bytes": [int(b) for b in raw]}) + "\n"
        with self._lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._mido_port is not None:
            try:
                self._mido_port.close()
            except Exception:
                pass
            self._mido_port = None
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass


# ---------------------------------------------------------------------------
# Subprocess audio-return backend (per-track PCM over binary pipes)
# ---------------------------------------------------------------------------
def _read_exact_bin(stream, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
    return bytes(buf)


def _read_json_line_bin_timeout(stream, timeout: float = 10.0) -> dict[str, Any]:
    fd = stream.fileno()
    deadline = time.monotonic() + max(0.2, float(timeout))
    buf = bytearray()
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        r, _w, _x = select.select([fd], [], [], rem)
        if not r:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl >= 0:
            buf.extend(chunk[:nl])
            line = buf.decode("utf-8", errors="replace").strip()
            if line:
                return json.loads(line)
            buf.clear()
        else:
            buf.extend(chunk)
    raise SynthPluginError(
        f"timed out waiting for audio_return ready JSON (got {bytes(buf[:120])!r})"
    )


class AudioReturnSynthBackend:
    """Crash-isolated per-track audio-return synth backend over binary pipes."""

    def __init__(
        self,
        plugin: SynthPlugin,
        preset: SynthPreset | None,
        config: dict[str, Any] | None = None,
        *,
        sample_rate: int = 44100,
        block_size: int = 512,
        channels: int = 19,
        gain: float = 0.6,
        ready_timeout: float = 12.0,
    ):
        self.plugin = plugin
        self.preset = preset
        self.plugin_id = plugin.id
        self.preset_id = preset.id if preset is not None else None
        self.capabilities = preset.capabilities if preset is not None else plugin.capabilities
        self.short_label = preset.short_name if preset is not None else plugin.name[:12]
        self.name = f"{plugin.name}: {preset.name}" if preset is not None else plugin.name
        self.latency_ms = float(self.capabilities.latency_ms)
        self.soundfont: str | None = preset.resolved_soundfont if preset is not None else None
        self.sample_rate = int(sample_rate)
        self.block_size = int(block_size)
        self.gain = float(gain)
        self.config = dict(config or {})
        self.mode = "audio_return"
        self.audio_return = str(self.capabilities.audio_return or "per_channel")
        self.return_channels = int(channels)
        self._lock = threading.Lock()
        self._live_lock = threading.Lock()
        self._live_queue: deque[tuple[int, bytes]] = deque()
        self._stderr_tail = bytearray()
        self._closed = False
        self._proc: subprocess.Popen | None = None
        self._drum_map: list[bool] = [False] * int(channels)
        if 9 < int(channels):
            self._drum_map[9] = True

        merged_cfg = dict(preset.config if preset is not None else {})
        if config:
            merged_cfg.update(config)

        args: list[str] = [
            "--sr", str(self.sample_rate),
            "--block-size", str(self.block_size),
            "--channels", str(max(1, int(channels))),
            "--gain", str(self.gain),
        ]
        if self.preset_id is not None:
            args.extend(["--preset", self.preset_id])
        if merged_cfg:
            args.extend(["--config", json.dumps(merged_cfg, ensure_ascii=False)])

        cmd = plugin.build_command("audio_return", *args)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise SynthPluginError(f"failed to launch audio_return plugin '{plugin.id}': {exc}") from exc
        self._proc = proc

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                while True:
                    chunk = proc.stderr.read(1024)
                    if not chunk:
                        break
                    self._stderr_tail.extend(chunk)
                    if len(self._stderr_tail) > 4096:
                        del self._stderr_tail[:-4096]
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()

        try:
            ready = _read_json_line_bin_timeout(proc.stdout, timeout=ready_timeout)
        except Exception as exc:
            detail = bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()[-300:]
            self.close()
            raise SynthPluginError(
                f"audio_return plugin '{plugin.id}' failed to start: {exc} {detail}".strip()
            ) from exc

        if not isinstance(ready, dict) or not ready.get("ok"):
            err = ready.get("error", "plugin reported failure") if isinstance(ready, dict) else "invalid response"
            self.close()
            raise SynthPluginError(f"audio_return plugin '{plugin.id}' startup error: {err}")

        self.return_channels = int(ready.get("return_channels", channels))
        self.audio_return = str(ready.get("audio_return", self.audio_return))
        if ready.get("soundfont"):
            self.soundfont = str(ready["soundfont"])
        if ready.get("latency_ms") is not None:
            self.latency_ms = float(ready["latency_ms"])

    def configure_channels(self, drum_map: list[bool]) -> None:
        if self._closed:
            return
        self._drum_map = [bool(x) for x in drum_map]
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
                return
            payload = b"T" + struct.pack("<H", len(self._drum_map)) + bytes(
                1 if d else 0 for d in self._drum_map
            )
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                ack = _read_exact_bin(proc.stdout, 1)
                if ack != b"K":
                    raise SynthPluginError(f"configure_channels unexpected ack: {ack!r}")
            except OSError as exc:
                raise SynthPluginError(f"audio_return configure_channels failed: {exc}") from exc

    def reset(self) -> None:
        if self._closed:
            return
        with self._live_lock:
            self._live_queue.clear()
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
                return
            try:
                proc.stdin.write(b"X")
                proc.stdin.flush()
                ack = _read_exact_bin(proc.stdout, 1)
                if ack != b"K":
                    raise SynthPluginError(f"reset unexpected ack: {ack!r}")
            except OSError as exc:
                raise SynthPluginError(f"audio_return reset failed: {exc}") from exc

    def enqueue_live_event(self, vch: int, raw_bytes: bytes) -> None:
        if self._closed:
            return
        with self._live_lock:
            self._live_queue.append((int(vch), bytes(raw_bytes)))

    def drain_live_events(self) -> list[tuple[int, int, bytes]]:
        out: list[tuple[int, int, bytes]] = []
        with self._live_lock:
            while self._live_queue:
                vch, raw = self._live_queue.popleft()
                out.append((0, vch, raw))
        return out

    def send(self, msg) -> None:
        raw = bytes(int(b) for b in msg.bytes())
        vch = int(getattr(msg, "channel", 0))
        self.enqueue_live_event(vch, raw)

    def send_sysex(self, data: bytes) -> None:
        raw = bytes(data)
        if not raw.startswith(b"\xF0"):
            raw = b"\xF0" + raw + b"\xF7"
        self.enqueue_live_event(0, raw)

    def send_events_and_render(
        self,
        frames: int,
        events: list[tuple[int, int, bytes]] | None = None,
    ) -> dict[int, Any]:
        """Send sample-offset MIDI events and return {vch: (frames, 2) float32}."""
        import numpy as np

        if self._closed or frames <= 0:
            return {}
        ev_list = list(events or [])
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
                return {}
            buf = bytearray(b"R")
            buf.extend(struct.pack("<IH", int(frames), len(ev_list)))
            for off, vch, raw in ev_list:
                rb = bytes(raw)
                buf.extend(struct.pack("<HHH", max(0, int(off)), max(0, int(vch)), len(rb)))
                if rb:
                    buf.extend(rb)
            try:
                proc.stdin.write(buf)
                proc.stdin.flush()
                hdr = _read_exact_bin(proc.stdout, 6)
                if len(hdr) < 6:
                    raise SynthPluginError("audio_return EOF reading header")
                magic, n_act = struct.unpack("<4sH", hdr)
                if magic != b"ARET":
                    raise SynthPluginError(f"audio_return bad magic: {magic!r}")
                if n_act == 0:
                    return {}
                ids_raw = _read_exact_bin(proc.stdout, 2 * n_act)
                if len(ids_raw) < 2 * n_act:
                    raise SynthPluginError("audio_return EOF reading channel IDs")
                ch_ids = struct.unpack(f"<{n_act}H", ids_raw)
                pcm_bytes = n_act * int(frames) * 2 * 4
                pcm_raw = _read_exact_bin(proc.stdout, pcm_bytes)
                if len(pcm_raw) < pcm_bytes:
                    raise SynthPluginError("audio_return EOF reading PCM payload")
            except OSError as exc:
                raise SynthPluginError(f"audio_return IPC error: {exc}") from exc

        arr = np.frombuffer(pcm_raw, dtype=np.float32).reshape(n_act, int(frames), 2).copy()
        return {int(ch_ids[i]): arr[i] for i in range(n_act)}

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(b"Q")
                    proc.stdin.flush()
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass


def open_audio_return_plugin(
    plugin: SynthPlugin,
    preset_id: str | None,
    *,
    sample_rate: int = 44100,
    block_size: int = 512,
    channels: int = 19,
    gain: float = 0.6,
    config: dict[str, Any] | None = None,
) -> AudioReturnSynthBackend:
    """Launch an audio_return subprocess plugin for offline or realtime mixing."""
    if plugin.builtin:
        raise SynthPluginError(f"built-in backend '{plugin.id}' does not support audio_return")
    preset = plugin.get_preset(preset_id)
    caps = preset.capabilities if preset is not None else plugin.capabilities
    if caps.audio_return == "none":
        raise SynthPluginError(f"plugin '{plugin.id}' does not declare audio_return capability")
    return AudioReturnSynthBackend(
        plugin,
        preset,
        config=config,
        sample_rate=sample_rate,
        block_size=block_size,
        channels=channels,
        gain=gain,
    )


# ---------------------------------------------------------------------------
# Offline SMF -> WAV rendering via subprocess plugin
# ---------------------------------------------------------------------------
def render_smf_with_plugin(
    plugin: SynthPlugin,
    preset_id: str | None,
    mid_path: str,
    wav_path: str,
    *,
    sample_rate: int = 44100,
    gain: float = 0.6,
    config: dict[str, Any] | None = None,
    timeout_sec: float = 120.0,
) -> dict[str, Any]:
    """Render an SMF file to WAV via a plugin subprocess."""
    if plugin.builtin:
        raise SynthPluginError(f"built-in backend '{plugin.id}' does not support offline rendering")
    preset = plugin.get_preset(preset_id)
    caps = preset.capabilities if preset is not None else plugin.capabilities
    if not caps.offline:
        raise SynthPluginError(f"plugin '{plugin.id}' does not declare offline rendering capability")

    merged_cfg = dict(preset.config if preset is not None else {})
    if config:
        merged_cfg.update(config)

    args = [
        "--mid", os.path.abspath(os.path.expanduser(mid_path)),
        "--out", os.path.abspath(os.path.expanduser(wav_path)),
        "--sr", str(int(sample_rate)),
        "--gain", str(float(gain)),
    ]
    eff_preset = preset.id if preset is not None else preset_id
    if eff_preset is not None:
        args.extend(["--preset", eff_preset])
    if merged_cfg:
        args.extend(["--config", json.dumps(merged_cfg, ensure_ascii=False)])

    cmd = plugin.build_command("render", *args)
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise SynthPluginError(f"plugin '{plugin.id}' render timed out after {timeout_sec:.0f}s") from exc
    except OSError as exc:
        raise SynthPluginError(f"failed to launch plugin '{plugin.id}': {exc}") from exc

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    parsed: dict[str, Any] | None = None
    if lines:
        try:
            obj = json.loads(lines[-1])
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            parsed = None

    if proc.returncode != 0 or parsed is None or not parsed.get("ok"):
        err = (
            parsed.get("error") if (parsed and parsed.get("error"))
            else (proc.stderr or proc.stdout or "").strip()[-400:]
        )
        raise SynthPluginError(f"plugin '{plugin.id}' render failed (rc={proc.returncode}): {err}")
    if not os.path.isfile(wav_path) or os.path.getsize(wav_path) <= 44:
        raise SynthPluginError(f"plugin '{plugin.id}' produced missing/empty WAV: {wav_path}")
    return parsed


# ---------------------------------------------------------------------------
# Song persistence & compatibility helpers
# ---------------------------------------------------------------------------
def get_song_synth(song: model.Song | None) -> dict[str, Any] | None:
    if song is None:
        return None
    extras = getattr(song, "sidecar_extras", None)
    if not isinstance(extras, dict):
        return None
    raw = extras.get("synth")
    if isinstance(raw, dict) and raw.get("plugin"):
        return dict(raw)
    return None


def set_song_synth(
    song: model.Song,
    plugin_id: str | None,
    preset_id: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(getattr(song, "sidecar_extras", None), dict):
        song.sidecar_extras = {}
    if plugin_id is None:
        song.sidecar_extras.pop("synth", None)
        return None
    entry: dict[str, Any] = {"plugin": str(plugin_id)}
    if preset_id is not None:
        entry["preset"] = str(preset_id)
    if config:
        entry["config"] = dict(config)
    song.sidecar_extras["synth"] = entry
    return entry


def check_song_compatibility(
    song: model.Song,
    caps: SynthCapabilities,
    label: str = "",
) -> list[str]:
    warnings: list[str] = []
    kind = mt32gm.song_kind(song)
    who = label or "selected synth"
    if kind == "gs" and not caps.gs:
        warnings.append(f"GS song on non-GS synth ({who}); GS banks/SysEx mapped to GM")
    if kind == "mt32" and not caps.mt32:
        warnings.append(f"MT-32 song on non-MT32 synth ({who}); programs mapped to GM")
    if not caps.realtime:
        warnings.append(f"Synth ({who}) does not support realtime playback (offline/silent only)")
    return warnings


def recommended_gm_translate(song: model.Song, caps: SynthCapabilities) -> bool:
    kind = mt32gm.song_kind(song)
    if kind == "mt32":
        return not caps.mt32
    if kind == "gs":
        return not caps.gs
    return False


# ---------------------------------------------------------------------------
# SynthManager
# ---------------------------------------------------------------------------
class SynthManager:
    """Manages discovered synth plugins, active selection, and realtime launch."""

    def __init__(self, extra_dirs: list[str] | None = None):
        self._extra_dirs = list(extra_dirs or [])
        self.registry: dict[str, SynthPlugin] = discover_plugins(self._extra_dirs)
        self.active_plugin_id: str = "null"
        self.active_preset_id: str | None = None
        self.active_config: dict[str, Any] = {}
        self.active_capabilities: SynthCapabilities = SynthCapabilities()
        self.active_label: str = "null (no sound)"
        self.active_short_label: str = "null"
        self.active_soundfont: str | None = None

    def refresh(self) -> dict[str, SynthPlugin]:
        self.registry = discover_plugins(self._extra_dirs)
        return self.registry

    def catalog(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        # Stable ordering: fluidsynth first, then third-party, then virtual builtins
        keys = sorted(
            self.registry.keys(),
            key=lambda k: (
                0 if k == "fluidsynth" else (2 if self.registry[k].builtin else 1),
                k,
            ),
        )
        for pid in keys:
            plug = self.registry[pid]
            presets_out = []
            for pr in plug.presets:
                presets_out.append({
                    "id": pr.id,
                    "name": pr.name,
                    "short_name": pr.short_name,
                    "available": bool(pr.available),
                    "reason": pr.reason,
                    "soundfont": pr.resolved_soundfont,
                    "capabilities": pr.capabilities.to_dict(),
                    "badges": pr.capabilities.badges(),
                })
            out.append({
                "id": plug.id,
                "name": plug.name,
                "version": plug.version,
                "description": plug.description,
                "builtin": bool(plug.builtin),
                "default_preset": plug.default_preset,
                "capabilities": plug.capabilities.to_dict(),
                "badges": plug.capabilities.badges(),
                "presets": presets_out,
            })
        return out

    def resolve_selection(
        self,
        song: model.Song | None = None,
        plugin_id: str | None = None,
        preset_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> tuple[SynthPlugin, SynthPreset | None, dict[str, Any], SynthCapabilities]:
        saved = get_song_synth(song)
        eff_plugin = plugin_id or (saved.get("plugin") if saved else None) or DEFAULT_PLUGIN_ID
        if plugin_id is not None:
            eff_preset = preset_id
            eff_cfg = dict(config or {})
        elif saved:
            eff_preset = preset_id if preset_id is not None else saved.get("preset")
            eff_cfg = dict(saved.get("config") or {})
            if config:
                eff_cfg.update(config)
        else:
            eff_preset = preset_id if preset_id is not None else (DEFAULT_PRESET_ID if eff_plugin == DEFAULT_PLUGIN_ID else None)
            eff_cfg = dict(config or {})

        if eff_plugin not in self.registry:
            self.refresh()
        plug = self.registry.get(eff_plugin)
        if plug is None:
            raise SynthPluginError(f"unknown synth plugin: {eff_plugin!r}")
        preset = plug.get_preset(eff_preset)
        if eff_preset is not None and not plug.builtin and preset is None:
            raise SynthPluginError(f"unknown preset {eff_preset!r} for plugin {eff_plugin!r}")
        caps = preset.capabilities if preset is not None else plug.capabilities
        return plug, preset, eff_cfg, caps

    def set_active_metadata(
        self,
        plug: SynthPlugin,
        preset: SynthPreset | None,
        config: dict[str, Any] | None = None,
        *,
        soundfont: str | None = None,
        label_override: str | None = None,
        short_override: str | None = None,
    ) -> None:
        self.active_plugin_id = plug.id
        self.active_preset_id = preset.id if preset is not None else None
        self.active_config = dict(config or {})
        self.active_capabilities = preset.capabilities if preset is not None else plug.capabilities
        self.active_label = label_override or (
            f"{plug.name}: {preset.name}" if preset is not None else plug.name
        )
        self.active_short_label = short_override or (
            preset.short_name if preset is not None else ("null" if plug.id == "null" else plug.name[:12])
        )
        self.active_soundfont = soundfont if soundfont is not None else (
            preset.resolved_soundfont if preset is not None else None
        )

    def active_dict(self, song: model.Song | None = None) -> dict[str, Any]:
        warnings = check_song_compatibility(song, self.active_capabilities, self.active_label) if song is not None else []
        return {
            "plugin": self.active_plugin_id,
            "preset": self.active_preset_id,
            "name": self.active_label,
            "short_label": self.active_short_label,
            "latency_ms": float(self.active_capabilities.latency_ms),
            "soundfont": self.active_soundfont,
            "capabilities": self.active_capabilities.to_dict(),
            "warnings": warnings,
        }

    def start_realtime(
        self,
        plugin_id: str,
        preset_id: str | None = None,
        config: dict[str, Any] | None = None,
        *,
        gain: float = 0.6,
        null_mode: bool = False,
    ) -> tuple[Any, dict[str, Any]]:
        from . import player as player_mod

        plug, preset, eff_cfg, caps = self.resolve_selection(
            None, plugin_id=plugin_id, preset_id=preset_id, config=config
        )
        if plug.id == "null":
            backend = player_mod.NullBackend("selected null")
            self.set_active_metadata(plug, None, {}, soundfont=None, label_override="null (no sound)", short_override="null")
            return backend, {"message": "Output: null (no sound)", "synth": self.active_dict()}

        if plug.id == "midi_port":
            port_sub = eff_cfg.get("port") or preset_id
            backend, info = player_mod.open_output(port_sub)
            is_null = isinstance(backend, player_mod.NullBackend)
            self.set_active_metadata(
                plug if not is_null else self.registry["null"],
                None,
                eff_cfg if not is_null else {},
                label_override=backend.name,
                short_override=("null" if is_null else (port_sub or backend.name)[:12]),
            )
            return backend, {"message": info, "synth": self.active_dict()}

        if not caps.realtime:
            backend = player_mod.NullBackend("offline-only synth")
            self.set_active_metadata(plug, preset, eff_cfg)
            return backend, {
                "message": f"Synth {self.active_label} is offline-only (realtime silent)",
                "synth": self.active_dict(),
            }

        if null_mode:
            backend = player_mod.NullBackend("null mode")
            self.set_active_metadata(plug, preset, eff_cfg)
            return backend, {
                "message": f"Synth selected (null audio mode): {self.active_label}",
                "synth": self.active_dict(),
            }

        if caps.audio_return != "none" and not plug.builtin:
            try:
                backend = AudioReturnSynthBackend(
                    plug, preset, eff_cfg,
                    sample_rate=44100, block_size=512, channels=19, gain=gain,
                )
                self.set_active_metadata(plug, preset, eff_cfg, soundfont=backend.soundfont)
                return backend, {
                    "message": f"Synth started (audio-return): {self.active_label}",
                    "synth": self.active_dict(),
                }
            except SynthPluginError:
                # Fall back to legacy midi_port mode if audio_return fails to start.
                pass

        backend = SubprocessSynthBackend(plug, preset, eff_cfg, gain=gain)
        self.set_active_metadata(plug, preset, eff_cfg, soundfont=backend.soundfont)
        return backend, {
            "message": f"Synth started: {self.active_label}",
            "synth": self.active_dict(),
        }

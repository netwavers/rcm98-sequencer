#!/usr/bin/env python3
"""RCM98-style TUI MIDI sequencer -- entry point.

Usage: python main.py [file.rcp|file.r36|file.g36|file.mid] [--mcp-ipc [socket]]
       (no arguments or --new starts a new blank song)
"""

import curses
import locale
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from rcm98 import format_rcp, format_smf, model, synth_plugin  # noqa: E402
from rcm98.app import run_app  # noqa: E402
from rcm98.ipc import DEFAULT_IPC_SOCKET  # noqa: E402
from rcm98.model import RcmError  # noqa: E402
from rcm98 import player as player_mod  # noqa: E402


def _parse_args(argv):
    ipc_socket = None
    pos = []
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            return None, None, True
        if arg == "--mcp-ipc":
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                ipc_socket = argv[i + 1]
                i += 2
            else:
                ipc_socket = DEFAULT_IPC_SOCKET
                i += 1
            continue
        if arg.startswith("--mcp-ipc="):
            ipc_socket = arg.split("=", 1)[1] or DEFAULT_IPC_SOCKET
            i += 1
            continue
        pos.append(arg)
        i += 1
    return pos, ipc_socket, False


def main(argv):
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    pos, ipc_socket, show_help = _parse_args(argv)
    if show_help or pos is None:
        print(__doc__.strip())
        return 0 if show_help else 2
    if len(pos) == 0 or (len(pos) == 1 and pos[0] in ("--new", "-n")):
        song = model.new_song()
    elif len(pos) == 1:
        path = pos[0]
        lower = path.lower()
        try:
            if lower.endswith((".mid", ".midi")):
                song = format_smf.load_file(path)
            else:
                song = format_rcp.load_file(path)
        except RcmError as exc:
            print(f"Cannot load {path}: {exc}")
            for warning in getattr(exc, "warnings", []):
                print(f"  {warning}")
            return 1
        except OSError as exc:
            print(f"Cannot load {path}: {exc}")
            return 1
    else:
        print(__doc__.strip())
        return 2

    # Output selection via SynthPlugin host (per-song sidecar -> FluidSynth/FluidR3 -> MIDI port -> null).
    sm = synth_plugin.SynthManager()
    backend = None
    info = ""
    gm_translate = False
    try:
        plug, preset, cfg, caps = sm.resolve_selection(song)
        backend, res_info = sm.start_realtime(
            plug.id, preset.id if preset else None, cfg
        )
        info = res_info.get("message", "")
        gm_translate = synth_plugin.recommended_gm_translate(song, caps)
    except synth_plugin.SynthPluginError as exc:
        info = str(exc)
        backend = None
    if backend is None:
        backend, info2 = player_mod.open_output()
        is_null = isinstance(backend, player_mod.NullBackend)
        key = "null" if is_null else "midi_port"
        if key in sm.registry:
            sm.set_active_metadata(
                sm.registry[key], None, {},
                label_override=backend.name,
                short_override=("null" if is_null else backend.name[:12]),
            )
        info = f"{info} {info2}".strip() if info else info2

    try:
        curses.wrapper(run_app, song, backend, info, gm_translate, ipc_socket, sm)
    finally:
        try:
            backend.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

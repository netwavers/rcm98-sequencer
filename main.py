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

from rcm98 import format_rcp, format_smf, model  # noqa: E402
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

    # Output selection: FluidSynth (if installed) -> existing port -> null.
    backend = None
    info = ""
    proc = None
    gm_translate = False
    soundfonts = player_mod.find_soundfonts()
    if player_mod.find_fluidsynth() and soundfonts:
        backend, proc, info = player_mod.start_fluidsynth(soundfonts[0])
        # FluidSynth is a GM synth: translate MT-32 songs by default.
        gm_translate = backend is not None
    if backend is None:
        backend, info2 = player_mod.open_output()
        info = f"{info} {info2}".strip() if info else info2

    try:
        curses.wrapper(run_app, song, backend, info, gm_translate, ipc_socket)
    finally:
        if proc is not None:
            proc.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

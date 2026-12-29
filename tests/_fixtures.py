"""Shared synthetic fixtures & optional local corpus helpers for tests.

Copyrighted real-world songs under ``tests/refs_corpus2/`` are intentionally
gitignored so the public repository stays clean.  Tests use the zero-copyright
generators here whenever ``tests/refs_corpus2/`` is absent (e.g. a fresh clone
or CI VM), while automatically running the full corpus regression assertions
when the local corpus is present.
"""

from __future__ import annotations

import glob
import os

from rcm98 import format_ctrl, format_rcp_export, model, synth_plugin

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORPUS_DIR = os.path.join(ROOT, "tests", "refs_corpus2")


def corpus_path(name: str) -> str | None:
    """Return path to a file under tests/refs_corpus2 if it exists, else None."""
    p = os.path.join(CORPUS_DIR, name)
    return p if os.path.isfile(p) else None


def has_corpus() -> bool:
    """True if tests/refs_corpus2 exists and contains at least one song/ctrl file."""
    if not os.path.isdir(CORPUS_DIR):
        return False
    for entry in os.listdir(CORPUS_DIR):
        if entry.lower().endswith((".rcp", ".r36", ".g36", ".gsd", ".cm6")):
            return True
    return False


def pick_sf_preset(
    prefer: tuple[str, ...] = ("timgm6mb", "fluidr3", "generaluser_gs"),
) -> tuple[str | None, str | None]:
    """Find the first installed FluidSynth preset SoundFont on this machine."""
    try:
        sm = synth_plugin.SynthManager()
        fs = sm.registry.get("fluidsynth")
    except Exception:
        return None, None
    if fs is None:
        return None, None

    env_sf = os.environ.get("RCM98_SOUNDFONT", "").strip()
    preset_ids = list(prefer) + [p.id for p in fs.presets if p.id not in prefer]
    seen: set[str] = set()
    for pid in preset_ids:
        if pid in seen:
            continue
        seen.add(pid)
        preset = fs.get_preset(pid)
        if preset is None:
            continue
        cands = list(preset.config.get("soundfont_candidates") or [])
        if env_sf:
            cands.insert(0, env_sf)
        for pat in cands:
            exp = os.path.expanduser(str(pat))
            matches = sorted(glob.glob(exp)) if any(c in exp for c in "*?[") else [exp]
            for m in matches:
                if os.path.isfile(m):
                    return pid, m
    return None, None


def has_sf_preset(preset_id: str) -> bool:
    """True if a specific FluidSynth preset has an installed .sf2 file."""
    pid, path = pick_sf_preset(prefer=(preset_id,))
    return pid == preset_id and path is not None and os.path.isfile(path)


def make_synthetic_gs_song(
    tmp_dir: str,
    *,
    stem: str = "SYNTH_GS",
    tb: int = 480,
) -> tuple[str, str]:
    """Generate an original F-major GS song + companion .GSD file in ``tmp_dir``.

    Includes:
      - Track 1 (ch 9 / CH10): 2 bars of drums (companion .GSD emits frame-0 GS Reset SysEx)
      - Track 2 (ch 1 / CH2): F major bass line (with Bb in meas 2) + CC7/CC10
      - Track 3 (ch 2 / CH3): F major lead melody + CC7/CC91
      - Track 4 (ch 3 / CH4): Synth bass line (GSD bank_msb=127, program=38)
    Returns ``(song_path, gsd_path)``.
    """
    q = tb
    e = max(1, tb // 2)
    gt_q = max(1, q - max(1, q // 8))
    gt_e = max(1, e - max(1, e // 8))

    song = model.new_song(title=stem, tracks=4, time_base=tb, tempo=120.0)
    song.key = model.parse_key_name("F")

    # Track 1: Drums (CH10, midi_ch=9) — companion .GSD emits frame-0 GS Reset SysEx,
    # matching real GRAD94.RCP (no mid-song TR_EXCL Reset at tick 1920 wiping gsd_part_params).
    t0 = song.tracks[0]
    t0.midi_ch = 9
    t0.memo = b"Drums"
    t0.measures = [
        [
            (36, 0, gt_q, 110),
            (42, q, gt_q, 80),
            (38, q, gt_q, 105),
            (42, q, gt_q, 80),
            (36, q, gt_q, 110),
        ],
        [
            (36, 0, gt_q, 110),
            (42, q, gt_q, 80),
            (38, q, gt_q, 105),
            (42, q, gt_q, 80),
            (36, q, gt_q, 110),
        ],
    ]
    model.rebuild_extracted(t0)

    # Track 2: Bass (CH2, midi_ch=1) — F major with Bb2 in measure 2
    t1 = song.tracks[1]
    t1.midi_ch = 1
    t1.memo = b"Fretless Bass"
    t1.measures = [
        [
            (model.CONTROL, 0, 7, 96),
            (model.CONTROL, 0, 10, 64),
            (41, q, gt_q, 100),   # F2
            (48, q, gt_q, 96),    # C3
            (41, q, gt_q, 100),   # F2
            (45, q, gt_q, 98),    # A2
        ],
        [
            (46, q, gt_q, 100),   # Bb2
            (48, q, gt_q, 96),    # C3
            (45, q, gt_q, 98),    # A2
            (41, q, gt_q, 100),   # F2
        ],
    ]
    model.rebuild_extracted(t1)

    # Track 3: Lead (CH3, midi_ch=2) — clearly F major for K-S key detection
    t2 = song.tracks[2]
    t2.midi_ch = 2
    t2.memo = b"Harmonica"
    t2.measures = [
        [
            (model.CONTROL, 0, 7, 100),
            (model.CONTROL, 0, 91, 40),
            (65, e, gt_e, 105),   # F4
            (69, e, gt_e, 100),   # A4
            (72, q, gt_q, 110),   # C5
            (70, e, gt_e, 98),    # Bb4
            (69, e, gt_e, 100),   # A4
            (65, q, gt_q, 105),   # F4
        ],
        [
            (69, q, gt_q, 102),   # A4
            (65, q, gt_q, 105),   # F4
            (67, e, gt_e, 95),    # G4
            (69, e, gt_e, 100),   # A4
            (65, q, gt_q, 108),   # F4
        ],
    ]
    model.rebuild_extracted(t2)

    # Track 4: Synth Bass (CH4, midi_ch=3) — bank_msb=127, program=38 in GSD
    t3 = song.tracks[3]
    t3.midi_ch = 3
    t3.memo = b"Synth Bass"
    t3.measures = [
        [
            (41, q, gt_q, 90),
            (48, q, gt_q, 88),
            (41, q, gt_q, 90),
            (48, q, gt_q, 88),
        ],
        [
            (46, q, gt_q, 92),
            (48, q, gt_q, 90),
            (41, q, gt_q, 92),
            (41, q, gt_q, 90),
        ],
    ]
    model.rebuild_extracted(t3)

    # Companion .GSD control file with non-default params (incl. bank_msb=127, bend=12)
    gsd_name = f"{stem}.GSD"
    gbuf = format_ctrl.new_gsd_bytes()
    format_ctrl.gsd_set_system(gbuf, rev_macro=3, rev_level=72, cho_level=70)
    format_ctrl.gsd_set_part(gbuf, 0, bend=12)
    format_ctrl.gsd_set_part(
        gbuf, 1, program=35, volume=96, reverb=10, chorus=10, bend=12, voice_reserve=2,
    )
    format_ctrl.gsd_set_part(
        gbuf, 2, program=22, volume=100, reverb=50, chorus=20, bend=12, voice_reserve=2,
    )
    format_ctrl.gsd_set_part(
        gbuf, 3, bank_msb=127, program=38, volume=92, pan=50,
        reverb=30, chorus=15, bend=12, voice_reserve=2,
    )
    format_ctrl.gsd_set_part(
        gbuf, 9, program=0, volume=92, reverb=85, bend=12, voice_reserve=2,
    )
    format_ctrl.gsd_set_drum(gbuf, 0, 37, pan=59)

    os.makedirs(tmp_dir, exist_ok=True)
    gsd_path = os.path.join(tmp_dir, gsd_name)
    with open(gsd_path, "wb") as fh:
        fh.write(bytes(gbuf))

    song.ctrl_names["GSD"] = gsd_name.encode("ascii")
    if tb == 48:
        song_path = os.path.join(tmp_dir, f"{stem}.RCP")
        format_rcp_export.export_rcp(song, song_path)
    else:
        song_path = os.path.join(tmp_dir, f"{stem}.G36")
        format_rcp_export.export_g36(song, song_path)
    return song_path, gsd_path


def make_synthetic_cm6_song(
    tmp_dir: str,
    *,
    stem: str = "SYNTH_CM",
) -> tuple[str, str]:
    """Generate an original MT-32 / CM-64 song + companion .CM6 file in ``tmp_dir``.

    Parts & channels match key assertions in mixer/ctrl tests:
      - Part 1 (midi_ch=1): grp=0, num=59 (Guitar 1 -> GM 24)
      - Part 3 (midi_ch=3): grp=0, num=50 (Str Sect 3 -> GM 49)
      - Part 4 (midi_ch=4): grp=1, num=9  (Flute 2 -> GM 73)
    Returns ``(song_path, cm6_path)``.
    """
    tb = 480
    q = tb
    gt_q = q - 40
    song = model.new_song(title=stem, tracks=5, time_base=tb, tempo=120.0)
    song.key = model.parse_key_name("C")

    for ti in range(5):
        t = song.tracks[ti]
        t.midi_ch = ti
        t.memo = f"TRK {ti + 1}".encode("ascii")
        if ti in (1, 3, 4):
            base_note = {1: 52, 3: 60, 4: 72}[ti]
            t.measures = [
                [
                    (base_note, q, gt_q, 96),
                    (base_note + 4, q, gt_q, 96),
                    (base_note + 7, q, gt_q, 96),
                    (base_note + 12, q, gt_q, 96),
                ]
            ]
        else:
            t.measures = [[]]
        model.rebuild_extracted(t)

    cm6_name = f"{stem}.CM6"
    cbuf = format_ctrl.new_cm6_bytes()
    format_ctrl.cm6_set_part(cbuf, 0, midi_ch=1, grp=0, num=59, level=70, pan=3, bend=12)
    format_ctrl.cm6_set_part(cbuf, 2, midi_ch=3, grp=0, num=50, level=65, pan=4, bend=12)
    format_ctrl.cm6_set_part(cbuf, 3, midi_ch=4, grp=1, num=9, level=95, pan=6, bend=12)
    format_ctrl.cm6_set_timbre_name(cbuf, 0, "SynthLead ")

    os.makedirs(tmp_dir, exist_ok=True)
    cm6_path = os.path.join(tmp_dir, cm6_name)
    with open(cm6_path, "wb") as fh:
        fh.write(bytes(cbuf))

    song.ctrl_names["CM6"] = cm6_name.encode("ascii")
    song_path = os.path.join(tmp_dir, f"{stem}.G36")
    format_rcp_export.export_g36(song, song_path)
    return song_path, cm6_path

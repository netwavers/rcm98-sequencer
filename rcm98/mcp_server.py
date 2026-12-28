"""MCP stdio server exposing full control of RCM98 (23 tools + 3 resources).

Supports two execution modes using the exact same tool schema:
  - Mode A (headless): hosts a local SessionController (with lazy audio).
  - Mode B (live TUI): forwards every call over Unix-domain IPC to a running
    `main.py --mcp-ipc <socket>` process so edits reflect live on screen.

Compatible with MCP Python SDK 2.x (`from mcp.server.mcpserver import MCPServer`).
Never write non-protocol output to stdout.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from .controller import SessionController
from .ipc import IpcClient


def build_server(
    *,
    controller: SessionController | None = None,
    ipc_client: IpcClient | None = None,
) -> MCPServer:
    """Create an MCPServer bound to either a local controller or an IPC client."""
    if controller is None and ipc_client is None:
        controller = SessionController()

    mcp = MCPServer(
        "rcm98-sequencer",
        instructions=(
            "Full-control MCP server for the RCM98-style TUI MIDI sequencer. "
            "Internal resolution is unified to TB480 (quarter note = 480 ticks, "
            "eighth = 240, sixteenth = 120; 4/4 measure = 1920 ticks). "
            "Default save format is .g36 (.rcp is legacy TB48 export with lossy warnings). "
            "Tempo supports fractional BPM (e.g. 117.5). "
            "Track numbers and measure numbers are 1-based. "
            "event_idx / after_idx / start_idx / end_idx are 0-based "
            "(after_idx=-1 inserts at the start of a measure). "
            "All editing tools record Undo steps (use song_history op='undo'). "
            "song_save refuses to overwrite existing files unless overwrite=True."
        ),
    )

    def _call(method: str, **params: Any) -> dict[str, Any]:
        if ipc_client is not None:
            return ipc_client.call(method, params)
        assert controller is not None
        return controller.dispatch(method, params)

    def _read_res(uri: str) -> str:
        res = _call("__resource__", uri=uri)
        if res.get("ok"):
            return str(res.get("text", ""))
        return json.dumps(res, ensure_ascii=False, indent=2)

    # -- A. Song / File / History (6) -------------------------------------
    @mcp.tool()
    def song_new(
        title: str = "UNTITLED",
        tracks: int = 18,
        time_base: int = 480,
        tempo: float = 120.0,
        beat_n: int = 4,
        beat_d: int = 4,
        key: str = "C",
    ) -> dict[str, Any]:
        """Create a new blank song (TB480 fixed; tempo supports fractional BPM like 117.5). Resets undo history and playback."""
        return _call(
            "song_new",
            title=title, tracks=tracks, time_base=time_base,
            tempo=tempo, beat_n=beat_n, beat_d=beat_d, key=key,
        )

    @mcp.tool()
    def song_load(path: str) -> dict[str, Any]:
        """Load an .rcp, .r36, .g36, .mid, or .midi file (automatically normalized to internal TB480)."""
        return _call("song_load", path=path)

    @mcp.tool()
    def song_save(path: str, overwrite: bool = False) -> dict[str, Any]:
        """Save the song; format is chosen by extension (.g36 recommended, .mid, or legacy TB48 .rcp/.r36 with quantization warnings). Refuses overwrite unless overwrite=True."""
        return _call("song_save", path=path, overwrite=overwrite)

    @mcp.tool()
    def song_info() -> dict[str, Any]:
        """Return song metadata, all track summaries (1-based), dirty flag, undo/redo depth, and player status."""
        return _call("song_info")

    @mcp.tool()
    def song_config(
        title: str | None = None,
        tempo: float | None = None,
        beat: str | None = None,
        key: str | None = None,
        time_base: int | None = None,
        play_bias: int | None = None,
        auto_key: bool = False,
        section_op: str | None = None,
        section_meas: int | None = None,
        section_name: str | None = None,
        section_lyrics: str | None = None,
        sections: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Update song header fields and section markers. tempo accepts fractional BPM (e.g. 117.5); time_base is fixed to 480; auto_key=True detects key. section_op: 'list'|'set'|'remove'|'clear'|'import_suno' (1-based section_meas, Suno bracket tags in section_lyrics). sections: [{meas|time_sec, name, lyrics?}]."""
        return _call(
            "song_config",
            title=title, tempo=tempo, beat=beat, key=key,
            time_base=time_base, play_bias=play_bias, auto_key=auto_key,
            section_op=section_op, section_meas=section_meas,
            section_name=section_name, section_lyrics=section_lyrics,
            sections=sections,
        )

    @mcp.tool()
    def song_history(op: str) -> dict[str, Any]:
        """Undo or redo the last edit operation. op: 'undo' or 'redo'."""
        return _call("song_history", op=op)

    # -- B. Track Management (2) ------------------------------------------
    @mcp.tool()
    def track_config(
        track: int,
        midi_ch: int | None = None,
        key_shift: int | None = None,
        st_plus: int | None = None,
        memo: str | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        prg_override: int | None = None,
    ) -> dict[str, Any]:
        """Configure a track (1-based). midi_ch: 0=OFF or 1..16. prg_override: -1 clears or 0..127. Mute/solo apply live during playback."""
        return _call(
            "track_config",
            track=track, midi_ch=midi_ch, key_shift=key_shift, st_plus=st_plus,
            memo=memo, muted=muted, solo=solo, prg_override=prg_override,
        )

    @mcp.tool()
    def track_op(
        op: str,
        track: int,
        target_track: int | None = None,
        dest_track: int | None = None,
        choices: Any = "auto",
        start_meas: int = 1,
        end_meas: int | None = None,
        mute_sources: bool = True,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Track operation on 1-based track. op: 'copy' | 'paste' | 'clear' | 'swap' | 'merge' | 'compare_takes' | 'comp_takes' (choices='auto'|'1-4:A,5-8:B'|dict)."""
        return _call(
            "track_op", op=op, track=track, target_track=target_track,
            dest_track=dest_track, choices=choices,
            start_meas=start_meas, end_meas=end_meas,
            mute_sources=mute_sources, key=key,
        )

    # -- C. Measures / Structure / Bulk Notes (3) -------------------------
    @mcp.tool()
    def measure_read(
        track: int,
        start_meas: int = 1,
        end_meas: int | None = None,
        format: str = "compact",
    ) -> dict[str, Any]:
        """Read 1-based measure range from a 1-based track. format: 'compact' | 'beats' | 'events'."""
        return _call(
            "measure_read",
            track=track, start_meas=start_meas, end_meas=end_meas, format=format,
        )

    @mcp.tool()
    def measure_write_notes(
        track: int,
        measures: list[dict[str, Any]],
        preserve_controls: bool = True,
        title: str = "MCP Edit",
        explanation: str = "",
    ) -> dict[str, Any]:
        """Bulk-write beat-based note JSON (matching REVISION_SCHEMA: [{index, notes:[{pitch,startBeat,durationBeats,velocity}]}]) to 1-based track, preserving control events by default and keeping sum(ST) invariant."""
        return _call(
            "measure_write_notes",
            track=track, measures=measures, preserve_controls=preserve_controls,
            title=title, explanation=explanation,
        )

    @mcp.tool()
    def measure_op(
        op: str,
        track: int,
        meas: int,
        target_meas: int | None = None,
    ) -> dict[str, Any]:
        """Measure operation on 1-based track/meas. op: 'insert_after' | 'insert_before' | 'delete' | 'clear' | 'copy' | 'paste' | 'set_same' | 'expand_same'."""
        return _call("measure_op", op=op, track=track, meas=meas, target_meas=target_meas)

    # -- D. Precision Event Editing & Transforms (4) ----------------------
    @mcp.tool()
    def event_insert(
        track: int,
        meas: int,
        after_idx: int = -1,
        kind: str = "NOTE",
        pitch: int | str = 60,
        st: int | None = None,
        gt: int | None = None,
        vel: int = 100,
        val1: int = 0,
        val2: int = 0,
        text: str = "",
        chord: bool = False,
    ) -> dict[str, Any]:
        """Insert a note, chord, rest, or special event (PROGRAM, CONTROL, PITCH, TEMPO, BANK_PRG, BANK_PRG_L, MIDI_CH, AFTER_C, AFTER_K, MUSIC_KEY, COMMENT, LOOP_START, LOOP_END). Raw st/gt are in TB480 ticks (quarter=480, sixteenth=120). after_idx is 0-based (-1 = start)."""
        return _call(
            "event_insert",
            track=track, meas=meas, after_idx=after_idx, kind=kind,
            pitch=pitch, st=st, gt=gt, vel=vel, val1=val1, val2=val2,
            text=text, chord=chord,
        )

    @mcp.tool()
    def event_edit(
        track: int,
        meas: int,
        event_idx: int,
        field: str,
        value: int | str,
    ) -> dict[str, Any]:
        """Edit one field ('note' | 'st' | 'gt' | 'vel') of a 0-based event_idx in 1-based track/meas. Raw st/gt are in TB480 ticks (quarter=480)."""
        return _call(
            "event_edit",
            track=track, meas=meas, event_idx=event_idx, field=field, value=value,
        )

    @mcp.tool()
    def event_delete(
        track: int,
        meas: int,
        start_idx: int,
        end_idx: int | None = None,
    ) -> dict[str, Any]:
        """Delete one 0-based event or inclusive range while preserving subsequent timing."""
        return _call(
            "event_delete",
            track=track, meas=meas, start_idx=start_idx, end_idx=end_idx,
        )

    @mcp.tool()
    def transform(
        track: int,
        meas: int = 1,
        op: str = "",
        value: str | int = "",
        start_idx: int | None = None,
        end_idx: int | None = None,
        end_meas: int | None = None,
        scale_mode: str = "remove",
        merge_gap_ticks: int | None = None,
        min_gt: int | None = None,
        dry_run: bool = False,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Batch-transform a measure, 0-based event range, or full track (op='cleanup'). op: 'transpose' | 'vel_offset' | 'vel_ramp' (e.g. '40-110') | 'gate_ratio' | 'quantize' (TB480 ticks, 120=1/16) | 'scale_remove' | 'scale_snap' | 'merge_splits' | 'min_duration' | 'cleanup'."""
        return _call(
            "transform",
            track=track, meas=meas, op=op, value=value,
            start_idx=start_idx, end_idx=end_idx,
            end_meas=end_meas, scale_mode=scale_mode,
            merge_gap_ticks=merge_gap_ticks, min_gt=min_gt,
            dry_run=dry_run, key=key,
        )

    # -- E. Rhythm Matrix & RCM Tables (2) --------------------------------
    @mcp.tool()
    def rhythm_matrix(
        op: str,
        track: int,
        meas: int,
        edits: list[dict[str, Any]] | None = None,
        add_note: int | None = None,
    ) -> dict[str, Any]:
        """Read or edit the 16th-note drum matrix for 1-based track/meas. op: 'read' | 'edit'. edits items: {note, step, velocity?, tier?(1-3), gate?, delete?}."""
        return _call(
            "rhythm_matrix",
            op=op, track=track, meas=meas, edits=edits, add_note=add_note,
        )

    @mcp.tool()
    def rcm_table(
        op: str,
        kind: str,
        index: int | None = None,
        name: str = "",
        note: int = 36,
        gate: int = 1,
        hex_data: str = "",
    ) -> dict[str, Any]:
        """Read or edit RCM tables. kind: 'rhythm_assign' (index 1..128) | 'user_sysex' (index 0..7). op: 'read' | 'edit'."""
        return _call(
            "rcm_table",
            op=op, kind=kind, index=index, name=name,
            note=note, gate=gate, hex_data=hex_data,
        )

    # -- F. Playback, Audio & Theory (3) ----------------------------------
    @mcp.tool()
    def player_transport(
        op: str,
        from_meas: int = 1,
        track: int | None = None,
        channel: int | None = None,
        note: int = 60,
        velocity: int = 100,
        duration_ms: int = 250,
        audio_track: int | None = None,
        clip_idx: int = 0,
        ab_mode: str = "audio",
    ) -> dict[str, Any]:
        """Transport control, audition & A/B preview. op: 'status' | 'play' | 'pause' | 'resume' | 'stop' | 'audition_note' | 'audition_audio' | 'ab_preview' (ab_mode: 'audio'|'midi'|'both'|'restore')."""
        return _call(
            "player_transport",
            op=op, from_meas=from_meas, track=track, channel=channel,
            note=note, velocity=velocity, duration_ms=duration_ms,
            audio_track=audio_track, clip_idx=clip_idx, ab_mode=ab_mode,
        )

    @mcp.tool()
    def player_config(
        loop_range: str | list[int] | None = None,
        clear_loop: bool = False,
        metronome: bool | None = None,
        gm_translate: bool | None = None,
        bend_override: int | None = None,
        clear_bend_override: bool = False,
        port: str | None = None,
        list_ports: bool = False,
        synth_plugin: str | None = None,
        synth_preset: str | None = None,
        synth_config: dict[str, Any] | None = None,
        list_synths: bool = False,
        save_to_song: bool = True,
    ) -> dict[str, Any]:
        """Configure loop range ('1-4'), metronome, GM/GS map, bend range override (1..24), MIDI output port, and synth plugin/preset (e.g. synth_plugin='fluidsynth', synth_preset='generaluser_gs')."""
        return _call(
            "player_config",
            loop_range=loop_range, clear_loop=clear_loop,
            metronome=metronome, gm_translate=gm_translate,
            bend_override=bend_override, clear_bend_override=clear_bend_override,
            port=port, list_ports=list_ports,
            synth_plugin=synth_plugin, synth_preset=synth_preset,
            synth_config=synth_config, list_synths=list_synths,
            save_to_song=save_to_song,
        )

    @mcp.tool()
    def theory_analyze(
        op: str,
        track: int | None = None,
        meas: int = 1,
        param: str | None = None,
        width: int = 32,
        key: str | None = None,
        start_meas: int = 1,
        end_meas: int | None = None,
        simple: bool = False,
        include_slash: bool = True,
        split_bars: str = "auto",
    ) -> dict[str, Any]:
        """Music theory, controller lane, track quality & chord analysis. op: 'detect_key' | 'controller_lane' (param: 'VEL'|'PITCH'|'CC:11') | 'quality' | 'chords' (adaptive half-bar split via split_bars='auto'|'none'|'half', slash/hybrid on-chords via include_slash=True)."""
        return _call(
            "theory_analyze",
            op=op, track=track, meas=meas, param=param, width=width, key=key,
            start_meas=start_meas, end_meas=end_meas,
            simple=simple, include_slash=include_slash, split_bars=split_bars,
        )

    @mcp.tool()
    def audio_track_op(
        op: str,
        audio_track: int | None = None,
        clip_idx: int | None = None,
        path: str | None = None,
        name: str | None = None,
        start_meas: int = 1,
        start_tick: int = 0,
        offset_ms: float | None = None,
        latency_ms: float | None = None,
        trim_in_sec: float | None = None,
        trim_out_sec: float | None = None,
        clear_trim_out: bool = False,
        fade_in_sec: float | None = None,
        fade_out_sec: float | None = None,
        gain_db: float | None = None,
        pan: float | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        mode: str = "auto",
        target_track: int | None = None,
        quantize: int = 16,
        bpm_min: float = 60.0,
        bpm_max: float = 200.0,
        hint_bpm: float | None = None,
        apply: bool = False,
        end_meas: int | None = None,
        ramp_sec: float | None = None,
        label: str | None = None,
        take_b: int | None = None,
        choices: Any = None,
        target_audio_track: int | None = None,
        crossfade_sec: float = 0.05,
        mute_sources: bool = True,
    ) -> dict[str, Any]:
        """Manage Audio Tracks (1-based) and clips (0-based), gain automation (1-based inclusive start_meas..end_meas, None=EOF), Suno late-rhythm patch, and 2-take comping. op: 'list' | 'add' | 'import_dir' | 'config' | 'remove' | 'clear' | 'set_offset' | 'clip_add' | 'clip_edit' | 'clip_remove' | 'to_midi' | 'import_midi' | 'fit_tempo' | 'gain_auto_list' | 'gain_auto_add' | 'gain_auto_clear' | 'suno_rhythm_patch' | 'compare_takes' | 'comp_takes'."""
        return _call(
            "audio_track_op",
            op=op, audio_track=audio_track, clip_idx=clip_idx, path=path,
            name=name, start_meas=start_meas, start_tick=start_tick,
            offset_ms=offset_ms, latency_ms=latency_ms,
            trim_in_sec=trim_in_sec, trim_out_sec=trim_out_sec,
            clear_trim_out=clear_trim_out,
            fade_in_sec=fade_in_sec, fade_out_sec=fade_out_sec,
            gain_db=gain_db, pan=pan, muted=muted, solo=solo,
            mode=mode, target_track=target_track, quantize=quantize,
            bpm_min=bpm_min, bpm_max=bpm_max, hint_bpm=hint_bpm, apply=apply,
            end_meas=end_meas, ramp_sec=ramp_sec, label=label,
            take_b=take_b, choices=choices,
            target_audio_track=target_audio_track,
            crossfade_sec=crossfade_sec, mute_sources=mute_sources,
        )

    @mcp.tool()
    def audio_render(
        path: str,
        soundfont: str | None = None,
        synth_plugin: str | None = None,
        synth_preset: str | None = None,
        sample_rate: int = 44100,
        gain: float = 0.6,
        normalize: bool = False,
        stems: bool = False,
        format: str = "wav",
        tail_sec: float = 2.0,
        overwrite: bool = False,
        include_audio: bool = True,
    ) -> dict[str, Any]:
        """Offline-render the song (MIDI + Audio Tracks) to WAV/MP3/FLAC/OGG via the active synth plugin (or explicit synth_plugin/synth_preset/soundfont), or per-track stems into directory `path` when stems=True."""
        return _call(
            "audio_render",
            path=path, soundfont=soundfont,
            synth_plugin=synth_plugin, synth_preset=synth_preset,
            sample_rate=sample_rate, gain=gain,
            normalize=normalize, stems=stems, format=format,
            tail_sec=tail_sec, overwrite=overwrite, include_audio=include_audio,
        )

    @mcp.tool()
    def mixer_op(
        op: str = "list",
        target: str = "midi",
        track: int | None = None,
        audio_track: int | None = None,
        gain_db: float | None = None,
        gain_delta_db: float | None = None,
        pan: float | str | None = None,
        eq_low_db: float | None = None,
        eq_mid_db: float | None = None,
        eq_high_db: float | None = None,
        reverb_send: int | None = None,
        chorus_send: int | None = None,
        muted: bool | None = None,
        solo: bool | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Audio-return mixer control (sidecar-persisted, Undo-able, live during playback). op: 'list'|'set'|'batch_set'|'reset'. target: 'midi'|'audio'|'master'|'all'. Use gain_delta_db (e.g. -2.0) for relative adjustments; pan accepts -1..1, -100..100, or 'L25'/'R50'/'C'; EQ bands are -12..+12 dB (200Hz/1kHz/4kHz). Returns dB & linear gain plus read-only song CC7/CC10/CC91/CC93 reference."""
        return _call(
            "mixer_op",
            op=op, target=target, track=track, audio_track=audio_track,
            gain_db=gain_db, gain_delta_db=gain_delta_db, pan=pan,
            eq_low_db=eq_low_db, eq_mid_db=eq_mid_db, eq_high_db=eq_high_db,
            reverb_send=reverb_send, chorus_send=chorus_send,
            muted=muted, solo=solo, items=items,
        )

    @mcp.tool()
    def ctrl_file_op(
        op: str = "info",
        kind: str = "GSD",
        path: str | None = None,
        part: int | None = None,
        note: int | None = None,
        drum_map: int = 1,
        params: dict[str, Any] | None = None,
        track: int | None = None,
        include_pc_cc: bool = True,
        detach_ctrl: bool = True,
    ) -> dict[str, Any]:
        """Manage, edit, save, and bake GSD/CM6 control files. op: 'info'|'create'|'load'|'save'|'set_system'|'set_part'|'set_drum'|'set_timbre_name'|'bake'. kind: 'GSD'|'GSD2'|'CM6'. part is 1-based (GSD 1..16, CM6 1..9, CM6 timbre slot 1..64). 'bake' expands minimal DT1 SysEx (TR_EXCL) + PC/CC/RPN into the sequence and detaches the control file."""
        return _call(
            "ctrl_file_op",
            op=op, kind=kind, path=path, part=part, note=note,
            drum_map=drum_map, params=params, track=track,
            include_pc_cc=include_pc_cc, detach_ctrl=detach_ctrl,
        )

    # -- MCP Resources (3) ------------------------------------------------
    @mcp.resource("rcm98://song/summary")
    def song_summary_resource() -> str:
        """Current song metadata, track summaries, and player state (JSON)."""
        return _read_res("rcm98://song/summary")

    @mcp.resource("rcm98://track/{track}/compact/{start}-{end}")
    def track_compact_resource(track: int, start: int, end: int) -> str:
        """Compact symbolic notation for 1-based track and inclusive measure range."""
        return _read_res(f"rcm98://track/{track}/compact/{start}-{end}")

    @mcp.resource("rcm98://player/status")
    def player_status_resource() -> str:
        """Live playback position, loop, metronome, bend range, and port status (JSON)."""
        return _read_res("rcm98://player/status")

    return mcp


def run_stdio_server(
    *,
    initial_file: str | None = None,
    ipc_socket: str | None = None,
    audio_mode: str = "auto",
) -> None:
    """Start the MCP server over stdio."""
    controller: SessionController | None = None
    ipc_client: IpcClient | None = None

    if ipc_socket:
        ipc_client = IpcClient(ipc_socket)
    else:
        controller = SessionController(audio_mode=audio_mode)
        if initial_file:
            res = controller.song_load(initial_file)
            if not res.get("ok"):
                import sys
                sys.stderr.write(f"Warning: failed to load {initial_file}: {res.get('error')}\n")

    server = build_server(controller=controller, ipc_client=ipc_client)
    try:
        server.run(transport="stdio")
    finally:
        if controller is not None:
            controller.close()

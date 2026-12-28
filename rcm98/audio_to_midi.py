"""Audio -> MIDI transcription & external MIDI stem import (Phase A4).

Supports four transcription backends that all normalize to
``[(start_sec, end_sec, pitch, velocity), ...]`` before snapping onto the
Song's tempo map and writing strict-``sum(ST) == nominal`` RCM measures:

  - ``basic_pitch``: Spotify Basic Pitch CLI in ``.venv-a2m`` (polyphonic)
  - ``mono``: built-in pure-numpy YIN pitch detector (vocals / bass / lead)
  - ``drums``: built-in pure-numpy 3-band spectral-flux onset detector (CH10)
  - ``external``: arbitrary command via ``RCM98_A2M_CMD`` env var

Also provides ``import_midi_tracks()`` to pull tracks from an external ``.mid``
file (e.g. Suno Studio ``audio-midi`` export) into free MIDI tracks of the
current Song, rescaling time_base automatically.
"""

from __future__ import annotations

import math
import os
import shlex
import shutil
import subprocess
import tempfile
import wave
from typing import Any

import mido

from . import audio_engine, format_project, format_smf, model, theory

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None  # type: ignore

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRUM_NAME_HINTS = ("drum", "perc", "kit", "beat", "kick", "snare", "hat", "cymbal")


def find_basic_pitch() -> str | None:
    """Locate the basic-pitch CLI (env override -> .venv-a2m -> PATH)."""
    env_bin = os.environ.get("RCM98_BASIC_PITCH", "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    venv_bin = os.path.join(PROJECT_ROOT, ".venv-a2m", "bin", "basic-pitch")
    if os.path.isfile(venv_bin) and os.access(venv_bin, os.X_OK):
        return venv_bin
    return shutil.which("basic-pitch")


def resolve_backend(mode: str = "auto", track_name: str = "") -> str:
    """Pick the transcription backend name."""
    m = str(mode or "auto").strip().lower().replace("-", "_")
    if m in ("basic_pitch", "mono", "drums", "external"):
        return m
    low = (track_name or "").lower()
    if any(h in low for h in DRUM_NAME_HINTS):
        return "drums"
    if os.environ.get("RCM98_A2M_CMD", "").strip():
        return "external"
    if find_basic_pitch():
        return "basic_pitch"
    return "mono"


def _write_pcm_wav(pcm, sr: int, dest_wav: str) -> None:
    """Write float32 stereo/mono numpy array to 16-bit PCM WAV."""
    arr = np.clip(pcm, -1.0, 1.0)
    if arr.ndim == 1:
        ch = 1
        data = (arr * 32767.0).astype("<i2")
    else:
        ch = int(arr.shape[1])
        data = (arr * 32767.0).astype("<i2").reshape(-1)
    with wave.open(dest_wav, "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(int(sr))
        wf.writeframes(data.tobytes())


def _extract_notes_from_midi(mid_path: str) -> list[tuple[float, float, int, int]]:
    """Read a MIDI file into [(start_sec, end_sec, pitch, vel), ...]."""
    mid = mido.MidiFile(mid_path)
    tpb = max(1, int(mid.ticks_per_beat or 480))
    # Gather global tempo events across all tracks.
    tempo_map: list[tuple[int, int]] = [(0, 500000)]
    for tr in mid.tracks:
        t = 0
        for msg in tr:
            t += msg.time
            if msg.type == "set_tempo":
                tempo_map.append((t, int(msg.tempo)))
    tempo_map.sort(key=lambda x: x[0])

    # Deduplicate same-tick tempos (keep last).
    dedup: list[tuple[int, int]] = []
    for tick, upb in tempo_map:
        if dedup and dedup[-1][0] == tick:
            dedup[-1] = (tick, upb)
        else:
            dedup.append((tick, upb))

    def _tick_to_sec(tick: int) -> float:
        sec = 0.0
        for i, (t0, upb) in enumerate(dedup):
            t1 = dedup[i + 1][0] if i + 1 < len(dedup) else None
            if t1 is None or tick <= t1:
                sec += (tick - t0) * upb / 1e6 / tpb
                return sec
            sec += (t1 - t0) * upb / 1e6 / tpb
        return sec

    notes: list[tuple[float, float, int, int]] = []
    for tr in mid.tracks:
        t = 0
        pending: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for msg in tr:
            t += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                pending.setdefault((msg.channel, msg.note), []).append((t, int(msg.velocity)))
            elif msg.type in ("note_on", "note_off"):
                q = pending.get((msg.channel, msg.note))
                if q:
                    on_t, vel = q.pop(0)
                    s0 = _tick_to_sec(on_t)
                    s1 = max(s0 + 0.02, _tick_to_sec(t))
                    notes.append((s0, s1, int(msg.note), max(1, min(127, vel))))
    notes.sort(key=lambda x: (x[0], x[2]))
    return notes


def _transcribe_basic_pitch(wav_path: str) -> list[tuple[float, float, int, int]]:
    exe = find_basic_pitch()
    if not exe:
        raise RuntimeError(
            "basic-pitch not found (.venv-a2m/bin/basic-pitch or PATH); "
            "use mode='mono' or install basic-pitch[onnx]"
        )
    with tempfile.TemporaryDirectory(prefix="rcm98_bp_") as tmp_dir:
        cmd = [exe, "--model-serialization", "onnx", tmp_dir, wav_path]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0:
            # Retry without --model-serialization in case CLI flags differ.
            proc2 = subprocess.run([exe, tmp_dir, wav_path],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            if proc2.returncode != 0:
                err = ((proc2.stderr or proc.stderr) or "").strip()[-400:]
                raise RuntimeError(f"basic-pitch failed (rc={proc2.returncode}): {err}")
        mids = sorted(
            os.path.join(tmp_dir, fn)
            for fn in os.listdir(tmp_dir)
            if fn.lower().endswith((".mid", ".midi"))
        )
        if not mids:
            raise RuntimeError("basic-pitch produced no MIDI output")
        return _extract_notes_from_midi(mids[0])


def _transcribe_external(wav_path: str) -> list[tuple[float, float, int, int]]:
    raw_cmd = os.environ.get("RCM98_A2M_CMD", "").strip()
    if not raw_cmd:
        raise RuntimeError("RCM98_A2M_CMD is not set")
    with tempfile.TemporaryDirectory(prefix="rcm98_ext_a2m_") as tmp_dir:
        out_mid = os.path.join(tmp_dir, "out.mid")
        tokens = shlex.split(raw_cmd)
        if any("{input}" in tok or "{output}" in tok for tok in tokens):
            cmd = [tok.replace("{input}", wav_path).replace("{output}", out_mid) for tok in tokens]
        else:
            cmd = tokens + [wav_path, out_mid]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if proc.returncode != 0 or not os.path.isfile(out_mid):
            err = (proc.stderr or "").strip()[-400:]
            raise RuntimeError(f"RCM98_A2M_CMD failed (rc={proc.returncode}): {err}")
        return _extract_notes_from_midi(out_mid)


def _transcribe_mono_yin(pcm, sr: int) -> list[tuple[float, float, int, int]]:
    """Built-in pure-numpy YIN monophonic pitch tracker."""
    if np is None:
        raise RuntimeError("numpy is required for mono pitch detection")
    mono = pcm if pcm.ndim == 1 else (0.5 * (pcm[:, 0] + pcm[:, 1]))
    mono = mono.astype(np.float32, copy=False)
    win = 2048
    hop = 512
    tau_min = max(2, int(sr / 1200.0))
    tau_max = min(win // 2 - 1, int(sr / 50.0))
    if len(mono) < win or tau_max <= tau_min:
        return []

    n_fft = 1 << int(math.ceil(math.log2(win * 2)))
    pitches: list[int] = []
    energies: list[float] = []

    for start in range(0, len(mono) - win + 1, hop):
        frame = mono[start:start + win]
        rms = float(np.sqrt(np.mean(frame * frame)))
        energies.append(rms)
        if rms < 0.015:
            pitches.append(-1)
            continue
        # FFT-based autocorrelation -> YIN difference function d(tau)
        spec = np.fft.rfft(frame, n=n_fft)
        ac = np.fft.irfft(spec * np.conj(spec), n=n_fft)[:win]
        energy_0 = np.cumsum(frame * frame)
        tail_e = energy_0[-1] - np.concatenate(([0.0], energy_0[:-1]))
        # d(tau) = sum_{j=0}^{W-1-tau} (x[j] - x[j+tau])^2
        # Approximate over W/2 window for clean normalization
        half = win // 2
        x0_sq = float(np.sum(frame[:half] * frame[:half]))
        taus = np.arange(0, tau_max + 2, dtype=np.int32)
        shifted_e = np.array(
            [float(np.sum(frame[t:t + half] * frame[t:t + half])) for t in taus],
            dtype=np.float32,
        )
        # Recompute cross-term on half window via FFT for accuracy
        f_a = frame[:half]
        f_b = frame[:half + tau_max + 2]
        n2 = 1 << int(math.ceil(math.log2(len(f_b) + len(f_a))))
        sa = np.fft.rfft(f_a, n=n2)
        sb = np.fft.rfft(f_b, n=n2)
        r = np.fft.irfft(sb * np.conj(sa), n=n2)[:tau_max + 2]
        d = np.maximum(0.0, x0_sq + shifted_e - 2.0 * r)
        d[0] = 0.0

        # Cumulative mean normalized difference function (CMNDF)
        cmndf = np.ones_like(d)
        run_sum = np.cumsum(d[1:])
        denom = np.where(run_sum > 1e-9, run_sum, 1e-9)
        cmndf[1:] = d[1:] * np.arange(1, len(d), dtype=np.float32) / denom

        # Pick first local minimum below threshold (else global minimum < 0.25)
        tau = -1
        for t in range(tau_min, tau_max):
            if cmndf[t] < 0.15:
                while t + 1 < tau_max and cmndf[t + 1] < cmndf[t]:
                    t += 1
                tau = t
                break
        if tau < 0:
            sub = cmndf[tau_min:tau_max]
            idx = int(np.argmin(sub))
            if float(sub[idx]) < 0.25:
                tau = tau_min + idx
        if tau <= 0:
            pitches.append(-1)
            continue

        # Parabolic interpolation around tau
        if 1 <= tau < len(cmndf) - 1:
            y0, y1, y2 = float(cmndf[tau - 1]), float(cmndf[tau]), float(cmndf[tau + 1])
            d_par = 2.0 * (2.0 * y1 - y0 - y2)
            adj = (y0 - y2) / d_par if abs(d_par) > 1e-9 else 0.0
            tau_f = max(float(tau_min), float(tau) + max(-0.5, min(0.5, adj)))
        else:
            tau_f = float(tau)
        f0 = float(sr) / tau_f
        midi = int(round(69.0 + 12.0 * math.log2(max(20.0, f0) / 440.0)))
        if 24 <= midi <= 108:
            pitches.append(midi)
        else:
            pitches.append(-1)

    if not pitches:
        return []

    # 3-frame median smoothing to suppress isolated octave/glitch spikes
    smoothed = list(pitches)
    for i in range(1, len(pitches) - 1):
        tri = sorted((pitches[i - 1], pitches[i], pitches[i + 1]))
        smoothed[i] = tri[1]

    # Merge contiguous identical pitches (min duration ~50 ms)
    min_frames = max(2, int(round(0.05 * sr / hop)))
    max_rms = max(energies) if energies else 1.0
    max_rms = max(max_rms, 1e-6)
    notes: list[tuple[float, float, int, int]] = []
    i = 0
    while i < len(smoothed):
        p = smoothed[i]
        if p < 0:
            i += 1
            continue
        j = i + 1
        while j < len(smoothed) and smoothed[j] == p:
            j += 1
        if (j - i) >= min_frames:
            s0 = i * hop / float(sr)
            s1 = j * hop / float(sr)
            avg_e = sum(energies[i:j]) / float(j - i)
            vel = int(round(50 + 65 * min(1.0, avg_e / max_rms)))
            notes.append((s0, s1, p, max(1, min(127, vel))))
        i = j
    return notes


def _transcribe_drums_dsp(pcm, sr: int) -> list[tuple[float, float, int, int]]:
    """Built-in pure-numpy 3-band spectral-flux drum onset detector (CH10)."""
    if np is None:
        raise RuntimeError("numpy is required for drum onset detection")
    mono = pcm if pcm.ndim == 1 else (0.5 * (pcm[:, 0] + pcm[:, 1]))
    mono = mono.astype(np.float32, copy=False)
    win = 1024
    hop = 256
    if len(mono) < win:
        return []

    hann = np.hanning(win).astype(np.float32)
    freqs = np.fft.rfftfreq(win, d=1.0 / float(sr))
    bands = [
        (36, (freqs >= 40.0) & (freqs <= 150.0), 0.090),     # Kick
        (38, (freqs >= 180.0) & (freqs <= 1200.0), 0.090),   # Snare
        (42, (freqs >= 5000.0) & (freqs <= 12000.0), 0.055), # Closed Hi-Hat
    ]

    n_frames = 1 + (len(mono) - win) // hop
    mags = np.empty((n_frames, len(freqs)), dtype=np.float32)
    for fi in range(n_frames):
        st = fi * hop
        frame = mono[st:st + win] * hann
        mags[fi] = np.abs(np.fft.rfft(frame))

    notes: list[tuple[float, float, int, int]] = []
    win_ma = max(5, int(round(0.25 * sr / hop)))
    for gm_note, mask, min_gap_sec in bands:
        if not np.any(mask):
            continue
        sub = mags[:, mask]
        diff = np.diff(sub, axis=0, prepend=sub[:1])
        flux = np.sum(np.maximum(0.0, diff), axis=1)
        fmax = float(flux.max())
        if fmax < 1e-4:
            continue
        # Local moving average + global floor
        kernel = np.ones(win_ma, dtype=np.float32) / float(win_ma)
        local_mean = np.convolve(flux, kernel, mode="same")
        thresh = local_mean + max(0.20 * fmax, 1.5 * float(np.std(flux)))
        min_gap_frames = max(1, int(round(min_gap_sec * sr / hop)))
        last_hit = -min_gap_frames
        for fi in range(1, n_frames - 1):
            val = float(flux[fi])
            if (val > float(thresh[fi])
                    and val >= float(flux[fi - 1])
                    and val >= float(flux[fi + 1])
                    and (fi - last_hit) >= min_gap_frames):
                last_hit = fi
                t_sec = fi * hop / float(sr)
                vel = int(round(50 + 70 * min(1.0, val / fmax)))
                notes.append((t_sec, t_sec + 0.06, gm_note, max(1, min(127, vel))))

    notes.sort(key=lambda x: (x[0], x[2]))
    return notes


def _notes_to_rcm_measures(
    song: model.Song,
    abs_notes: list[tuple[int, int, int, int]],
    quantize: int = 16,
) -> list[list[tuple]]:
    """Convert [(start_tick, dur_tick, pitch, vel), ...] into strict RCM measures.

    Every emitted measure guarantees ``sum(ST) == nominal_measure_ticks(song)``.
    """
    nominal = model.nominal_measure_ticks(song)
    limit = model.field_limit(song)
    grid = max(1, song.time_base * 4 // int(quantize)) if quantize and quantize > 0 else 1

    def _q(tick: int) -> int:
        if grid <= 1:
            return max(0, int(tick))
        return max(0, int(round(tick / float(grid))) * grid)

    if not abs_notes:
        return [[]]

    buckets: dict[int, list[tuple[int, int, int, int]]] = {}
    max_mi = 0
    for st_t, dur_t, pitch, vel in abs_notes:
        qs = _q(st_t)
        qd = max(grid if grid > 1 else 1, _q(dur_t))
        mi = qs // nominal
        rel = qs % nominal
        max_mi = max(max_mi, mi)
        buckets.setdefault(mi, []).append((rel, qd, max(0, min(127, int(pitch))), max(1, min(127, int(vel)))))

    def _emit_rest(out: list[tuple], ticks: int) -> None:
        rem = int(ticks)
        while rem > 0:
            chunk = min(rem, limit)
            out.append((60, chunk, 0, 0))
            rem -= chunk

    measures: list[list[tuple]] = []
    for mi in range(max_mi + 1):
        evs = sorted(buckets.get(mi, []), key=lambda x: (x[0], x[2]))
        if not evs:
            m: list[tuple] = []
            _emit_rest(m, nominal)
            measures.append(m)
            continue
        m = []
        if evs[0][0] > 0:
            _emit_rest(m, evs[0][0])
        for i, (rel, dur, pitch, vel) in enumerate(evs):
            nxt_rel = evs[i + 1][0] if i + 1 < len(evs) else nominal
            gap = max(0, nxt_rel - rel)
            gt = max(1, min(limit, int(dur)))
            if gap <= limit:
                m.append((pitch, gap, gt, vel))
            else:
                m.append((pitch, limit, gt, vel))
                _emit_rest(m, gap - limit)
        measures.append(m)
    return measures


def _choose_free_track(song: model.Song, preferred_idx: int | None,
                       *, allow_append: bool = True) -> int:
    if preferred_idx is not None:
        if not (0 <= preferred_idx < len(song.tracks)):
            raise ValueError(f"target_track out of range (1..{len(song.tracks)})")
        return preferred_idx
    for ti, tr in enumerate(song.tracks):
        has_note = any(ev[0] < 0x80 for m in tr.measures for ev in m)
        if not has_note and not tr.memo_text():
            return ti
    for ti, tr in enumerate(song.tracks):
        has_note = any(ev[0] < 0x80 for m in tr.measures for ev in m)
        if not has_note:
            return ti
    if allow_append and len(song.tracks) < 36:
        return len(song.tracks)
    raise RuntimeError("no empty MIDI track available (max 36 tracks; specify target_track)")


def _ensure_track_slot(song: model.Song, ti: int) -> model.Track:
    while len(song.tracks) <= ti:
        nt = model.Track(track_no=len(song.tracks), midi_ch=-1, measures=[[]])
        model.rebuild_extracted(nt)
        song.tracks.append(nt)
    return song.tracks[ti]


def _choose_free_channel(song: model.Song, is_drums: bool) -> int:
    if is_drums:
        return 9
    used = {tr.ch_no for tr in song.tracks if tr.ch_no >= 0 and any(ev[0] < 0x80 for m in tr.measures for ev in m)}
    for ch in range(16):
        if ch == 9:
            continue
        if ch not in used:
            return ch
    return 0


def _sec_to_tick(time_base: int, tempo_events: list, sec: float) -> int:
    tb = max(1, int(time_base))
    points = tempo_events or [(0, 500000.0)]
    rem = max(0.0, float(sec))
    for i, (t0, upb) in enumerate(points):
        t1 = points[i + 1][0] if i + 1 < len(points) else None
        seg = (t1 - t0) * upb / 1e6 / tb if t1 is not None else float("inf")
        if rem <= seg:
            return int(round(t0 + rem * 1e6 * tb / upb))
        rem -= seg
    return 0


def transcribe_audio_track(
    song: model.Song,
    audio_track_idx: int,
    *,
    clip_idx: int = 0,
    mode: str = "auto",
    target_track_idx: int | None = None,
    quantize: int = 16,
    cache: audio_engine.AudioCache | None = None,
    apply_to_song: bool = True,
) -> dict[str, Any]:
    """Transcribe an AudioTrack clip to MIDI and optionally write to a track."""
    if not (0 <= audio_track_idx < len(song.audio_tracks)):
        raise ValueError(f"audio_track out of range (1..{len(song.audio_tracks)})")
    at = song.audio_tracks[audio_track_idx]
    if not (0 <= clip_idx < len(at.clips)):
        raise ValueError(f"clip_idx out of range (0..{len(at.clips) - 1})")
    clip = at.clips[clip_idx]
    resolved = format_project.resolve_audio_path(clip.path, song.source_path)
    if not resolved or not os.path.isfile(resolved):
        raise FileNotFoundError(f"audio file not found: {clip.path}")

    backend = resolve_backend(mode, at.name)
    own_cache = cache is None
    use_cache = cache if cache is not None else audio_engine.AudioCache()
    try:
        audio = use_cache.get(resolved)
        if audio is None or audio.data is None or len(audio.data) == 0:
            raise RuntimeError(f"failed to decode audio file: {resolved}")
        sr = int(audio.sample_rate)
        total = int(audio.data.shape[0])
        s_lo = max(0, int(round(max(0.0, float(clip.trim_in_sec)) * sr)))
        s_hi = (total if clip.trim_out_sec is None
                else min(total, int(round(max(0.0, float(clip.trim_out_sec)) * sr))))
        if s_hi <= s_lo:
            raise RuntimeError("audio clip trim range is empty")
        pcm = np.array(audio.data[s_lo:s_hi], dtype=np.float32, copy=True)
    finally:
        if own_cache:
            use_cache.close()

    if backend == "mono":
        sec_notes = _transcribe_mono_yin(pcm, sr)
    elif backend == "drums":
        sec_notes = _transcribe_drums_dsp(pcm, sr)
    else:
        with tempfile.TemporaryDirectory(prefix="rcm98_a2m_in_") as tmp_dir:
            tmp_wav = os.path.join(tmp_dir, "clip.wav")
            _write_pcm_wav(pcm, sr, tmp_wav)
            if backend == "basic_pitch":
                sec_notes = _transcribe_basic_pitch(tmp_wav)
            elif backend == "external":
                sec_notes = _transcribe_external(tmp_wav)
            else:
                raise ValueError(f"unknown transcription backend: {backend}")

    # Align transcribed notes to song timeline (tempo map + offsets).
    exp = model.expand_song(song, include_muted=True)
    nominal = model.nominal_measure_ticks(song)
    offsets = exp.measure_offsets or [0]
    sm = max(0, int(clip.start_meas))
    base_tick = (offsets[sm] if sm < len(offsets)
                 else offsets[-1] + (sm - (len(offsets) - 1)) * nominal)
    base_tick += max(0, int(clip.start_tick))
    tl_sec = (audio_engine._tempo_tick_to_seconds(song.time_base, exp.tempo_events, base_tick)
              + (float(song.audio_offset_ms) + float(clip.offset_ms)) / 1000.0)

    abs_notes: list[tuple[int, int, int, int]] = []
    for s0, s1, pitch, vel in sec_notes:
        t0_sec = tl_sec + s0
        t1_sec = tl_sec + s1
        if t1_sec <= 0.0:
            continue
        t0_sec = max(0.0, t0_sec)
        t0 = _sec_to_tick(song.time_base, exp.tempo_events, t0_sec)
        t1 = _sec_to_tick(song.time_base, exp.tempo_events, t1_sec)
        abs_notes.append((t0, max(1, t1 - t0), pitch, vel))

    measures = _notes_to_rcm_measures(song, abs_notes, quantize=quantize)
    dst_idx = _choose_free_track(song, target_track_idx)
    is_drums = (backend == "drums")
    ch_no = _choose_free_channel(song, is_drums=is_drums)
    memo_str = f"{at.name[:24]} {'DRM' if is_drums else 'MID'}"

    quality = theory.analyze_measures_quality(
        measures,
        time_base=song.time_base,
        is_drums=is_drums,
        reference_key=model.key_name(song.key),
    )

    result = {
        "backend": backend,
        "audio_track": audio_track_idx + 1,
        "target_track": dst_idx + 1,
        "midi_ch": ch_no + 1,
        "notes": len(abs_notes),
        "measures_count": len(measures),
        "memo": memo_str,
        "measures": measures,
        "quality": quality,
    }
    if apply_to_song:
        apply_transcription_result(song, result)
    return result


def apply_transcription_result(song: model.Song, result: dict[str, Any]) -> None:
    """Apply a transcription result onto `song` on the main thread."""
    ti = int(result["target_track"]) - 1
    tr = _ensure_track_slot(song, ti)
    tr.midi_ch = int(result["midi_ch"]) - 1
    tr.memo = str(result["memo"]).encode("cp932", errors="replace")[:36]
    tr.measures = [list(m) for m in result["measures"]]
    model.rebuild_extracted(tr)
    if "audio_track" in result and result["audio_track"] is not None:
        song.a2m_links[ti] = int(result["audio_track"]) - 1


def import_midi_tracks(
    song: model.Song,
    mid_path: str,
    *,
    target_track_idx: int | None = None,
) -> dict[str, Any]:
    """Import note-bearing tracks from an external .mid file into free tracks."""
    full = os.path.abspath(os.path.expanduser(str(mid_path or "")))
    if not full or not os.path.isfile(full):
        raise FileNotFoundError(f"MIDI file not found: {mid_path}")
    src = format_smf.load_file(full)
    scale = float(song.time_base) / float(max(1, src.time_base))
    nominal = model.nominal_measure_ticks(song)
    limit = model.field_limit(song)

    imported = []
    next_preferred = target_track_idx
    for sti, strk in enumerate(src.tracks):
        has_note = any(ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0
                       for m in strk.measures for ev in m)
        if not has_note:
            continue
        dst_idx = _choose_free_track(song, next_preferred)
        next_preferred = None  # subsequent tracks auto-find free slots

        # Convert source track's note events to absolute ticks in target time_base.
        abs_notes: list[tuple[int, int, int, int]] = []
        pos = 0
        for m in strk.measures:
            for ev in m:
                if ev[0] < 0x80 and len(ev) > 3 and ev[2] > 0 and ev[3] > 0:
                    st_t = int(round(pos * scale))
                    dur_t = max(1, min(limit, int(round(ev[2] * scale))))
                    abs_notes.append((st_t, dur_t, int(ev[0]), int(ev[3])))
                pos += model.effective_st(ev)
        # Preserve original timing with quantize=0 (no extra snapping).
        measures = _notes_to_rcm_measures(song, abs_notes, quantize=0)
        dtrk = _ensure_track_slot(song, dst_idx)
        dtrk.midi_ch = strk.ch_no if strk.ch_no >= 0 else _choose_free_channel(song, False)
        memo_base = strk.memo_text() or os.path.splitext(os.path.basename(full))[0]
        dtrk.memo = memo_base.encode("cp932", errors="replace")[:36]
        dtrk.measures = measures
        model.rebuild_extracted(dtrk)
        imported.append({
            "source_track": sti + 1,
            "target_track": dst_idx + 1,
            "midi_ch": dtrk.ch_no + 1 if dtrk.ch_no >= 0 else 0,
            "memo": dtrk.memo_text(),
            "notes": len(abs_notes),
            "measures": len(measures),
        })

    if not imported:
        raise RuntimeError(f"no note-bearing MIDI tracks found in {os.path.basename(full)}")
    return {
        "path": full,
        "count": len(imported),
        "notes_total": sum(x["notes"] for x in imported),
        "nominal_measure_ticks": nominal,
        "tracks": imported,
    }

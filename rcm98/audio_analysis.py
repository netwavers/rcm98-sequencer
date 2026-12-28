"""Audio onset analysis & fractional-tempo / downbeat-offset fitting (Phase 3).

Pure-numpy + stdlib implementation (no scipy required). Uses batched STFT
spectral flux with low-band (kick/bass) and mid-band (snare/attack) weighting
to estimate:
  - exact fractional BPM (e.g. 117.50) via full-track phase-folding grid fit
  - beat phase and bar-level downbeat offset (recommended ``audio_offset_ms``)
  - confidence score and mean onset-to-grid timing error (ms)
"""

from __future__ import annotations

import math
import os
from typing import Any

from . import audio_engine, format_project, model

try:
    import numpy as np  # type: ignore
except ImportError:  # pragma: no cover
    np = None  # type: ignore

# For win=1024, hop=128 Hann forward-difference log spectral flux, an attack
# peak aligns with ~0.75 * win / hop = 6.0 hops after the window leading edge.
STFT_FLUX_OFFSET_HOPS = 6.0


def _moving_avg(x, win: int):
    """Fast O(N) centered moving average using cumulative sums."""
    n = len(x)
    if win <= 1 or n == 0:
        return np.zeros_like(x, dtype=np.float32)
    w = min(win, n)
    pad_l = w // 2
    pad_r = w - 1 - pad_l
    padded = np.pad(x.astype(np.float32, copy=False), (pad_l, pad_r), mode="edge")
    cs = np.empty(len(padded) + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(padded, out=cs[1:])
    return ((cs[w:] - cs[:-w]) / float(w)).astype(np.float32)


def _normalize_flux(flux, sr_eff: float, hop: int):
    ma_win = max(5, int(round(0.35 * sr_eff / hop)))
    local = _moving_avg(flux, ma_win)
    detr = np.maximum(0.0, flux - local).astype(np.float32)
    if len(detr) == 0:
        return detr
    nz = detr[detr > 0.0]
    scale = float(np.percentile(nz, 95)) if len(nz) >= 16 else float(detr.max())
    if scale > 1e-6:
        detr = np.minimum(detr / scale, 4.0)
    return detr


def compute_onset_envelope(mono, sr: int) -> tuple[Any, Any, float]:
    """Compute dual-band log-compressed spectral-flux onset envelopes.

    Returns ``(odf, odf_low, hop_sec)`` as float32 numpy arrays.
    """
    if np is None:
        raise RuntimeError("numpy is required for audio tempo fitting")
    sig = np.asarray(mono, dtype=np.float32)
    if sig.ndim > 1:
        sig = 0.5 * (sig[:, 0] + sig[:, 1])
    sr_eff = float(sr)
    if sr_eff > 24000.0 and len(sig) >= 4:
        # 2x boxcar decimation (44100 -> 22050 Hz) cuts FFT cost in half cleanly.
        usable = (len(sig) // 2) * 2
        sig = 0.5 * (sig[:usable:2] + sig[1:usable:2])
        sr_eff *= 0.5

    win = 1024
    hop = 128
    hop_sec = hop / sr_eff
    if len(sig) < win + hop:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty, hop_sec

    hann = np.hanning(win).astype(np.float32)
    freqs = np.fft.rfftfreq(win, d=1.0 / sr_eff)
    low_mask = (freqs >= 40.0) & (freqs <= 200.0)
    mid_mask = (freqs > 200.0) & (freqs <= 6000.0)

    n_frames = 1 + (len(sig) - win) // hop
    flux_low = np.zeros(n_frames, dtype=np.float32)
    flux_mid = np.zeros(n_frames, dtype=np.float32)
    prev_spec = None

    batch = 4096
    all_frames = np.lib.stride_tricks.sliding_window_view(sig, win)[::hop]
    for start in range(0, n_frames, batch):
        end = min(n_frames, start + batch)
        chunk = all_frames[start:end] * hann
        spec = np.log1p(10.0 * np.abs(np.fft.rfft(chunk, axis=1))).astype(np.float32)
        if prev_spec is None:
            diff = np.empty_like(spec)
            diff[0] = 0.0
            if len(spec) > 1:
                diff[1:] = np.maximum(0.0, spec[1:] - spec[:-1])
        else:
            diff = np.empty_like(spec)
            diff[0] = np.maximum(0.0, spec[0] - prev_spec)
            if len(spec) > 1:
                diff[1:] = np.maximum(0.0, spec[1:] - spec[:-1])
        prev_spec = spec[-1]
        if np.any(low_mask):
            flux_low[start:end] = diff[:, low_mask].sum(axis=1)
        if np.any(mid_mask):
            flux_mid[start:end] = diff[:, mid_mask].sum(axis=1)

    odf_low = _normalize_flux(flux_low, sr_eff, hop)
    odf_mid = _normalize_flux(flux_mid, sr_eff, hop)
    odf = (1.5 * odf_low + 1.0 * odf_mid).astype(np.float32)
    return odf, odf_low, hop_sec


def _smooth_gaussian(x, sigma_frames: float):
    if sigma_frames <= 0.3 or len(x) == 0:
        return x
    radius = max(1, int(math.ceil(3.0 * sigma_frames)))
    t = np.arange(-radius, radius + 1, dtype=np.float32)
    ker = np.exp(-0.5 * (t / float(sigma_frames)) ** 2).astype(np.float32)
    ker /= float(ker.sum())
    return np.convolve(x, ker, mode="same").astype(np.float32)


def _circular_smooth(hist, sigma_bins: float):
    if sigma_bins <= 0.2:
        return hist
    k = len(hist)
    radius = max(1, int(math.ceil(3.0 * sigma_bins)))
    t = np.arange(-radius, radius + 1, dtype=np.float32)
    ker = np.exp(-0.5 * (t / float(sigma_bins)) ** 2).astype(np.float32)
    ker /= float(ker.sum())
    ext = np.concatenate([hist[-radius:], hist, hist[:radius]])
    return np.convolve(ext, ker, mode="valid")[:k]


def _phase_fold_score(t_frames, weights, bpm: float, bins_n: int = 128):
    period = 60.0 / float(bpm)
    pos = (t_frames % period) * (bins_n / period)
    i0 = np.floor(pos).astype(np.int32) % bins_n
    frac = pos - np.floor(pos)
    i1 = (i0 + 1) % bins_n
    hist = (
        np.bincount(i0, weights=weights * (1.0 - frac), minlength=bins_n).astype(np.float64)
        + np.bincount(i1, weights=weights * frac, minlength=bins_n).astype(np.float64)
    )
    hist = _circular_smooth(hist, sigma_bins=2.0)
    mean_v = float(hist.mean()) + 1e-9
    peak_i = int(np.argmax(hist))
    peak_v = float(hist[peak_i])
    p2m = peak_v / mean_v
    score = p2m * peak_v
    return score, p2m, hist, peak_i


def _coarse_candidates(
    odf,
    hop_sec: float,
    bpm_min: float,
    bpm_max: float,
    hint_bpm: float | None,
) -> list[float]:
    if hint_bpm is not None:
        lo = max(bpm_min, float(hint_bpm) - 6.0)
        hi = min(bpm_max, float(hint_bpm) + 6.0)
        grid = np.arange(lo, hi + 0.5, 1.0, dtype=np.float64)
        return [float(b) for b in grid]

    n = len(odf)
    if n < 32:
        return [120.0]
    x = (odf - float(odf.mean())).astype(np.float64)
    n_fft = 1 << int(math.ceil(math.log2(n * 2)))
    spec = np.fft.rfft(x, n=n_fft)
    ac = np.fft.irfft(spec * np.conj(spec), n=n_fft)[:n]
    if ac[0] > 1e-9:
        ac /= ac[0]

    lag_min = max(2, int(math.floor(60.0 / bpm_max / hop_sec)))
    lag_max = min(n // 2 - 1, int(math.ceil(60.0 / bpm_min / hop_sec)))
    if lag_max <= lag_min:
        return [120.0]

    scored: list[tuple[float, float]] = []
    for lag in range(lag_min, lag_max + 1):
        bpm = 60.0 / (lag * hop_sec)
        if not (bpm_min <= bpm <= bpm_max):
            continue
        comb = float(ac[lag])
        if 2 * lag < n:
            comb += 0.5 * float(ac[2 * lag])
        if 4 * lag < n:
            comb += 0.25 * float(ac[4 * lag])
        prior = math.exp(-0.5 * ((bpm - 120.0) / 55.0) ** 2)
        scored.append((comb * prior, bpm))

    scored.sort(key=lambda item: item[0], reverse=True)
    picked: list[float] = []
    for _sc, bpm in scored:
        if all(abs(bpm - p) >= 2.0 for p in picked):
            picked.append(bpm)
            if len(picked) >= 5:
                break

    # Include octave-related candidates (0.5x, 2x) when inside bounds.
    expanded = list(picked)
    for b in picked[:3]:
        for mult in (0.5, 2.0):
            cand = b * mult
            if bpm_min <= cand <= bpm_max and all(abs(cand - p) >= 2.0 for p in expanded):
                expanded.append(cand)
    return expanded or [120.0]


def _pick_downbeat_offset(
    t_frames,
    odf,
    odf_low,
    hop_sec: float,
    bpm: float,
    beat_phase_sec: float,
    beat_n: int,
) -> tuple[float, float]:
    """Return (recommended_bar_offset_ms, beat_offset_ms)."""
    period = 60.0 / float(bpm)
    bn = max(1, int(beat_n))
    bar_period = bn * period
    n = len(odf)
    strength = (odf_low + 0.5 * odf).astype(np.float64)
    win_half = max(1, int(round(0.030 / hop_sec)))

    scores = []
    for b in range(bn):
        t0 = beat_phase_sec + b * period
        total = 0.0
        count = 0
        k = 0
        while True:
            tk = t0 + k * bar_period
            fi = int(round(tk / hop_sec - STFT_FLUX_OFFSET_HOPS))
            if fi >= n:
                break
            lo = max(0, fi - win_half)
            hi = min(n, fi + win_half + 1)
            if hi > lo:
                total += float(strength[lo:hi].max())
                count += 1
            k += 1
        scores.append(total / max(1, count))
    best_b = int(np.argmax(scores)) if scores else 0
    first_downbeat = beat_phase_sec + best_b * period

    # Wrap near bar end to a small positive delay (pushing bar 1 forward).
    if first_downbeat > bar_period - 0.5 * period:
        bar_off_ms = (bar_period - first_downbeat) * 1000.0
    else:
        bar_off_ms = -first_downbeat * 1000.0

    # Also compute single-beat wrapped offset (-period/2 .. +period/2).
    if beat_phase_sec > 0.5 * period:
        beat_off_ms = (period - beat_phase_sec) * 1000.0
    else:
        beat_off_ms = -beat_phase_sec * 1000.0

    return round(float(bar_off_ms), 2), round(float(beat_off_ms), 2)


def _mean_onset_err_ms(odf, hop_sec: float, bpm: float, beat_phase_sec: float) -> float:
    n = len(odf)
    if n < 5:
        return 0.0
    thresh = float(odf.mean()) + 1.5 * float(odf.std())
    peaks = np.where(
        (odf[1:-1] > thresh) & (odf[1:-1] >= odf[:-2]) & (odf[1:-1] >= odf[2:])
    )[0] + 1
    if len(peaks) == 0:
        return 0.0
    t_peaks = (peaks.astype(np.float64) + STFT_FLUX_OFFSET_HOPS) * hop_sec
    period = 60.0 / float(bpm)
    rel = (t_peaks - beat_phase_sec) % period
    dist = np.minimum(rel, period - rel)
    return round(float(np.mean(dist) * 1000.0), 2)


def estimate_tempo_and_offset(
    mono,
    sr: int,
    *,
    bpm_min: float = 60.0,
    bpm_max: float = 200.0,
    hint_bpm: float | None = None,
    beat_n: int = 4,
) -> dict[str, Any]:
    """Estimate fractional BPM and downbeat offset from a mono/stereo audio array."""
    if np is None:
        raise RuntimeError("numpy is required for audio tempo fitting")
    bmin = max(30.0, min(280.0, float(bpm_min)))
    bmax = max(bmin + 1.0, min(300.0, float(bpm_max)))
    arr = np.asarray(mono, dtype=np.float32)
    duration_sec = round(float(arr.shape[0]) / float(max(1, sr)), 3)

    odf, odf_low, hop_sec = compute_onset_envelope(arr, sr)
    if len(odf) < 32 or float(odf.max()) < 1e-6:
        raise RuntimeError("audio signal has insufficient rhythmic onsets for tempo fit")

    # Smooth onset envelope lightly (~18ms sigma) so grid hits tolerate small jitter.
    odf_sm = _smooth_gaussian(odf, sigma_frames=0.018 / hop_sec)
    t_frames = (np.arange(len(odf_sm), dtype=np.float64) + STFT_FLUX_OFFSET_HOPS) * hop_sec

    # Use only frames with meaningful energy to keep phase-folding sharp and fast.
    active_mask = odf_sm > (float(odf_sm.mean()) * 0.25)
    if int(active_mask.sum()) >= 32:
        t_eval = t_frames[active_mask]
        w_eval = odf_sm[active_mask].astype(np.float64)
    else:
        t_eval = t_frames
        w_eval = odf_sm.astype(np.float64)

    coarse = _coarse_candidates(odf, hop_sec, bmin, bmax, hint_bpm)

    # Medium pass: +/- 1.5 BPM at 0.05 BPM steps around each coarse candidate.
    bins_n = 128
    best_per_cand: list[tuple[float, float, float]] = []  # (score, p2m, bpm)
    seen_bpm: set[int] = set()
    best_score = -1.0
    best_bpm = coarse[0]
    best_p2m = 1.0
    best_hist = None
    best_peak_i = 0

    for c in coarse:
        lo = max(bmin, c - 1.5)
        hi = min(bmax, c + 1.5)
        cand_best = (-1.0, 1.0, c)
        for bpm in np.arange(lo, hi + 0.025, 0.05):
            b_val = round(float(bpm), 2)
            key = int(round(b_val * 20))
            if key in seen_bpm:
                continue
            seen_bpm.add(key)
            sc, p2m, hist, peak_i = _phase_fold_score(t_eval, w_eval, b_val, bins_n=bins_n)
            if sc > cand_best[0]:
                cand_best = (sc, p2m, b_val)
            if sc > best_score:
                best_score, best_p2m, best_bpm = sc, p2m, b_val
                best_hist, best_peak_i = hist, peak_i
        if cand_best[0] > 0:
            best_per_cand.append(cand_best)

    # Fine pass: +/- 0.10 BPM at 0.01 BPM steps around best_bpm.
    lo_f = max(bmin, best_bpm - 0.10)
    hi_f = min(bmax, best_bpm + 0.10)
    for bpm in np.arange(lo_f, hi_f + 0.005, 0.01):
        b_val = round(float(bpm), 2)
        sc, p2m, hist, peak_i = _phase_fold_score(t_eval, w_eval, b_val, bins_n=bins_n)
        if sc > best_score:
            best_score, best_p2m, best_bpm = sc, p2m, b_val
            best_hist, best_peak_i = hist, peak_i

    # If exact double/half BPM sits close in score and beats extreme tempos, keep octave sane.
    # Parabolic interpolation of the circular phase histogram peak.
    assert best_hist is not None
    y0 = float(best_hist[(best_peak_i - 1) % bins_n])
    y1 = float(best_hist[best_peak_i])
    y2 = float(best_hist[(best_peak_i + 1) % bins_n])
    denom = 2.0 * (2.0 * y1 - y0 - y2)
    adj = (y0 - y2) / denom if abs(denom) > 1e-9 else 0.0
    adj = max(-0.5, min(0.5, adj))
    period = 60.0 / best_bpm
    # Linear-interpolated binning centers bin i at integer phase position i.
    beat_phase_sec = ((best_peak_i + adj) / bins_n) * period
    beat_phase_sec = beat_phase_sec % period

    rec_off_ms, beat_off_ms = _pick_downbeat_offset(
        t_frames, odf_sm, _smooth_gaussian(odf_low, 0.018 / hop_sec),
        hop_sec, best_bpm, beat_phase_sec, beat_n,
    )
    confidence = round(min(1.0, max(0.0, (best_p2m - 1.0) / 4.0)), 4)
    err_ms = _mean_onset_err_ms(odf, hop_sec, best_bpm, beat_phase_sec)

    best_per_cand.sort(key=lambda item: item[0], reverse=True)
    top_cands: list[dict[str, float]] = []
    for sc, _p2m, b_val in best_per_cand:
        if all(abs(b_val - tc["bpm"]) >= 1.5 for tc in top_cands):
            top_cands.append({"bpm": round(b_val, 2), "score": round(sc / max(best_score, 1e-9), 4)})
            if len(top_cands) >= 5:
                break

    return {
        "estimated_bpm": round(float(best_bpm), 2),
        "recommended_offset_ms": rec_off_ms,
        "beat_offset_ms": beat_off_ms,
        "confidence": confidence,
        "mean_onset_err_ms": err_ms,
        "duration_sec": duration_sec,
        "candidates": top_cands,
    }


def fit_song_tempo(
    song: model.Song,
    *,
    audio_track_idx: int | None = None,
    clip_idx: int = 0,
    bpm_min: float = 60.0,
    bpm_max: float = 200.0,
    hint_bpm: float | None = None,
    cache: audio_engine.AudioCache | None = None,
) -> dict[str, Any]:
    """Fit tempo & head offset from one AudioTrack clip or mixed audible stems."""
    if np is None:
        raise RuntimeError("numpy is required for audio tempo fitting")
    if not song.audio_tracks:
        raise RuntimeError("song has no audio tracks to analyze")

    own_cache = cache is None
    use_cache = cache if cache is not None else audio_engine.AudioCache()
    try:
        if audio_track_idx is not None:
            if not (0 <= audio_track_idx < len(song.audio_tracks)):
                raise ValueError(f"audio_track out of range (1..{len(song.audio_tracks)})")
            at = song.audio_tracks[audio_track_idx]
            if not (0 <= clip_idx < len(at.clips)):
                raise ValueError(f"clip_idx out of range (0..{len(at.clips) - 1})")
            clip = at.clips[clip_idx]
            resolved = format_project.resolve_audio_path(clip.path, song.source_path)
            if not resolved or not os.path.isfile(resolved):
                raise FileNotFoundError(f"audio file not found: {clip.path}")
            audio = use_cache.get(resolved)
            if audio is None or audio.data is None or len(audio.data) == 0:
                raise RuntimeError(f"failed to decode audio file: {resolved}")
            sr = int(audio.sample_rate)
            total = int(audio.data.shape[0])
            s_lo = max(0, int(round(max(0.0, float(clip.trim_in_sec)) * sr)))
            s_hi = (
                total if clip.trim_out_sec is None
                else min(total, int(round(max(0.0, float(clip.trim_out_sec)) * sr)))
            )
            if s_hi <= s_lo:
                raise RuntimeError("audio clip trim range is empty")
            seg = audio.data[s_lo:s_hi]
            mono = seg if seg.ndim == 1 else (0.5 * (seg[:, 0] + seg[:, 1]))
            mono = np.array(mono, dtype=np.float32, copy=True)
            src_name = at.name or os.path.basename(resolved)
            used_idx = audio_track_idx + 1
        else:
            # Mix audible AudioTracks (prefer drum/percussion weights implicitly via stereo mix)
            tracks = []
            sr = audio_engine.SAMPLE_RATE
            max_len = 0
            for ai, at in enumerate(song.audio_tracks):
                if not model.audio_track_audible(song, ai) or not at.clips:
                    continue
                clip = at.clips[0]
                resolved = format_project.resolve_audio_path(clip.path, song.source_path)
                if not resolved or not os.path.isfile(resolved):
                    continue
                audio = use_cache.get(resolved)
                if audio is None or audio.data is None or len(audio.data) == 0:
                    continue
                sr = int(audio.sample_rate)
                seg = audio.data
                m = seg if seg.ndim == 1 else (0.5 * (seg[:, 0] + seg[:, 1]))
                tracks.append(m)
                max_len = max(max_len, len(m))
            if not tracks:
                raise RuntimeError("no audible readable audio tracks found")
            mono = np.zeros(max_len, dtype=np.float32)
            for m in tracks:
                mono[:len(m)] += m
            peak = float(np.max(np.abs(mono)))
            if peak > 1e-6:
                mono /= peak
            src_name = f"mix ({len(tracks)} track{'s' if len(tracks) != 1 else ''})"
            used_idx = None
    finally:
        if own_cache:
            use_cache.close()

    res = estimate_tempo_and_offset(
        mono,
        sr,
        bpm_min=bpm_min,
        bpm_max=bpm_max,
        hint_bpm=hint_bpm,
        beat_n=song.beat_n,
    )
    res["audio_track"] = used_idx
    res["source_name"] = src_name
    return res


# ---------------------------------------------------------------------------
# Phase 7: Suno late-rhythm gain automation patch & 2-take audio comping
# ---------------------------------------------------------------------------

def _measure_times(song: model.Song, exp: model.Expanded, n_meas: int) -> list[float]:
    return [
        audio_engine._meas_to_sec_timeline(song, exp, m, time_shift=0)
        for m in range(max(0, int(n_meas)) + 1)
    ]


def _extract_track_pcm_window(
    song: model.Song,
    at: model.AudioTrack,
    exp: model.Expanded,
    t_lo: float,
    t_hi: float,
    use_cache: audio_engine.AudioCache,
    sr: int = audio_engine.SAMPLE_RATE,
):
    """Render one AudioTrack's clips (mono, raw clip gain) into `[t_lo, t_hi)`."""
    f_lo = int(round(t_lo * sr))
    f_hi = int(round(t_hi * sr))
    n = max(0, f_hi - f_lo)
    buf = np.zeros(n, dtype=np.float32)
    if n == 0:
        return buf
    global_off_ms = float(getattr(song, "audio_offset_ms", 0.0))
    for clip in at.clips:
        resolved = format_project.resolve_audio_path(clip.path, song.source_path)
        if not resolved or not os.path.isfile(resolved):
            continue
        audio = use_cache.get(resolved)
        if audio is None or audio.data is None or len(audio.data) == 0:
            continue
        total_src = int(audio.data.shape[0])
        c_tick = audio_engine._clip_start_tick(song, exp, clip)
        tick_sec = audio_engine._tempo_tick_to_seconds(song.time_base, exp.tempo_events, max(0, c_tick))
        raw_sec = tick_sec + (global_off_ms + float(clip.offset_ms)) / 1000.0
        trim_in = max(0.0, float(clip.trim_in_sec))
        if raw_sec < 0.0:
            eff_trim_in = trim_in + (-raw_sec)
            tl_start = 0
        else:
            eff_trim_in = trim_in
            tl_start = int(round(raw_sec * sr))
        src_start = int(round(eff_trim_in * sr))
        if src_start >= total_src:
            continue
        src_end = (
            total_src if clip.trim_out_sec is None
            else min(total_src, int(round(max(0.0, float(clip.trim_out_sec)) * sr)))
        )
        length = src_end - src_start
        if length <= 0:
            continue
        tl_end = tl_start + length
        ov_lo = max(f_lo, tl_start)
        ov_hi = min(f_hi, tl_end)
        if ov_hi <= ov_lo:
            continue
        s_lo = src_start + (ov_lo - tl_start)
        s_hi = s_lo + (ov_hi - ov_lo)
        seg = audio.data[s_lo:s_hi]
        mono = seg if seg.ndim == 1 else (0.5 * (seg[:, 0] + seg[:, 1]))
        g = audio_engine._db_to_lin(float(clip.gain_db))
        buf[ov_lo - f_lo : ov_hi - f_lo] += np.asarray(mono, dtype=np.float32) * g
    return buf


def _track_end_sec(
    song: model.Song,
    at: model.AudioTrack,
    exp: model.Expanded,
    use_cache: audio_engine.AudioCache,
) -> float:
    global_off_ms = float(getattr(song, "audio_offset_ms", 0.0))
    end_sec = 0.0
    for clip in at.clips:
        resolved = format_project.resolve_audio_path(clip.path, song.source_path)
        if not resolved or not os.path.isfile(resolved):
            continue
        audio = use_cache.get(resolved)
        if audio is None or audio.data is None or len(audio.data) == 0:
            continue
        c_tick = audio_engine._clip_start_tick(song, exp, clip)
        tick_sec = audio_engine._tempo_tick_to_seconds(song.time_base, exp.tempo_events, max(0, c_tick))
        raw_sec = tick_sec + (global_off_ms + float(clip.offset_ms)) / 1000.0
        trim_in = max(0.0, float(clip.trim_in_sec))
        eff_trim_in = trim_in + (-raw_sec) if raw_sec < 0.0 else trim_in
        tl_start = max(0.0, raw_sec)
        src_end = audio.duration_sec if clip.trim_out_sec is None else min(audio.duration_sec, max(0.0, float(clip.trim_out_sec)))
        dur = max(0.0, src_end - eff_trim_in)
        end_sec = max(end_sec, tl_start + dur)
    return end_sec


def _bar_count_for_audio(song: model.Song, exp: model.Expanded, end_sec: float) -> int:
    nominal = model.nominal_measure_ticks(song)
    upb = exp.tempo_events[-1][1] if exp.tempo_events else 500000.0
    bar_sec = max(0.05, (nominal / float(max(1, song.time_base))) * (upb / 1e6))
    est_bars = int(math.ceil(end_sec / bar_sec)) if end_sec > 0.0 else 0
    return max(1, max(song.max_measures(), est_bars))


def _rms_db(x) -> float:
    if len(x) == 0:
        return -80.0
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2)))
    if rms <= 1e-4:
        return -80.0
    return max(-80.0, 20.0 * math.log10(rms))


def analyze_suno_rhythm_patch(
    song: model.Song,
    audio_track_idx: int,
    *,
    start_meas: int | None = None,
    mode: str = "auto_boost",
    gain_db: float | None = None,
    ramp_sec: float = 0.25,
    max_boost_db: float = 6.0,
    cache: audio_engine.AudioCache | None = None,
) -> dict[str, Any]:
    """Analyze late-song RMS sag on a stem and propose AudioGainRegion patches."""
    if np is None:
        raise RuntimeError("numpy is required for Suno rhythm patch analysis")
    mode_n = str(mode or "auto_boost").strip().lower()
    if mode_n in ("auto", "boost"):
        mode_n = "auto_boost"
    if mode_n not in ("auto_boost", "duck"):
        raise ValueError(f"invalid mode {mode!r} (expected 'auto_boost' or 'duck')")
    if not (0 <= audio_track_idx < len(song.audio_tracks)):
        raise ValueError(f"audio_track out of range (1..{len(song.audio_tracks)})")

    at = song.audio_tracks[audio_track_idx]
    exp = model.expand_song(song, include_muted=True)
    sr = audio_engine.SAMPLE_RATE
    own_cache = cache is None
    use_cache = cache if cache is not None else audio_engine.AudioCache(sample_rate=sr)
    try:
        end_sec = _track_end_sec(song, at, exp, use_cache)
        n_bars = _bar_count_for_audio(song, exp, end_sec)
        times = _measure_times(song, exp, n_bars)
        bar_rms: list[float] = []
        for mi in range(n_bars):
            x = _extract_track_pcm_window(song, at, exp, times[mi], times[mi + 1], use_cache, sr=sr)
            bar_rms.append(_rms_db(x))
    finally:
        if own_cache:
            use_cache.close()

    active_bars = [mi for mi, db in enumerate(bar_rms) if db > -50.0]
    if start_meas is not None:
        split_m = max(0, int(start_meas))
    elif active_bars:
        split_m = active_bars[len(active_bars) // 2]
    else:
        split_m = n_bars // 2

    early_vals = [bar_rms[mi] for mi in active_bars if mi < split_m]
    late_vals = [bar_rms[mi] for mi in active_bars if mi >= split_m]
    early_rms_db = round(float(np.median(early_vals)), 2) if early_vals else -80.0
    late_rms_db = round(float(np.median(late_vals)), 2) if late_vals else -80.0
    drop_db = round(early_rms_db - late_rms_db, 2) if (early_vals and late_vals) else 0.0
    ramp = max(0.0, float(ramp_sec))

    region_objs: list[model.AudioGainRegion] = []
    note = ""

    if mode_n == "duck":
        db = -60.0 if gain_db is None else max(-60.0, min(12.0, float(gain_db)))
        region_objs.append(
            model.AudioGainRegion(
                start_meas=split_m,
                end_meas=None,
                gain_db=db,
                ramp_sec=ramp,
                label="Suno late rhythm duck",
            )
        )
    else:
        if gain_db is not None:
            db = max(-60.0, min(12.0, float(gain_db)))
            region_objs.append(
                model.AudioGainRegion(
                    start_meas=split_m,
                    end_meas=None,
                    gain_db=db,
                    ramp_sec=ramp,
                    label="Suno late rhythm boost",
                )
            )
        else:
            max_b = max(0.5, min(12.0, float(max_boost_db)))
            sagged: list[tuple[int, float]] = []
            for mi in range(split_m, n_bars):
                if bar_rms[mi] <= -50.0:
                    continue
                deficit = early_rms_db - bar_rms[mi]
                if deficit >= 1.0:
                    boost = min(max_b, round(deficit * 2.0) / 2.0)
                    sagged.append((mi, boost))
            if not sagged:
                note = "no late-song RMS drop detected (>=1.0 dB)"
            else:
                runs: list[list[tuple[int, float]]] = []
                for mi, boost in sagged:
                    if runs and mi == runs[-1][-1][0] + 1 and abs(boost - runs[-1][-1][1]) <= 1.0:
                        runs[-1].append((mi, boost))
                    else:
                        runs.append([(mi, boost)])
                while len(runs) > 8:
                    # Merge the pair of runs with closest average boost.
                    best_k = min(
                        range(len(runs) - 1),
                        key=lambda k: abs(
                            sum(b for _, b in runs[k]) / len(runs[k])
                            - sum(b for _, b in runs[k + 1]) / len(runs[k + 1])
                        ),
                    )
                    runs[best_k].extend(runs[best_k + 1])
                    del runs[best_k + 1]
                for run in runs:
                    sm_r = run[0][0]
                    em_r = run[-1][0] + 1
                    avg_b = round((sum(b for _, b in run) / len(run)) * 2.0) / 2.0
                    region_objs.append(
                        model.AudioGainRegion(
                            start_meas=sm_r,
                            end_meas=em_r,
                            gain_db=avg_b,
                            ramp_sec=ramp,
                            label="Suno late rhythm patch",
                        )
                    )

    regions_dict = [
        {
            "start_meas": r.start_meas + 1,
            "end_meas": None if r.end_meas is None else r.end_meas,  # 1-based inclusive == 0-based exclusive
            "gain_db": round(float(r.gain_db), 2),
            "ramp_sec": round(float(r.ramp_sec), 3),
            "label": r.label,
        }
        for r in region_objs
    ]
    out: dict[str, Any] = {
        "audio_track": audio_track_idx + 1,
        "mode": mode_n,
        "start_meas": split_m + 1,
        "total_measures": n_bars,
        "early_rms_db": early_rms_db,
        "late_rms_db": late_rms_db,
        "drop_db": drop_db,
        "regions": regions_dict,
        "region_objects": region_objs,
    }
    if note:
        out["note"] = note
    return out


def _bar_audio_metrics(x, sr: int) -> dict[str, float]:
    rms_db = _rms_db(x)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if len(x) == 0 or rms_db <= -70.0:
        return {"rms_db": rms_db, "peak": peak, "onset_clarity": 0.0, "centroid_hz": 0.0}

    # Onset clarity: 25ms frame positive RMS-diff peak-to-mean ratio.
    hop = max(1, int(round(0.025 * sr)))
    n_fr = len(x) // hop
    if n_fr >= 3:
        frames = x[: n_fr * hop].reshape(n_fr, hop)
        f_rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
        diff = np.maximum(0.0, np.diff(f_rms))
        mean_d = float(np.mean(diff))
        clarity = float(np.max(diff) / mean_d) if mean_d > 1e-6 else 0.0
    else:
        clarity = 0.0

    # Spectral centroid (200..12000 Hz) for brightness vs muddiness.
    win_n = min(len(x), 16384)
    if win_n >= 64:
        seg = x[:win_n].astype(np.float64) * np.hanning(win_n)
        mag = np.abs(np.fft.rfft(seg))
        freqs = np.fft.rfftfreq(win_n, d=1.0 / sr)
        mask = (freqs >= 200.0) & (freqs <= 12000.0)
        msum = float(np.sum(mag[mask]))
        centroid = float(np.sum(freqs[mask] * mag[mask]) / msum) if msum > 1e-9 else 0.0
    else:
        centroid = 0.0

    return {
        "rms_db": round(rms_db, 2),
        "peak": round(peak, 4),
        "onset_clarity": round(clarity, 3),
        "centroid_hz": round(centroid, 1),
    }


def compare_audio_takes(
    song: model.Song,
    take_a_idx: int,
    take_b_idx: int,
    *,
    start_meas: int = 0,
    end_meas: int | None = None,
    cache: audio_engine.AudioCache | None = None,
) -> dict[str, Any]:
    """Compare two AudioTracks measure-by-measure and recommend A/B/tie."""
    if np is None:
        raise RuntimeError("numpy is required for audio take comparison")
    if not (0 <= take_a_idx < len(song.audio_tracks)):
        raise ValueError(f"take_a out of range (1..{len(song.audio_tracks)})")
    if not (0 <= take_b_idx < len(song.audio_tracks)):
        raise ValueError(f"take_b out of range (1..{len(song.audio_tracks)})")

    at_a = song.audio_tracks[take_a_idx]
    at_b = song.audio_tracks[take_b_idx]
    exp = model.expand_song(song, include_muted=True)
    sr = audio_engine.SAMPLE_RATE
    own_cache = cache is None
    use_cache = cache if cache is not None else audio_engine.AudioCache(sample_rate=sr)
    try:
        end_a = _track_end_sec(song, at_a, exp, use_cache)
        end_b = _track_end_sec(song, at_b, exp, use_cache)
        max_m = _bar_count_for_audio(song, exp, max(end_a, end_b))
        sm = max(0, min(int(start_meas), max_m - 1))
        em = (max_m - 1) if end_meas is None else max(sm, min(int(end_meas), max_m - 1))
        times = _measure_times(song, exp, em + 1)

        measures_out: list[dict[str, Any]] = []
        a_wins = b_wins = ties = 0
        for mi in range(sm, em + 1):
            xa = _extract_track_pcm_window(song, at_a, exp, times[mi], times[mi + 1], use_cache, sr=sr)
            xb = _extract_track_pcm_window(song, at_b, exp, times[mi], times[mi + 1], use_cache, sr=sr)
            ma = _bar_audio_metrics(xa, sr)
            mb = _bar_audio_metrics(xb, sr)

            if ma["rms_db"] < -50.0 and mb["rms_db"] >= -45.0:
                rec, reason = "B", "active signal"
            elif mb["rms_db"] < -50.0 and ma["rms_db"] >= -45.0:
                rec, reason = "A", "active signal"
            elif ma["rms_db"] < -50.0 and mb["rms_db"] < -50.0:
                rec, reason = "tie", "both silent"
            else:
                c_sum = ma["onset_clarity"] + mb["onset_clarity"]
                d_clar = (ma["onset_clarity"] - mb["onset_clarity"]) / c_sum if c_sum > 1e-6 else 0.0
                f_sum = ma["centroid_hz"] + mb["centroid_hz"]
                d_cent = (ma["centroid_hz"] - mb["centroid_hz"]) / f_sum if f_sum > 1e-6 else 0.0
                d_rms = max(-1.0, min(1.0, (ma["rms_db"] - mb["rms_db"]) / 12.0))
                score = 0.40 * d_clar + 0.35 * d_cent + 0.25 * d_rms
                if abs(score) < 0.08:
                    rec, reason = "tie", "similar quality"
                else:
                    rec = "A" if score > 0 else "B"
                    contribs = [
                        (abs(0.40 * d_clar), "higher clarity"),
                        (abs(0.35 * d_cent), "brighter spectrum"),
                        (abs(0.25 * d_rms), "stronger level"),
                    ]
                    reason = max(contribs, key=lambda x: x[0])[1]

            if rec == "A":
                a_wins += 1
            elif rec == "B":
                b_wins += 1
            else:
                ties += 1
            measures_out.append({
                "meas": mi + 1,
                "recommended": rec,
                "reason": reason,
                "a": ma,
                "b": mb,
            })
    finally:
        if own_cache:
            use_cache.close()

    return {
        "take_a": take_a_idx + 1,
        "take_b": take_b_idx + 1,
        "start_meas": sm + 1,
        "end_meas": em + 1,
        "measures": measures_out,
        "summary": {
            "a_wins": a_wins,
            "b_wins": b_wins,
            "ties": ties,
            "total": len(measures_out),
        },
    }


def comp_audio_takes(
    song: model.Song,
    take_a_idx: int,
    take_b_idx: int,
    choices: Any = "auto",
    *,
    target_audio_track_idx: int | None = None,
    start_meas: int = 0,
    end_meas: int | None = None,
    crossfade_sec: float = 0.05,
    mute_sources: bool = True,
    cache: audio_engine.AudioCache | None = None,
) -> dict[str, Any]:
    """Assemble a comped AudioTrack from 2 takes with boundary crossfades."""
    if not (0 <= take_a_idx < len(song.audio_tracks)):
        raise ValueError(f"take_a out of range (1..{len(song.audio_tracks)})")
    if not (0 <= take_b_idx < len(song.audio_tracks)):
        raise ValueError(f"take_b out of range (1..{len(song.audio_tracks)})")

    if choices is None or (isinstance(choices, str) and choices.strip().lower() == "auto"):
        cmp = compare_audio_takes(
            song, take_a_idx, take_b_idx,
            start_meas=start_meas, end_meas=end_meas, cache=cache,
        )
        choices_map = {
            m["meas"] - 1: ("A" if m["recommended"] in ("A", "tie") else "B")
            for m in cmp["measures"]
        }
    else:
        choices_map = model.parse_comp_choices(choices, start_meas=start_meas, end_meas=end_meas)

    if not choices_map:
        raise ValueError("no measures selected for audio comp")

    # Group consecutive bars sharing the same take.
    sorted_items = sorted(choices_map.items())
    runs: list[tuple[int, int, str]] = []
    for mi, tk in sorted_items:
        if runs and mi == runs[-1][1] and tk == runs[-1][2]:
            runs[-1] = (runs[-1][0], mi + 1, tk)
        else:
            runs.append((mi, mi + 1, tk))

    exp = model.expand_song(song, include_muted=True)
    max_end_m = max(r[1] for r in runs)
    times = _measure_times(song, exp, max_end_m)
    global_off_ms = float(getattr(song, "audio_offset_ms", 0.0))
    xf = max(0.0, float(crossfade_sec))
    half_xf = xf * 0.5

    at_a = song.audio_tracks[take_a_idx]
    at_b = song.audio_tracks[take_b_idx]
    new_clips: list[model.AudioClip] = []
    segments_out: list[dict[str, Any]] = []

    own_cache = cache is None
    use_cache = cache if cache is not None else audio_engine.AudioCache()
    try:
        for ri, (m_lo, m_hi, tk) in enumerate(runs):
            src = at_a if tk == "A" else at_b
            t_lo = times[m_lo]
            t_hi = times[m_hi]
            has_prev = ri > 0
            has_next = ri < len(runs) - 1
            actual_start = max(0.0, t_lo - (half_xf if has_prev else 0.0))
            actual_end = t_hi + (half_xf if has_next else 0.0)
            fi = xf if has_prev else 0.0
            fo = xf if has_next else 0.0

            placed_for_run = 0
            for c in src.clips:
                resolved = format_project.resolve_audio_path(c.path, song.source_path)
                if not resolved or not os.path.isfile(resolved):
                    continue
                audio = use_cache.get(resolved)
                if audio is None:
                    continue
                c_tick = audio_engine._clip_start_tick(song, exp, c)
                tick_sec = audio_engine._tempo_tick_to_seconds(song.time_base, exp.tempo_events, max(0, c_tick))
                origin_sec = tick_sec + (global_off_ms + float(c.offset_ms)) / 1000.0
                src_dur = (
                    audio.duration_sec if c.trim_out_sec is None
                    else min(audio.duration_sec, max(0.0, float(c.trim_out_sec)))
                )
                c_tl_start = origin_sec
                c_tl_end = origin_sec + max(0.0, src_dur - max(0.0, float(c.trim_in_sec)))
                ov_s = max(actual_start, c_tl_start)
                ov_e = min(actual_end, c_tl_end)
                if ov_e <= ov_s:
                    continue
                trim_in = max(0.0, float(c.trim_in_sec)) + (ov_s - origin_sec)
                trim_out = max(trim_in, max(0.0, float(c.trim_in_sec)) + (ov_e - origin_sec))
                off_ms = (ov_s - t_lo) * 1000.0 - global_off_ms
                new_clips.append(
                    model.AudioClip(
                        path=c.path,
                        start_meas=m_lo,
                        start_tick=0,
                        offset_ms=round(off_ms, 3),
                        trim_in_sec=round(trim_in, 6),
                        trim_out_sec=round(trim_out, 6),
                        fade_in_sec=round(fi, 4),
                        fade_out_sec=round(fo, 4),
                        gain_db=max(-60.0, min(12.0, float(src.gain_db) + float(c.gain_db))),
                    )
                )
                placed_for_run += 1

            segments_out.append({
                "start_meas": m_lo + 1,
                "end_meas": m_hi,  # 1-based inclusive
                "take": tk,
                "clips": placed_for_run,
            })
    finally:
        if own_cache:
            use_cache.close()

    if target_audio_track_idx is not None:
        if not (0 <= target_audio_track_idx < len(song.audio_tracks)):
            raise ValueError(f"target_audio_track out of range (1..{len(song.audio_tracks)})")
        tgt_idx = target_audio_track_idx
        tgt_track = song.audio_tracks[tgt_idx]
        tgt_track.clips = new_clips
        tgt_track.muted = False
    else:
        tgt_track = model.AudioTrack(
            name=f"COMP A{take_a_idx + 1}+A{take_b_idx + 1}",
            muted=False,
            solo=False,
            gain_db=0.0,
            pan=0.0,
            clips=new_clips,
        )
        song.audio_tracks.append(tgt_track)
        tgt_idx = len(song.audio_tracks) - 1

    muted_sources: list[int] = []
    if mute_sources:
        for si in (take_a_idx, take_b_idx):
            if si != tgt_idx:
                song.audio_tracks[si].muted = True
                if (si + 1) not in muted_sources:
                    muted_sources.append(si + 1)

    return {
        "target_audio_track": tgt_idx + 1,
        "name": tgt_track.name,
        "clips_created": len(new_clips),
        "segments": segments_out,
        "muted_sources": muted_sources,
    }

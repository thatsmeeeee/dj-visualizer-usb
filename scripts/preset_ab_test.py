#!/usr/bin/env python3
from __future__ import annotations

import csv
import random
import statistics
import subprocess
import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class PresetCfg:
    name: str
    beat_k: float
    beat_cooldown_ms: float
    onset_mode: str
    onset_alpha: float
    onset_mean_mul: float
    onset_median_beta: float


OLD_PRESETS = [
    PresetCfg("CLUB", 1.35, 120, "mean", 1.5, 1.2, 0.30),
    PresetCfg("TECHNO", 1.22, 100, "mean", 1.3, 1.2, 0.25),
    PresetCfg("BASS", 1.18, 85, "median", 1.4, 1.2, 0.30),
    PresetCfg("OPEN AIR", 1.25, 110, "mean", 1.5, 1.2, 0.30),
    PresetCfg("LOW POWER", 1.45, 135, "mean", 1.5, 1.2, 0.30),
]

NEW_PRESETS = [
    PresetCfg("CLUB", 1.38, 122, "mean", 1.52, 1.22, 0.30),
    PresetCfg("TECHNO", 1.30, 112, "mean", 1.45, 1.22, 0.30),
    PresetCfg("BASS", 1.34, 120, "median", 1.60, 1.30, 0.44),
    PresetCfg("OPEN AIR", 1.34, 126, "mean", 1.52, 1.22, 0.30),
    PresetCfg("LOW POWER", 1.42, 138, "mean", 1.52, 1.22, 0.30),
]


def decode_f32(ffmpeg_bin: Path, track: Path, sr: int = 44100) -> np.ndarray:
    cmd = [str(ffmpeg_bin), "-v", "error", "-i", str(track), "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    out = subprocess.run(cmd, check=True, stdout=subprocess.PIPE).stdout
    return np.frombuffer(out, dtype=np.float32)


def collect_tracks(root: Path, recursive: bool, exts: tuple[str, ...]) -> list[Path]:
    walker = root.rglob if recursive else root.glob
    tracks: list[Path] = []
    for ext in exts:
        for p in walker(f"*{ext}"):
            if p.name.startswith("._"):
                continue
            tracks.append(p)
    return sorted(set(tracks))


def hz_to_bin(hz: float, nyquist: float, n_bins: int) -> int:
    return max(0, min(n_bins - 1, int(round((hz / nyquist) * n_bins))))


def old_weights(preset: str, hz: float) -> float:
    if preset == "TECHNO":
        return 0.2 if hz < 40 else 1.4 if hz < 200 else 1.0 if hz < 500 else 0.7 if hz < 2000 else 0.25
    if preset == "BASS":
        return 0.3 if hz < 40 else 1.5 if hz < 200 else 1.2 if hz < 500 else 0.6 if hz < 3000 else 0.25
    return 1.0


def new_profile_weights(hz: float, techno_bias: float, bass_bias: float) -> float:
    flat = 1.0
    tech = 0.25 if hz < 40 else 1.35 if hz < 200 else 1.0 if hz < 500 else 0.65 if hz < 2000 else 0.28
    bass = 0.35 if hz < 40 else 1.25 if hz < 200 else 1.05 if hz < 500 else 0.55 if hz < 3000 else 0.30
    return flat + techno_bias * (tech - flat) + bass_bias * (bass - flat)


def spec_bytes(frame: np.ndarray, fft_size: int) -> np.ndarray:
    s = np.fft.rfft(frame * np.hanning(fft_size))
    db = 20 * np.log10(np.abs(s) + 1e-8)
    db = np.clip(db, -90.0, -18.0)
    return ((db + 90.0) / 72.0 * 255.0).astype(np.float32)


def bpm_from_intervals(intervals: list[float]) -> float:
    if len(intervals) < 4:
        return 0.0
    dt = float(np.median(np.array(intervals, dtype=np.float32)))
    bpm = 60.0 / max(dt, 1e-6)
    per = dt
    while bpm < 70:
        bpm *= 2
        per /= 2
    while bpm > 180:
        bpm /= 2
        per *= 2
    return 60.0 / per


def run_engine(audio: np.ndarray, preset: PresetCfg, use_new_auto: bool, sr: int = 44100, max_seconds: float = 120.0) -> dict[str, float]:
    fft_size = 2048
    hop = int(round(sr / 100.0))
    n_bins = fft_size // 2 + 1
    nyquist = sr / 2.0
    sub0, sub1 = hz_to_bin(40, nyquist, n_bins), hz_to_bin(120, nyquist, n_bins)
    bas0, bas1 = hz_to_bin(120, nyquist, n_bins), hz_to_bin(250, nyquist, n_bins)
    mid0, mid1 = hz_to_bin(250, nyquist, n_bins), hz_to_bin(3000, nyquist, n_bins)
    hi0, hi1 = hz_to_bin(3000, nyquist, n_bins), hz_to_bin(9000, nyquist, n_bins)
    hz_per_bin = nyquist / n_bins

    prev = np.zeros(n_bins, dtype=np.float32)
    flux_hist = np.full(48, 0.01, dtype=np.float32)
    flux_idx = 0
    short_energy = 0.05
    last_beat_t = -1e9
    beat_period = 0.5
    next_beat_at = 0.0
    bpm_conf = 0.0
    intervals: list[float] = []
    beats = 0
    onsets = 0

    techno_bias = 0.0
    bass_bias = 0.0
    hi_idx = np.arange(hi1 + 1, dtype=np.float32)
    hz_axis = hi_idx * hz_per_bin
    old_w = np.array([old_weights(preset.name, hz) for hz in hz_axis], dtype=np.float32)
    flat_w = np.ones(hi1 + 1, dtype=np.float32)
    tech_w = np.array(
        [0.25 if hz < 40 else 1.35 if hz < 200 else 1.0 if hz < 500 else 0.65 if hz < 2000 else 0.28 for hz in hz_axis],
        dtype=np.float32,
    )
    bass_w = np.array(
        [0.35 if hz < 40 else 1.25 if hz < 200 else 1.05 if hz < 500 else 0.55 if hz < 3000 else 0.30 for hz in hz_axis],
        dtype=np.float32,
    )
    max_samples = min(len(audio), int(max_seconds * sr))
    audio = audio[:max_samples]

    for start in range(0, max(0, len(audio) - fft_size), hop):
        frame = audio[start : start + fft_size]
        if len(frame) < fft_size:
            break
        t_sec = start / sr
        sp = spec_bytes(frame, fft_size)
        sub = float(np.mean(sp[sub0 : sub1 + 1]) / 255.0)
        bass = float(np.mean(sp[bas0 : bas1 + 1]) / 255.0)
        mid = float(np.mean(sp[mid0 : mid1 + 1]) / 255.0)
        high = float(np.mean(sp[hi0 : hi1 + 1]) / 255.0)
        energy = sub * 0.35 + bass * 0.35 + mid * 0.2 + high * 0.1

        diff = np.maximum(0.0, sp[: hi1 + 1] - prev[: hi1 + 1])
        prev[:] = sp

        flux_mean = float(np.mean(flux_hist))
        flux_std = float(np.std(flux_hist))
        flux_raw = float(np.sum(diff) / (max(1, hi1 + 1) * 255.0))
        flux_ratio = flux_raw / max(1e-5, flux_mean)

        runtime_mode = preset.onset_mode
        runtime_alpha = preset.onset_alpha
        runtime_mean_mul = preset.onset_mean_mul
        runtime_med_beta = preset.onset_median_beta
        runtime_k = preset.beat_k
        runtime_cool = preset.beat_cooldown_ms

        if use_new_auto:
            low_dom = (sub + bass) / max(0.001, energy)
            high_act = high
            flux_hot = max(0.0, min(1.0, (flux_ratio - 0.9) / 0.8))
            tech_target = max(0.0, min(1.0, low_dom * 0.46 + high_act * 0.24 + flux_hot * 0.18 + bpm_conf * 0.12))
            bass_target = max(0.0, min(1.0, low_dom * 0.52 + flux_hot * 0.34 + (1.0 - high_act) * 0.14))
            techno_bias += (tech_target - techno_bias) * 0.12
            bass_bias += (bass_target - bass_bias) * 0.12
            c = max(0.15, 1.0 - techno_bias - bass_bias)
            wsum = c + techno_bias + bass_bias
            c, t, b = c / wsum, techno_bias / wsum, bass_bias / wsum
            runtime_k = c * 1.30 + t * 1.24 + b * 1.26
            runtime_cool = c * 112 + t * 104 + b * 110
            runtime_mean_mul = c * 1.22 + t * 1.24 + b * 1.30
            runtime_alpha = c * 1.52 + t * 1.45 + b * 1.64
            runtime_med_beta = c * 0.30 + t * 0.30 + b * 0.44
            runtime_mode = "median" if (b > 0.56 and low_dom > 0.45) else "mean"

            wf = flat_w + t * (tech_w - flat_w) + b * (bass_w - flat_w)
        else:
            wf = old_w

        flux = float(np.sum(diff * wf) / (max(1, hi1 + 1) * 255.0))
        bass_flux = float(np.sum(diff[bas0 : bas1 + 1]) / (max(1, bas1 - bas0 + 1) * 255.0))
        high_flux = float(np.sum(diff[hi0 : hi1 + 1]) / (max(1, hi1 - hi0 + 1) * 255.0))
        high_flux_mean = 0.0
        high_flux_std = 0.0

        flux_hist[flux_idx] = flux
        flux_idx = (flux_idx + 1) % flux_hist.size
        flux_mean = float(np.mean(flux_hist))
        flux_std = float(np.std(flux_hist))

        if runtime_mode == "median":
            threshold = float(np.median(flux_hist) * (1.0 + runtime_med_beta))
        else:
            threshold = flux_mean + runtime_alpha * flux_std
        flux_onset = (flux > threshold) and (flux > flux_mean * runtime_mean_mul)
        if flux_onset:
            onsets += 1

        prev_fast = short_energy
        short_energy = short_energy * 0.88 + energy * 0.12
        cooldown_ok = (t_sec - last_beat_t) * 1000.0 > runtime_cool
        energy_delta = energy > max(0.04, prev_fast * (runtime_k * 0.96))
        flux_gate = flux_onset and (flux > flux_mean * runtime_mean_mul)
        phase_aligned = bpm_conf < 0.25 or next_beat_at <= 0 or abs(t_sec - next_beat_at) < max(0.10, beat_period * 0.33)
        high_trans_gate = high_flux > (high_flux_mean + 0.35 * high_flux_std)
        sub_kick = sub > 0.04 or bass_flux > 0.02
        beat = cooldown_ok and sub_kick and (energy_delta or (flux_gate and phase_aligned and high_trans_gate))
        if beat:
            beats += 1
            if last_beat_t > -1e8:
                dt = t_sec - last_beat_t
                if 0.25 <= dt <= 1.5:
                    intervals.append(dt)
                    beat_period = beat_period * 0.85 + dt * 0.15
                    next_beat_at = t_sec + beat_period
            else:
                next_beat_at = t_sec + beat_period
            last_beat_t = t_sec
            bpm_conf = min(1.0, bpm_conf + 0.08)
        else:
            bpm_conf = max(0.0, bpm_conf - 0.002)

    dur = len(audio) / sr
    bpm = bpm_from_intervals(intervals)
    cv = float(np.std(np.array(intervals)) / max(1e-6, np.mean(np.array(intervals)))) if len(intervals) >= 4 else 1.0
    bpm_det = beats / max(1e-6, dur / 60.0)
    onset_hz = onsets / max(1e-6, dur)
    stability = max(0.0, 1.0 - cv / 0.25)
    density_pen = abs(bpm_det - max(1.0, bpm)) / max(1.0, bpm if bpm > 0 else bpm_det + 1.0)
    score = stability * 0.70 + max(0.0, 1.0 - density_pen) * 0.20 + max(0.0, 1.0 - onset_hz / 7.0) * 0.10
    return {"score": score, "cv": cv, "bpm_est": bpm, "beats_per_min": bpm_det, "onset_hz": onset_hz}


def main() -> int:
    ap = argparse.ArgumentParser(description="A/B compare old vs new preset logic on local audio tracks.")
    ap.add_argument("--tracks-dir", type=Path, default=Path("/Volumes/THATSMYUSB"))
    ap.add_argument("--ffmpeg-bin", type=Path, default=Path("/Users/josefjara/Documents/New project 2/flac convertor/tools/ffmpeg"))
    ap.add_argument("--out-csv", type=Path, default=Path("/Users/josefjara/Documents/New project 2/dj-visualizer-usb/scripts/preset_ab_results.csv"))
    ap.add_argument("--recursive", action="store_true", help="Scan tracks recursively.")
    ap.add_argument("--limit", type=int, default=0, help="Optional max number of tracks to test.")
    ap.add_argument("--random", action="store_true", help="Randomly sample tracks when --limit is set.")
    ap.add_argument("--seed", type=int, default=42, help="Random seed for --random.")
    args = ap.parse_args()

    tracks = collect_tracks(args.tracks_dir, recursive=args.recursive, exts=(".flac", ".wav", ".mp3", ".m4a", ".aiff"))
    if not tracks:
        raise SystemExit("No audio files found.")
    if args.limit > 0 and len(tracks) > args.limit:
        if args.random:
            rng = random.Random(args.seed)
            tracks = sorted(rng.sample(tracks, args.limit), key=lambda p: p.name.lower())
        else:
            tracks = tracks[: args.limit]

    rows = []
    skipped = 0
    for tr in tracks:
        try:
            audio = decode_f32(args.ffmpeg_bin, tr)
        except subprocess.CalledProcessError:
            skipped += 1
            continue
        for old_p, new_p in zip(OLD_PRESETS, NEW_PRESETS):
            old = run_engine(audio, old_p, use_new_auto=False)
            new = run_engine(audio, new_p, use_new_auto=True)
            rows.append(
                {
                    "track": tr.name,
                    "preset": old_p.name,
                    "old_score": old["score"],
                    "new_score": new["score"],
                    "delta_score": new["score"] - old["score"],
                    "old_cv": old["cv"],
                    "new_cv": new["cv"],
                    "old_onset_hz": old["onset_hz"],
                    "new_onset_hz": new["onset_hz"],
                }
            )

    if not rows:
        raise SystemExit("No valid tracks were decoded.")

    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    deltas = [float(r["delta_score"]) for r in rows]
    print(f"rows={len(rows)} avg_delta={statistics.mean(deltas):.4f} median_delta={statistics.median(deltas):.4f}")
    improved = sum(1 for d in deltas if d > 0)
    worse = sum(1 for d in deltas if d < 0)
    print(f"improved={improved} worse={worse} unchanged={len(deltas)-improved-worse}")
    if skipped:
        print(f"skipped={skipped}")
    print(f"csv={args.out_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

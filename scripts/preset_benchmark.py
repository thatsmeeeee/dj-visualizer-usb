#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import math
import random
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class Preset:
    name: str
    fft_size: int
    beat_k: float
    beat_cooldown_ms: float
    onset_mode: str  # "mean" | "median"
    onset_alpha: float
    onset_median_beta: float


PRESETS = [
    Preset("CLUB", 2048, 1.35, 120, "mean", 1.5, 0.30),
    Preset("TECHNO", 2048, 1.22, 100, "mean", 1.3, 0.25),
    Preset("BASS", 2048, 1.18, 85, "median", 1.4, 0.30),
    Preset("OPEN AIR", 4096, 1.25, 110, "mean", 1.5, 0.30),
    Preset("LOW POWER", 1024, 1.45, 135, "mean", 1.5, 0.30),
]

GENRE_TAGS = {
    "The Weeknd - Blinding Lights (Official Video).flac": "synth-pop",
    "Dua Lipa - Don't Start Now (Official Music Video).flac": "dance-pop",
    "Billie Eilish - bad guy.flac": "alt-pop",
    "Post Malone - Circles.flac": "pop-rap",
    "Ed Sheeran - Shape of You (Official Music Video).flac": "pop",
    "Drake - God's Plan.flac": "hip-hop",
    "Kendrick Lamar - HUMBLE..flac": "hip-hop",
    "Calvin Harris - Summer (Official Video).flac": "edm-pop",
    "David Guetta - Titanium ft. Sia (Official Video).flac": "edm-pop",
    "SKRILLEX - Bangarang feat. Sirah [Official Music Video].flac": "bass",
}


def run_ffmpeg_decode(ffmpeg_bin: Path, track: Path, sample_rate: int = 44100) -> np.ndarray:
    cmd = [
        str(ffmpeg_bin),
        "-v",
        "error",
        "-i",
        str(track),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "-",
    ]
    proc = subprocess.run(cmd, check=True, stdout=subprocess.PIPE)
    return np.frombuffer(proc.stdout, dtype=np.float32)


def collect_tracks(root: Path, recursive: bool, exts: tuple[str, ...]) -> list[Path]:
    walker = root.rglob if recursive else root.glob
    tracks: list[Path] = []
    for ext in exts:
        for p in walker(f"*{ext}"):
            if p.name.startswith("._"):
                continue
            tracks.append(p)
    return sorted(set(tracks))


def hz_to_bin(hz: float, nyquist: float, bin_count: int) -> int:
    idx = int(round((hz / nyquist) * bin_count))
    return max(0, min(bin_count - 1, idx))


def make_flux_weights(preset_name: str, bin_count: int, sample_rate: int) -> np.ndarray:
    hz_per_bin = (sample_rate * 0.5) / bin_count
    weights = np.ones(bin_count, dtype=np.float32)
    for i in range(1, bin_count):
        hz = i * hz_per_bin
        if preset_name == "TECHNO":
            if hz < 40:
                weights[i] = 0.2
            elif hz < 200:
                weights[i] = 1.4
            elif hz < 500:
                weights[i] = 1.0
            elif hz < 2000:
                weights[i] = 0.7
            else:
                weights[i] = 0.25
        elif preset_name == "BASS":
            if hz < 40:
                weights[i] = 0.3
            elif hz < 200:
                weights[i] = 1.5
            elif hz < 500:
                weights[i] = 1.2
            elif hz < 3000:
                weights[i] = 0.6
            else:
                weights[i] = 0.25
    return weights


def spectrum_to_analyser_bytes(frame: np.ndarray, fft_size: int) -> np.ndarray:
    spec = np.fft.rfft(frame * np.hanning(fft_size))
    mag = np.abs(spec)
    db = 20.0 * np.log10(mag + 1e-8)
    db = np.clip(db, -90.0, -18.0)
    norm = (db + 90.0) / 72.0
    return (norm * 255.0).astype(np.float32)


def robust_bpm_from_intervals(intervals_sec: list[float]) -> float:
    if len(intervals_sec) < 4:
        return 0.0
    median_dt = float(np.median(np.array(intervals_sec, dtype=np.float32)))
    bpm = 60.0 / max(1e-6, median_dt)
    period = median_dt
    while bpm < 70:
        bpm *= 2
        period /= 2
    while bpm > 180:
        bpm /= 2
        period *= 2
    return 60.0 / period


def analyze_track(audio: np.ndarray, sample_rate: int, preset: Preset) -> dict[str, float]:
    fft_size = preset.fft_size
    hop = int(round(sample_rate / 100.0))
    bin_count = fft_size // 2 + 1
    nyquist = sample_rate / 2.0

    sub0, sub1 = hz_to_bin(40, nyquist, bin_count), hz_to_bin(120, nyquist, bin_count)
    bas0, bas1 = hz_to_bin(120, nyquist, bin_count), hz_to_bin(250, nyquist, bin_count)
    mid0, mid1 = hz_to_bin(250, nyquist, bin_count), hz_to_bin(3000, nyquist, bin_count)
    hi0, hi1 = hz_to_bin(3000, nyquist, bin_count), hz_to_bin(9000, nyquist, bin_count)
    flux_weights = make_flux_weights(preset.name, bin_count, sample_rate)

    flux_hist = np.full(48, 0.01, dtype=np.float32)
    flux_idx = 0
    prev_spec = np.zeros(bin_count, dtype=np.float32)
    short_energy = 0.05
    last_beat_t = -1e9
    beat_times: list[float] = []
    onset_count = 0
    flux_gate_only = 0
    beat_total = 0

    n_frames = 0
    for start in range(0, max(0, len(audio) - fft_size), hop):
        frame = audio[start : start + fft_size]
        if frame.shape[0] < fft_size:
            break
        n_frames += 1
        t_sec = start / sample_rate
        spec = spectrum_to_analyser_bytes(frame, fft_size)

        sub = float(np.mean(spec[sub0 : sub1 + 1]) / 255.0)
        bass = float(np.mean(spec[bas0 : bas1 + 1]) / 255.0)
        mid = float(np.mean(spec[mid0 : mid1 + 1]) / 255.0)
        high = float(np.mean(spec[hi0 : hi1 + 1]) / 255.0)
        energy = sub * 0.35 + bass * 0.35 + mid * 0.2 + high * 0.1

        diff = np.maximum(0.0, spec[: hi1 + 1] - prev_spec[: hi1 + 1])
        flux = float(np.sum(diff * flux_weights[: hi1 + 1]) / (max(1, hi1 + 1) * 255.0))
        bass_flux = float(np.sum(diff[bas0 : bas1 + 1]) / (max(1, bas1 - bas0 + 1) * 255.0))
        prev_spec[:] = spec

        flux_hist[flux_idx] = flux
        flux_idx = (flux_idx + 1) % flux_hist.size
        flux_mean = float(np.mean(flux_hist))
        flux_std = float(np.std(flux_hist))

        if preset.onset_mode == "median":
            threshold = float(np.median(flux_hist) * (1.0 + preset.onset_median_beta))
        else:
            threshold = flux_mean + preset.onset_alpha * flux_std
        flux_onset = (flux > threshold) and (flux > flux_mean * 1.2)
        if flux_onset:
            onset_count += 1

        prev_fast = short_energy
        short_energy = short_energy * (1.0 - 0.12) + energy * 0.12

        cooldown_ok = ((t_sec - last_beat_t) * 1000.0) > preset.beat_cooldown_ms
        energy_delta_beat = energy > max(0.04, prev_fast * (preset.beat_k * 0.96))
        flux_gate = flux_onset and (flux > flux_mean * 1.2)
        sub_kick = sub > 0.04 or bass_flux > 0.02
        beat = cooldown_ok and sub_kick and (energy_delta_beat or flux_gate)
        if beat:
            beat_total += 1
            if (not energy_delta_beat) and flux_gate:
                flux_gate_only += 1
            if last_beat_t > -1e8:
                dt = t_sec - last_beat_t
                if 0.25 <= dt <= 1.5:
                    beat_times.append(dt)
            last_beat_t = t_sec

    duration_sec = len(audio) / sample_rate
    bpm = robust_bpm_from_intervals(beat_times)
    cv = float(np.std(np.array(beat_times)) / max(1e-6, np.mean(np.array(beat_times)))) if len(beat_times) >= 4 else 1.0
    beats_per_min = beat_total / max(1e-6, duration_sec / 60.0)
    onset_rate_hz = onset_count / max(1e-6, duration_sec)
    flux_only_ratio = flux_gate_only / max(1, beat_total)

    stability = max(0.0, 1.0 - cv / 0.25)
    density_penalty = abs(beats_per_min - max(1.0, bpm)) / max(1.0, bpm if bpm > 0 else beats_per_min + 1.0)
    score = stability * 0.70 + max(0.0, 1.0 - density_penalty) * 0.20 + max(0.0, 1.0 - onset_rate_hz / 7.0) * 0.10
    return {
        "duration_sec": duration_sec,
        "beat_count": beat_total,
        "beats_per_min": beats_per_min,
        "bpm_est": bpm,
        "interval_cv": cv,
        "onset_rate_hz": onset_rate_hz,
        "flux_only_ratio": flux_only_ratio,
        "score": score,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark DJ visualizer presets on local FLAC tracks.")
    parser.add_argument("--tracks-dir", required=True, type=Path)
    parser.add_argument("--ffmpeg-bin", required=True, type=Path)
    parser.add_argument("--out-csv", required=True, type=Path)
    parser.add_argument("--recursive", action="store_true", help="Scan tracks-dir recursively.")
    parser.add_argument("--limit", type=int, default=0, help="Optional max number of tracks to test.")
    parser.add_argument("--random", action="store_true", help="Randomly sample tracks when --limit is used.")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for --random selection.")
    args = parser.parse_args()

    tracks = collect_tracks(args.tracks_dir, recursive=args.recursive, exts=(".flac", ".wav", ".mp3", ".m4a", ".aiff"))
    if not tracks:
        raise SystemExit("No audio files found.")
    if args.limit > 0 and len(tracks) > args.limit:
        if args.random:
            rng = random.Random(args.seed)
            tracks = sorted(rng.sample(tracks, args.limit), key=lambda p: p.name.lower())
        else:
            tracks = tracks[: args.limit]

    rows: list[dict[str, object]] = []
    failed: list[str] = []
    for track in tracks:
        try:
            audio = run_ffmpeg_decode(args.ffmpeg_bin, track)
        except subprocess.CalledProcessError:
            failed.append(track.name)
            continue
        for preset in PRESETS:
            metrics = analyze_track(audio, sample_rate=44100, preset=preset)
            rows.append(
                {
                    "track": track.name,
                    "genre_tag": GENRE_TAGS.get(track.name, "unknown"),
                    "preset": preset.name,
                    **metrics,
                }
            )

    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print(f"wrote {len(rows)} rows -> {args.out_csv}")

    per_track_best: dict[str, tuple[str, float]] = {}
    for row in rows:
        t = str(row["track"])
        p = str(row["preset"])
        s = float(row["score"])
        if t not in per_track_best or s > per_track_best[t][1]:
            per_track_best[t] = (p, s)

    print("\nBest preset per track:")
    for t, (p, s) in sorted(per_track_best.items()):
        print(f"- {t}: {p} (score={s:.3f})")

    preset_wins: dict[str, int] = {}
    for p, _ in per_track_best.values():
        preset_wins[p] = preset_wins.get(p, 0) + 1
    print("\nWins by preset:")
    for p, n in sorted(preset_wins.items(), key=lambda x: (-x[1], x[0])):
        print(f"- {p}: {n}")
    if failed:
        print(f"\nSkipped {len(failed)} unreadable tracks.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

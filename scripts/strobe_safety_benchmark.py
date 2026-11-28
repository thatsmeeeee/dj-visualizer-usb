#!/usr/bin/env python3
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SafetyConfig:
    max_strobe_hz: float = 10.0
    tune_flash_rate: float = 1.0
    tune_safety: float = 1.0
    safe_mode: bool = True
    safe_max_hz: float = 10.0
    strobe_max_continuous_ms: float = 10000.0
    strobe_cooldown_ms: float = 2000.0


class SafetyLimiter:
    def __init__(self, cfg: SafetyConfig):
        self.cfg = cfg
        self.one_sec_times: list[float] = []
        self.burst_times: list[float] = []
        self.burst_until = 0.0
        self.cooldown_until = 0.0
        self.sustained_since = 0.0

    def _safe_hz(self) -> float:
        preset_hz = max(1.0, self.cfg.max_strobe_hz)
        return min(preset_hz, self.cfg.safe_max_hz) if self.cfg.safe_mode else preset_hz

    def _trim(self, now_ms: float) -> None:
        one_sec_min = now_ms - 1000.0
        while self.one_sec_times and self.one_sec_times[0] < one_sec_min:
            self.one_sec_times.pop(0)
        burst_min = now_ms - 700.0
        while self.burst_times and self.burst_times[0] < burst_min:
            self.burst_times.pop(0)

    def allow_flash(self, now_ms: float, allow_burst: bool = False) -> bool:
        if now_ms < self.cooldown_until:
            return False
        self._trim(now_ms)

        safety = max(0.6, min(1.4, self.cfg.tune_safety))
        safety_mul = max(0.35, min(1.2, 1.8 - safety))
        sustained_limit = max(2, int(self._safe_hz() * self.cfg.tune_flash_rate * safety_mul))
        hard_guard_limit = max(14, sustained_limit + 7)
        burst_limit = max(7, int(sustained_limit * 2.1))

        if self.cfg.safe_mode:
            sustained_floor = max(3, int(self._safe_hz() * 0.65))
            if len(self.one_sec_times) >= sustained_floor:
                if self.sustained_since == 0.0:
                    self.sustained_since = now_ms
                if (now_ms - self.sustained_since) > self.cfg.strobe_max_continuous_ms:
                    self.cooldown_until = now_ms + self.cfg.strobe_cooldown_ms
                    self.sustained_since = 0.0
                    return False
            else:
                self.sustained_since = 0.0

        if len(self.one_sec_times) >= hard_guard_limit:
            self.cooldown_until = now_ms + 900.0
            return False

        if allow_burst:
            if self.burst_until < now_ms and len(self.one_sec_times) >= 3:
                self.burst_until = now_ms + 700.0
            if self.burst_until >= now_ms:
                if len(self.burst_times) >= burst_limit:
                    self.cooldown_until = now_ms + 900.0
                    self.burst_until = 0.0
                    return False
                return True

        if len(self.one_sec_times) >= sustained_limit:
            return False
        return True

    def record_flash(self, now_ms: float) -> None:
        self.one_sec_times.append(now_ms)
        self.burst_times.append(now_ms)


def run_scenario(name: str, attempt_hz: float, seconds: float, cfg: SafetyConfig, allow_burst: bool) -> dict[str, float]:
    limiter = SafetyLimiter(cfg)
    dt_ms = 1000.0 / max(1e-6, attempt_hz)
    now = 0.0
    flashes = 0
    cooldown_hits = 0
    max_rate_1s = 0
    continuous_ms = 0.0
    max_continuous_ms = 0.0
    was_flash = False

    while now < seconds * 1000.0:
        ok = limiter.allow_flash(now, allow_burst=allow_burst)
        if ok:
            limiter.record_flash(now)
            flashes += 1
            if was_flash:
                continuous_ms += dt_ms
            else:
                continuous_ms = dt_ms
            max_continuous_ms = max(max_continuous_ms, continuous_ms)
            was_flash = True
        else:
            if now < limiter.cooldown_until:
                cooldown_hits += 1
            was_flash = False
            continuous_ms = 0.0
        limiter._trim(now)
        max_rate_1s = max(max_rate_1s, len(limiter.one_sec_times))
        now += dt_ms

    return {
        "scenario": name,
        "attempt_hz": attempt_hz,
        "allow_burst": int(allow_burst),
        "duration_sec": seconds,
        "flash_count": flashes,
        "actual_hz": flashes / seconds,
        "max_rate_1s": max_rate_1s,
        "max_continuous_sec": max_continuous_ms / 1000.0,
        "cooldown_hits": cooldown_hits,
    }


def main() -> int:
    out_csv = Path("/Users/josefjara/Documents/New project 2/dj-visualizer-usb/scripts/strobe_safety_results.csv")
    cfg = SafetyConfig()
    rows = [
        run_scenario("steady_8hz_sync", attempt_hz=8, seconds=120, cfg=cfg, allow_burst=False),
        run_scenario("steady_12hz_push", attempt_hz=12, seconds=120, cfg=cfg, allow_burst=True),
        run_scenario("aggressive_20hz_abuse", attempt_hz=20, seconds=120, cfg=cfg, allow_burst=True),
        run_scenario("extreme_30hz_abuse", attempt_hz=30, seconds=120, cfg=cfg, allow_burst=True),
    ]

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    print(f"wrote {len(rows)} rows -> {out_csv}")
    for r in rows:
        print(
            f"{r['scenario']}: actual={r['actual_hz']:.2f}Hz, max1s={int(r['max_rate_1s'])}, "
            f"maxContinuous={r['max_continuous_sec']:.2f}s, cooldownHits={int(r['cooldown_hits'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

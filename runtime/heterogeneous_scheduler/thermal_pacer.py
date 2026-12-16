"""
runtime/heterogeneous_scheduler/thermal_pacer.py
================================================
Thermal-Aware Sustained Pacing Monitor (45W Sustained TDP Envelope).
Monitors live per-step latency slope, OS CPU clock frequency scaling, and
RAM pressure, smoothly tuning active batch size and CPU/iGPU offload split
to prevent sudden downclocking cliffs during continuous execution.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time
from typing import Deque, Dict, Optional
import psutil


@dataclass
class ThermalSample:
    timestamp_s: float
    step_latency_ms: float
    cpu_freq_mhz: float
    cpu_freq_ratio: float
    rss_mb: float
    throttling_detected: bool


@dataclass
class PacingAdjustment:
    igpu_share: float
    recommended_batch_scale: float
    micro_cooldown_ms: float
    throttled: bool
    baseline_latency_ms: float
    current_latency_ms: float
    freq_mhz: float


class ThermalAwarePacer:
    """
    Adaptive closed-loop runtime pacer keeping Intel i5-12450H / i5-13420H
    inside its ~45W sustained TDP ceiling during continuous benchmarks.
    """

    def __init__(
        self,
        initial_igpu_share: float = 0.40,
        latency_drift_trigger: float = 1.28,
        freq_drop_trigger: float = 0.85,
        window_size: int = 16,
    ) -> None:
        self.igpu_share = float(initial_igpu_share)
        self.batch_scale = 1.0
        self.micro_cooldown_ms = 0.0
        self.latency_drift_trigger = float(latency_drift_trigger)
        self.freq_drop_trigger = float(freq_drop_trigger)

        self._baseline_lat_ms: Optional[float] = None
        self._baseline_freq_mhz: float = self._read_freq_mhz()
        self._recent_lats: Deque[float] = deque(maxlen=max(4, int(window_size)))
        self._samples: list[ThermalSample] = []
        self._proc = psutil.Process()

    @staticmethod
    def _read_freq_mhz() -> float:
        try:
            f = psutil.cpu_freq()
            if f is not None and f.current > 0:
                return float(f.current)
        except Exception:
            pass
        return 2100.0

    def observe_step(self, latency_ms: float, apply_cooldown: bool = False) -> PacingAdjustment:
        lat = max(1e-4, float(latency_ms))
        self._recent_lats.append(lat)
        if self._baseline_lat_ms is None and len(self._recent_lats) >= 3:
            sorted_init = sorted(self._recent_lats)
            self._baseline_lat_ms = sorted_init[len(sorted_init) // 2]

        base_lat = self._baseline_lat_ms or lat
        moving_avg = sum(self._recent_lats) / float(len(self._recent_lats))
        curr_freq = self._read_freq_mhz()
        if curr_freq > self._baseline_freq_mhz:
            self._baseline_freq_mhz = curr_freq

        freq_ratio = curr_freq / max(1.0, self._baseline_freq_mhz)
        lat_drift = moving_avg / max(1e-4, base_lat)
        throttled = (freq_ratio < self.freq_drop_trigger) or (lat_drift > self.latency_drift_trigger)

        if throttled:
            # Shift fractional work toward Intel UHD EUs / reduce batch intensity slightly
            self.igpu_share = min(0.75, self.igpu_share + 0.05)
            self.batch_scale = max(0.50, self.batch_scale * 0.90)
            self.micro_cooldown_ms = min(2.0, self.micro_cooldown_ms + 0.25)
        else:
            self.batch_scale = min(1.0, self.batch_scale + 0.02)
            self.micro_cooldown_ms = max(0.0, self.micro_cooldown_ms - 0.1)

        rss_mb = float(self._proc.memory_info().rss) / (1024.0 * 1024.0)
        self._samples.append(
            ThermalSample(
                timestamp_s=time.perf_counter(),
                step_latency_ms=lat,
                cpu_freq_mhz=curr_freq,
                cpu_freq_ratio=freq_ratio,
                rss_mb=rss_mb,
                throttling_detected=throttled,
            )
        )

        if apply_cooldown and self.micro_cooldown_ms > 0.0:
            time.sleep(self.micro_cooldown_ms / 1000.0)

        return PacingAdjustment(
            igpu_share=self.igpu_share,
            recommended_batch_scale=self.batch_scale,
            micro_cooldown_ms=self.micro_cooldown_ms,
            throttled=throttled,
            baseline_latency_ms=base_lat,
            current_latency_ms=moving_avg,
            freq_mhz=curr_freq,
        )

    def summary(self) -> Dict[str, float | int | bool]:
        if not self._samples:
            return {
                "steps": 0,
                "throttled_steps": 0,
                "initial_latency_ms": 0.0,
                "final_latency_ms": 0.0,
                "latency_drift_factor": 1.0,
                "min_freq_mhz": self._baseline_freq_mhz,
                "peak_rss_mb": 0.0,
            }
        n = len(self._samples)
        head = self._samples[: max(1, min(10, n // 4))]
        tail = self._samples[-max(1, min(10, n // 4)) :]
        init_lat = sum(s.step_latency_ms for s in head) / len(head)
        fin_lat = sum(s.step_latency_ms for s in tail) / len(tail)
        return {
            "steps": n,
            "throttled_steps": sum(1 for s in self._samples if s.throttling_detected),
            "initial_latency_ms": init_lat,
            "final_latency_ms": fin_lat,
            "latency_drift_factor": fin_lat / max(1e-6, init_lat),
            "min_freq_mhz": min(s.cpu_freq_mhz for s in self._samples),
            "peak_rss_mb": max(s.rss_mb for s in self._samples),
        }

"""
bench/harness.py
================
Layer 0: Controlled measurement harness with warmup, thermal soak, median/p95,
RSS tracking, honest energy source tagging (measured_rapl vs estimated_tdp),
and >3% p95 regression gate.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import psutil


@dataclass
class HarnessStats:
    workload_id: str
    median_ms: float
    p95_ms: float
    min_ms: float
    max_ms: float
    peak_ram_mb: float
    joules_per_task: float
    energy_source: str  # "measured_rapl" | "estimated_tdp"
    samples_ms: List[float]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _read_linux_rapl_uj() -> Optional[int]:
    """Read Intel RAPL package energy counter in microjoules when available (Linux)."""
    rapl_path = Path("/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj")
    if rapl_path.exists():
        try:
            return int(rapl_path.read_text(encoding="utf-8").strip())
        except Exception:
            return None
    return None


class BenchmarkHarness:
    def __init__(
        self,
        warmup_iters: int = 3,
        measure_iters: int = 10,
        thermal_soak_ms: int = 0,
        tdp_watts: float = 45.0,
        max_regression_p95_pct: float = 3.0,
    ):
        self.warmup_iters = int(warmup_iters)
        self.measure_iters = int(measure_iters)
        self.thermal_soak_ms = int(thermal_soak_ms)
        self.tdp_watts = float(tdp_watts)
        self.max_regression_p95_pct = float(max_regression_p95_pct)
        self._proc = psutil.Process(os.getpid())

    def measure(
        self,
        workload_id: str,
        fn: Callable[[], Any],
        iters: Optional[int] = None,
    ) -> Tuple[Any, HarnessStats]:
        n_iters = max(1, int(iters if iters is not None else self.measure_iters))
        last_res = None

        for _ in range(self.warmup_iters):
            last_res = fn()

        if self.thermal_soak_ms > 0:
            t_soak_end = time.perf_counter_ns() + self.thermal_soak_ms * 1_000_000
            while time.perf_counter_ns() < t_soak_end:
                last_res = fn()

        rss_before = self._proc.memory_info().rss
        e_start = _read_linux_rapl_uj()

        samples_ms: List[float] = []
        for _ in range(n_iters):
            t0 = time.perf_counter_ns()
            last_res = fn()
            samples_ms.append((time.perf_counter_ns() - t0) / 1e6)

        e_end = _read_linux_rapl_uj()
        rss_after = self._proc.memory_info().rss
        peak_rss_mb = round(max(rss_before, rss_after) / (1024.0 * 1024.0), 2)

        med_ms = float(np.median(samples_ms))
        p95_ms = float(np.percentile(samples_ms, 95))

        if e_start is not None and e_end is not None and e_end >= e_start:
            joules = round(((e_end - e_start) / 1e6) / float(n_iters), 6)
            energy_src = "measured_rapl"
        else:
            # Explicit TDP power model estimate (software proxy on Windows without MSR ring-0 driver)
            joules = round(self.tdp_watts * (med_ms / 1000.0), 6)
            energy_src = "estimated_tdp"

        stats = HarnessStats(
            workload_id=workload_id,
            median_ms=round(med_ms, 4),
            p95_ms=round(p95_ms, 4),
            min_ms=round(float(np.min(samples_ms)), 4),
            max_ms=round(float(np.max(samples_ms)), 4),
            peak_ram_mb=peak_rss_mb,
            joules_per_task=joules,
            energy_source=energy_src,
            samples_ms=[round(x, 4) for x in samples_ms],
        )
        return last_res, stats

    def check_regression(self, baseline_path: Path, current: Dict[str, HarnessStats]) -> List[str]:
        """Return violation messages for any workload whose p95 regressed beyond threshold."""
        if not baseline_path.exists():
            return []
        prev = json.loads(baseline_path.read_text(encoding="utf-8"))
        prev_workloads = prev.get("workloads", {})
        violations: List[str] = []
        for wid, cur in current.items():
            if wid not in prev_workloads:
                continue
            prev_p95 = float(prev_workloads[wid].get("p95_ms", 0.0))
            if prev_p95 <= 0.0:
                continue
            pct_change = ((cur.p95_ms - prev_p95) / prev_p95) * 100.0
            if pct_change > self.max_regression_p95_pct:
                violations.append(
                    f"{wid}: p95 regressed +{pct_change:.2f}% ({prev_p95:.3f}ms -> {cur.p95_ms:.3f}ms > {self.max_regression_p95_pct}%)"
                )
        return violations

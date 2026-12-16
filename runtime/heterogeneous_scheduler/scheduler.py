"""
runtime/heterogeneous_scheduler/scheduler.py
============================================
Topology-Aware Heterogeneous Work-Stealing Scheduler (P-Cores + E-Cores + Intel UHD iGPU).
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
import time
from typing import Any, Callable, Dict, Optional, Tuple
import numpy as np

from core.bandwidth_collapse.quantizer import alloc_aligned_array
from .igpu_opencl_pool import ZeroCopyOpenCLPool
from .thermal_pacer import ThermalAwarePacer
from .topology import HybridTopologyManager


@dataclass
class HeterogeneousDispatchReport:
    device_path: str  # "P_CORE_CPU" | "IGPU_ZERO_COPY" | "HYBRID_PCORE_IGPU"
    m_rows: int
    k_cols: int
    n_cols: int
    cpu_rows: int
    igpu_rows: int
    elapsed_ms: float
    gflops: float
    max_abs_err: float
    zero_copy_igpu_used: bool
    throttling_observed: bool


class HeterogeneousScheduler:
    """
    Hybrid execution router for Intel Core i5-12450H / i5-13420H + Intel UHD 48 EUs:
      - P-cores: latency-critical SIMD/AVX2/BLAS compute
      - E-cores: background compression/hashing/prefetch pipelines
      - Intel UHD iGPU: regular parallel dense GEMM above break-even FLOP threshold
        via shared zero-copy host-mapped OpenCL buffers
      - Thermal pacer: adapts CPU/iGPU ratio dynamically to stay inside 45W TDP ceiling
    """

    def __init__(self, break_even_flops: int = 8_000_000) -> None:
        self.topology_mgr = HybridTopologyManager()
        self.topology_mgr.disable_ecoqos_throttling()
        self.opencl_pool = ZeroCopyOpenCLPool()
        self.pacer = ThermalAwarePacer()
        self.break_even_flops = int(break_even_flops)
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)

    def execute_gemm(
        self,
        A: np.ndarray,
        B: np.ndarray,
        mode: str = "AUTO",
        verify_against_blas: bool = False,
    ) -> Tuple[np.ndarray, HeterogeneousDispatchReport]:
        """
        Execute C = A @ B across optimal local silicon path.
        mode: 'AUTO' | 'CPU_ONLY' | 'IGPU_ONLY' | 'HYBRID'
        """
        t0 = time.perf_counter_ns()
        A_f32 = np.asarray(A, dtype=np.float32)
        B_f32 = np.asarray(B, dtype=np.float32)
        M, K = A_f32.shape
        K2, N = B_f32.shape
        if K != K2:
            raise ValueError(f"Dimension mismatch: A({M},{K}) vs B({K2},{N})")

        total_flops = int(2 * M * K * N)
        use_igpu = self.opencl_pool.available and M >= 64 and N >= 64 and K >= 64

        chosen = mode
        if chosen == "AUTO":
            if not use_igpu or N == 1 or total_flops < self.break_even_flops:
                chosen = "CPU_ONLY"
            elif M >= 512 and total_flops >= self.break_even_flops * 4:
                chosen = "HYBRID"
            else:
                chosen = "CPU_ONLY"

        if chosen == "CPU_ONLY" or not use_igpu:
            self.topology_mgr.pin_current_thread("P_CORE")
            C = A_f32 @ B_f32
            elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
            adj = self.pacer.observe_step(elapsed_ms)
            return C, HeterogeneousDispatchReport(
                device_path="P_CORE_CPU",
                m_rows=M,
                k_cols=K,
                n_cols=N,
                cpu_rows=M,
                igpu_rows=0,
                elapsed_ms=elapsed_ms,
                gflops=(float(total_flops) * 1e-6) / max(1e-6, elapsed_ms),
                max_abs_err=0.0,
                zero_copy_igpu_used=False,
                throttling_observed=adj.throttled,
            )

        if chosen == "IGPU_ONLY":
            C, ocl_m = self.opencl_pool.execute_gemm_zero_copy(A_f32, B_f32)
            elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
            adj = self.pacer.observe_step(elapsed_ms)
            err = 0.0
            if verify_against_blas:
                err = float(np.max(np.abs(C - (A_f32 @ B_f32))))
            return C, HeterogeneousDispatchReport(
                device_path="IGPU_ZERO_COPY",
                m_rows=M,
                k_cols=K,
                n_cols=N,
                cpu_rows=0,
                igpu_rows=M,
                elapsed_ms=elapsed_ms,
                gflops=(float(total_flops) * 1e-6) / max(1e-6, elapsed_ms),
                max_abs_err=err,
                zero_copy_igpu_used=ocl_m.zero_copy_mapped,
                throttling_observed=adj.throttled,
            )

        # HYBRID concurrent execution: partition M rows according to thermal-aware share
        igpu_rows = max(16, min(M - 16, int(round(M * self.pacer.igpu_share))))
        cpu_rows = M - igpu_rows
        C_out = alloc_aligned_array((M, N), dtype=np.float32, alignment=64)

        def run_cpu_part() -> None:
            self.topology_mgr.pin_current_thread("P_CORE")
            C_out[:cpu_rows, :] = A_f32[:cpu_rows, :] @ B_f32

        def run_igpu_part() -> bool:
            res_slice, ocl_m = self.opencl_pool.execute_gemm_zero_copy(A_f32[cpu_rows:, :], B_f32)
            C_out[cpu_rows:, :] = res_slice
            return ocl_m.zero_copy_mapped

        f_cpu = self._executor.submit(run_cpu_part)
        f_igpu = self._executor.submit(run_igpu_part)
        f_cpu.result()
        zc_used = f_igpu.result()

        elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
        adj = self.pacer.observe_step(elapsed_ms)

        err = 0.0
        if verify_against_blas:
            err = float(np.max(np.abs(C_out - (A_f32 @ B_f32))))

        return C_out, HeterogeneousDispatchReport(
            device_path="HYBRID_PCORE_IGPU",
            m_rows=M,
            k_cols=K,
            n_cols=N,
            cpu_rows=cpu_rows,
            igpu_rows=igpu_rows,
            elapsed_ms=elapsed_ms,
            gflops=(float(total_flops) * 1e-6) / max(1e-6, elapsed_ms),
            max_abs_err=err,
            zero_copy_igpu_used=zc_used,
            throttling_observed=adj.throttled,
        )

    def run_background_on_ecores(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> concurrent.futures.Future:
        """Execute compression/hashing/prefetch work pinned onto E-cores."""
        def _wrapped() -> Any:
            self.topology_mgr.pin_current_thread("E_CORE")
            return fn(*args, **kwargs)

        return self._executor.submit(_wrapped)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True)

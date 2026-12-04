"""
bench/roofline.py
=================
Layer 0: Empirical hardware probe + C99 AVX2 STREAM bandwidth & FP32/FP64 compute peak
measurement + operational intensity classifier (memory_bound vs compute_bound).
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class RooflineProfile:
    host_os: str
    cpu_brand: str
    physical_cores: int
    logical_threads: int
    ram_total_gb: float
    igpu_name: Optional[str]
    igpu_eus: int
    igpu_usm_mb: int
    stream_copy_gb_s: float
    stream_triad_gb_s: float
    fp32_peak_gflops: float
    fp64_peak_gflops: float
    ridge_point_fp32_flops_per_byte: float
    ridge_point_fp64_flops_per_byte: float

    def classify_workload(self, flops: float, bytes_moved: float, precision: str = "fp32") -> str:
        ai = float(flops) / max(float(bytes_moved), 1.0)
        ridge = (
            self.ridge_point_fp64_flops_per_byte
            if precision.lower() == "fp64"
            else self.ridge_point_fp32_flops_per_byte
        )
        return "memory_bound" if ai < ridge else "compute_bound"

    def arithmetic_intensity(self, flops: float, bytes_moved: float) -> float:
        return round(float(flops) / max(float(bytes_moved), 1.0), 4)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _get_live_cpu_brand() -> str:
    if sys.platform.startswith("win"):
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def _probe_igpu() -> tuple[Optional[str], int, int]:
    try:
        import pyopencl as cl  # type: ignore

        for plat in cl.get_platforms():
            devs = plat.get_devices(device_type=cl.device_type.GPU)
            if devs:
                d = devs[0]
                return d.name.strip(), int(d.max_compute_units), int(d.global_mem_size // (1024 * 1024))
    except Exception:
        pass
    return None, 0, 0


def _compile_stream_helper(cache_dir: Path) -> Optional[ctypes.CDLL]:
    embedded = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    if embedded.exists() and str(embedded) not in os.environ.get("PATH", ""):
        os.environ["PATH"] = str(embedded) + os.pathsep + os.environ.get("PATH", "")

    cache_dir.mkdir(parents=True, exist_ok=True)
    c_src = cache_dir / "leo_stream_probe.c"
    ext = ".dll" if sys.platform.startswith("win") else ".so"
    lib_path = cache_dir / f"leo_stream_probe{ext}"
    src_code = """
#include <stdint.h>
#ifdef _WIN32
#define SP_API __declspec(dllexport)
#else
#define SP_API
#endif
SP_API void stream_copy_f64(const double* a, double* c, uint64_t n) {
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int64_t i = 0; i < (int64_t)n; ++i) {
        c[i] = a[i];
    }
}
SP_API void stream_triad_f64(const double* b, const double* c, double* a, double s, uint64_t n) {
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int64_t i = 0; i < (int64_t)n; ++i) {
        a[i] = b[i] + s * c[i];
    }
}
"""
    if not lib_path.exists():
        if not shutil.which("gcc"):
            return None
        c_src.write_text(src_code, encoding="utf-8")
        for cmd in (
            ["gcc", "-O3", "-mavx2", "-mfma", "-fopenmp", "-shared", "-fPIC", str(c_src), "-o", str(lib_path)],
            ["gcc", "-O3", "-mavx2", "-mfma", "-shared", "-fPIC", str(c_src), "-o", str(lib_path)],
        ):
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0 and lib_path.exists():
                break
    if not lib_path.exists():
        return None
    lib = ctypes.CDLL(str(lib_path))
    lib.stream_copy_f64.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64]
    lib.stream_triad_f64.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double, ctypes.c_uint64]
    return lib


def measure_roofline(stream_mb: int = 32) -> RooflineProfile:
    """Measure empirical STREAM bandwidth (GB/s) and GEMM FP32/FP64 peak (GFLOP/s)."""
    import psutil

    n_elems = max(1_048_576, (int(stream_mb) * 1024 * 1024) // 8)
    a = np.ones(n_elems, dtype=np.float64)
    b = np.full(n_elems, 1.5, dtype=np.float64)
    c = np.full(n_elems, 2.0, dtype=np.float64)

    cache_dir = Path.home() / ".cache" / "leo_perf"
    slib = _compile_stream_helper(cache_dir)
    copy_times = []
    triad_times = []
    if slib is not None:
        slib.stream_copy_f64(a.ctypes.data, c.ctypes.data, n_elems)
        slib.stream_triad_f64(b.ctypes.data, c.ctypes.data, a.ctypes.data, ctypes.c_double(0.5), n_elems)
        for _ in range(5):
            t0 = time.perf_counter_ns()
            slib.stream_copy_f64(a.ctypes.data, c.ctypes.data, n_elems)
            copy_times.append((time.perf_counter_ns() - t0) / 1e9)
        for _ in range(5):
            t0 = time.perf_counter_ns()
            slib.stream_triad_f64(b.ctypes.data, c.ctypes.data, a.ctypes.data, ctypes.c_double(0.5), n_elems)
            triad_times.append((time.perf_counter_ns() - t0) / 1e9)
    else:
        for _ in range(5):
            t0 = time.perf_counter_ns()
            np.copyto(c, a)
            copy_times.append((time.perf_counter_ns() - t0) / 1e9)
        for _ in range(5):
            t0 = time.perf_counter_ns()
            np.add(b, 0.5 * c, out=a)
            triad_times.append((time.perf_counter_ns() - t0) / 1e9)

    copy_bytes = 2.0 * n_elems * 8.0
    triad_bytes = 3.0 * n_elems * 8.0
    stream_copy_gb_s = round((copy_bytes / 1e9) / max(min(copy_times), 1e-9), 2)
    stream_triad_gb_s = round((triad_bytes / 1e9) / max(min(triad_times), 1e-9), 2)

    # Measure empirical FP32 & FP64 GEMM peaks on 1024x1024
    n_gemm = 1024
    rng = np.random.default_rng(0)
    a32 = rng.standard_normal((n_gemm, n_gemm)).astype(np.float32)
    b32 = rng.standard_normal((n_gemm, n_gemm)).astype(np.float32)
    _ = a32 @ b32
    t32 = []
    for _ in range(5):
        t0 = time.perf_counter_ns()
        _ = a32 @ b32
        t32.append((time.perf_counter_ns() - t0) / 1e9)
    flops_gemm = 2.0 * (n_gemm ** 3)
    fp32_gflops = round((flops_gemm / 1e9) / max(min(t32), 1e-9), 2)

    a64 = a32.astype(np.float64)
    b64 = b32.astype(np.float64)
    _ = a64 @ b64
    t64 = []
    for _ in range(5):
        t0 = time.perf_counter_ns()
        _ = a64 @ b64
        t64.append((time.perf_counter_ns() - t0) / 1e9)
    fp64_gflops = round((flops_gemm / 1e9) / max(min(t64), 1e-9), 2)

    bw_ref = max(stream_triad_gb_s, 1.0)
    igpu_name, igpu_eus, igpu_usm_mb = _probe_igpu()
    vm = psutil.virtual_memory()
    return RooflineProfile(
        host_os=f"{platform.system()} {platform.release()}",
        cpu_brand=_get_live_cpu_brand(),
        physical_cores=int(psutil.cpu_count(logical=False) or os.cpu_count() or 1),
        logical_threads=int(psutil.cpu_count(logical=True) or os.cpu_count() or 1),
        ram_total_gb=round(vm.total / (1024.0 ** 3), 2),
        igpu_name=igpu_name,
        igpu_eus=igpu_eus,
        igpu_usm_mb=igpu_usm_mb,
        stream_copy_gb_s=stream_copy_gb_s,
        stream_triad_gb_s=stream_triad_gb_s,
        fp32_peak_gflops=fp32_gflops,
        fp64_peak_gflops=fp64_gflops,
        ridge_point_fp32_flops_per_byte=round(fp32_gflops / bw_ref, 2),
        ridge_point_fp64_flops_per_byte=round(fp64_gflops / bw_ref, 2),
    )

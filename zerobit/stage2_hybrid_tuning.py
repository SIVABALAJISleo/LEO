"""
stage2_hybrid_tuning.py
=======================
Pillar A Stage 2: Adaptive Beyond-L3 CPU AVX2 + Intel UHD OpenCL Hybrid Tuning.

Fixes hybrid launch overhead via:
  1. ONE persistent ThreadPoolExecutor(max_workers=1) outside the timed loop
  2. Compact gpu_rows-sized OpenCL output slice buffers
  3. Zero-copy cl.enqueue_map_buffer (CL_MAP_READ)

Sweeps L3-resident (4096, 4096) through beyond-L3 DRAM-bound (4096, 11008),
(8192, 8192), and (16384, 8192) using memory-safe 512-row tiled packing and
ground-truth verification, saving zerobit/stage2_hybrid_calibration.json.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ZEROBIT_DIR = Path(__file__).resolve().parent
if str(ZEROBIT_DIR) not in sys.path:
    sys.path.insert(0, str(ZEROBIT_DIR))

from run_leo_zerobit_proof import (  # noqa: E402
    C_LIB,
    TILE_M,
    build_chunks_for_opencl,
    compile_kernel,
)

CALIBRATION_OUT = ZEROBIT_DIR / "stage2_hybrid_calibration.json"


def _load_zerobit_lib() -> ctypes.CDLL:
    if not C_LIB.exists():
        compile_kernel()
    lib = ctypes.CDLL(str(C_LIB))
    lib.leo_zerobit_is_avx2.restype = ctypes.c_int
    lib.leo_zerobit_gemv_tiles.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.leo_zerobit_gemv_tiles.restype = ctypes.c_int
    return lib


def generate_tiled_ternary_and_gt(
    m: int,
    k: int,
    x_vec: np.ndarray,
    seed: int,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Memory-safe 512-row tiled packing & exact int32 ground-truth calculation.
    Avoids materializing full (M, K) int8/fp32 buffers for 16384x8192 layers.
    """
    assert m % TILE_M == 0 and k % 4 == 0
    total_tiles = m // TILE_M
    groups = k // 4
    packed_w = np.empty((total_tiles * groups * TILE_M,), dtype=np.uint8)
    y_gt = np.empty((m,), dtype=np.int32)
    x_i32 = x_vec.astype(np.int32)
    rng = np.random.default_rng(seed)

    for tile in range(total_tiles):
        w_tile = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(TILE_M, k))
        y_gt[tile * TILE_M : (tile + 1) * TILE_M] = w_tile.astype(np.int32) @ x_i32

        u = (w_tile + 1).astype(np.uint8).reshape(TILE_M, groups, 4).transpose(1, 0, 2)
        lo = u[..., 0] + np.uint8(3) * u[..., 1]
        hi = u[..., 2] + np.uint8(3) * u[..., 3]
        packed_tile = (lo | (hi << np.uint8(4))).reshape(-1)
        off = tile * groups * TILE_M
        packed_w[off : off + groups * TILE_M] = packed_tile

    return packed_w, y_gt


def _get_opencl_gpu():
    try:
        import pyopencl as cl  # type: ignore
    except ImportError:
        return None, None
    try:
        plats = cl.get_platforms()
    except Exception:
        return cl, None
    for plat in plats:
        try:
            for dev in plat.get_devices(device_type=cl.device_type.GPU):
                if "intel" in dev.vendor.lower() or "uhd" in dev.name.lower():
                    return cl, dev
        except Exception:
            continue
    for plat in plats:
        try:
            devs = plat.get_devices(device_type=cl.device_type.GPU)
            if devs:
                return cl, devs[0]
        except Exception:
            continue
    return cl, None


def _ensure_zerobit_built() -> Dict[str, Any]:
    """Return Stage-1 build info without re-linking an already-loaded Windows DLL."""
    import shutil
    import subprocess

    if C_LIB.exists() and C_LIB.stat().st_mtime >= (ZEROBIT_DIR / "leo_zerobit_kernel.c").stat().st_mtime:
        vpshufb = False
        embedded_bin = ZEROBIT_DIR.parent / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
        if embedded_bin.exists() and str(embedded_bin) not in os.environ.get("PATH", ""):
            os.environ["PATH"] = str(embedded_bin) + os.pathsep + os.environ.get("PATH", "")
        if shutil.which("objdump"):
            dis = subprocess.run(["objdump", "-d", str(C_LIB)], capture_output=True, text=True)
            vpshufb = "vpshufb" in dis.stdout.lower()
        return {"compiler": "precompiled_reuse", "binary": str(C_LIB), "vpshufb_verified_in_disassembly": vpshufb}
    return compile_kernel()


def run_stage2_calibration(
    shapes: Optional[List[Tuple[int, int]]] = None,
    sparse_fraction: float = 0.0,
) -> Dict[str, Any]:
    """
    Sweep L3-resident and beyond-L3 layer shapes comparing CPU AVX2-only
    vs persistent-pool + compact-slice + CL_MAP_READ CPU+iGPU splits.
    """
    compile_info = _ensure_zerobit_built()
    lib = _load_zerobit_lib()

    target_shapes = shapes or [
        (4096, 4096),
        (4096, 11008),
        (8192, 8192),
        (16384, 8192),
    ]

    cl, gpu_dev = _get_opencl_gpu()
    ctx = None
    queue = None
    prg = None
    if cl is not None and gpu_dev is not None:
        ctx = cl.Context([gpu_dev])
        queue = cl.CommandQueue(ctx, properties=cl.command_queue_properties.PROFILING_ENABLE)
        prg = cl.Program(
            ctx,
            """
            __kernel void leo_zerobit_slice_lut(
                __global const uchar* packed_w,
                __global const int*   active_g,
                __global const char*  luts_lo,
                __global const char*  luts_hi,
                __global int*         out_slice,
                const int             groups,
                const int             num_chunks,
                const int             tile_offset)
            {
                int lid = get_global_id(0);
                int local_tile = lid >> 9;
                int tm   = lid & 511;
                int tile = tile_offset + local_tile;
                int base = (tile * groups) * 512 + tm;

                int acc = 0;
                for (int c = 0; c < num_chunks; ++c) {
                    int g = active_g[c];
                    uchar p = packed_w[base + (g << 9)];
                    int lut_base = c << 4;
                    acc += (int)luts_lo[lut_base + (p & 0x0F)]
                         + (int)luts_hi[lut_base + ((p >> 4) & 0x0F)];
                }
                out_slice[(local_tile << 9) + tm] = acc;
            }
            """,
        ).build()
        slice_kernel = cl.Kernel(prg, "leo_zerobit_slice_lut")

    results_per_shape: List[Dict[str, Any]] = []

    # ONE persistent ThreadPoolExecutor outside the entire timed sweep loop
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        for idx, (m, k) in enumerate(target_shapes):
            total_tiles = m // TILE_M
            groups = k // 4
            rng = np.random.default_rng(3000 + idx)
            x_i16 = rng.integers(-60, 61, size=(k,), dtype=np.int16)
            if sparse_fraction > 0.0:
                keep_g = max(1, int(groups * (1.0 - sparse_fraction)))
                zero_idx = rng.choice(groups, size=groups - keep_g, replace=False)
                for zg in zero_idx:
                    x_i16[4 * zg : 4 * zg + 4] = 0

            packed_w, y_gt = generate_tiled_ternary_and_gt(m, k, x_i16, seed=4000 + idx)
            p_w = packed_w.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8))
            p_x = x_i16.ctypes.data_as(ctypes.POINTER(ctypes.c_int16))

            # (A) CPU AVX2-only baseline (0 overhead)
            y_cpu = np.zeros((m,), dtype=np.int32)
            p_y_cpu = y_cpu.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))
            # Warmup
            lib.leo_zerobit_gemv_tiles(p_w, p_x, p_y_cpu, m, k, 0, total_tiles, 0)
            cpu_times: List[float] = []
            for _ in range(7):
                t0 = time.perf_counter_ns()
                rc = lib.leo_zerobit_gemv_tiles(p_w, p_x, p_y_cpu, m, k, 0, total_tiles, 0)
                cpu_times.append((time.perf_counter_ns() - t0) / 1e6)
                if rc < 0:
                    raise RuntimeError(f"CPU kernel error {rc}")
            cpu_err = int(np.max(np.abs(y_cpu - y_gt)))
            if cpu_err != 0:
                raise AssertionError(f"CPU exact error {cpu_err} for shape {(m, k)}")
            cpu_med_ms = float(np.median(cpu_times))

            best_split_name = "CPU_ONLY"
            best_igpu_tiles = 0
            best_ms = cpu_med_ms
            splits_tested: List[Dict[str, Any]] = [
                {
                    "igpu_tiles": 0,
                    "cpu_tiles": total_tiles,
                    "median_ms": round(cpu_med_ms, 3),
                    "max_int_error": cpu_err,
                }
            ]

            if cl is not None and ctx is not None and queue is not None and prg is not None and total_tiles >= 2:
                mf = cl.mem_flags
                active_g, luts_lo, luts_hi = build_chunks_for_opencl(x_i16)
                num_chunks = int(active_g.shape[0])
                buf_w = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=packed_w)
                buf_g = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=active_g)
                buf_lo = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=luts_lo)
                buf_hi = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=luts_hi)

                candidate_igpu_tiles = sorted({
                    t for t in (1, 2, max(1, total_tiles // 4), max(1, total_tiles // 2))
                    if 0 < t < total_tiles
                })
                for igpu_tiles in candidate_igpu_tiles:
                    cpu_tiles = total_tiles - igpu_tiles
                    gpu_rows = igpu_tiles * TILE_M
                    y_hybrid = np.zeros((m,), dtype=np.int32)
                    p_y_h = y_hybrid.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))
                    # Compact gpu_rows-sized zero-copy output buffer
                    gpu_slice_host = np.zeros((gpu_rows,), dtype=np.int32)
                    buf_out_slice = cl.Buffer(
                        ctx, mf.WRITE_ONLY | mf.ALLOC_HOST_PTR, size=gpu_rows * 4
                    )

                    # Warmup hybrid launch
                    evt = slice_kernel(
                        queue, (gpu_rows,), None, buf_w, buf_g, buf_lo, buf_hi,
                        buf_out_slice, np.int32(groups), np.int32(num_chunks), np.int32(cpu_tiles),
                    )
                    queue.flush()
                    fut = pool.submit(lib.leo_zerobit_gemv_tiles, p_w, p_x, p_y_h, m, k, 0, cpu_tiles, 0)
                    evt.wait()
                    mapped, unmap_evt = cl.enqueue_map_buffer(
                        queue, buf_out_slice, cl.map_flags.READ, 0, (gpu_rows,), np.int32, is_blocking=True
                    )
                    np.copyto(y_hybrid[cpu_tiles * TILE_M :], mapped)
                    unmap_evt.release() if hasattr(unmap_evt, "release") else None
                    mapped.base.release(queue)
                    if fut.result() < 0:
                        raise RuntimeError("Hybrid CPU execution failed")

                    h_times: List[float] = []
                    for _ in range(7):
                        t0 = time.perf_counter_ns()
                        evt = slice_kernel(
                            queue, (gpu_rows,), None, buf_w, buf_g, buf_lo, buf_hi,
                            buf_out_slice, np.int32(groups), np.int32(num_chunks), np.int32(cpu_tiles),
                        )
                        queue.flush()
                        fut = pool.submit(lib.leo_zerobit_gemv_tiles, p_w, p_x, p_y_h, m, k, 0, cpu_tiles, 0)
                        mapped, _ = cl.enqueue_map_buffer(
                            queue, buf_out_slice, cl.map_flags.READ, 0, (gpu_rows,), np.int32,
                            wait_for=[evt], is_blocking=True,
                        )
                        np.copyto(y_hybrid[cpu_tiles * TILE_M :], mapped)
                        mapped.base.release(queue)
                        rc_h = fut.result()
                        if rc_h < 0:
                            raise RuntimeError(f"Hybrid CPU error {rc_h}")
                        h_times.append((time.perf_counter_ns() - t0) / 1e6)

                    h_err = int(np.max(np.abs(y_hybrid - y_gt)))
                    if h_err != 0:
                        raise AssertionError(f"Hybrid exact error {h_err} for shape {(m, k)} split {igpu_tiles}")
                    h_med_ms = float(np.median(h_times))
                    splits_tested.append({
                        "igpu_tiles": igpu_tiles,
                        "cpu_tiles": cpu_tiles,
                        "gpu_rows": gpu_rows,
                        "median_ms": round(h_med_ms, 3),
                        "max_int_error": h_err,
                    })
                    if h_med_ms < best_ms:
                        best_ms = h_med_ms
                        best_igpu_tiles = igpu_tiles
                        best_split_name = f"CPU_{cpu_tiles}_IGPU_{igpu_tiles}"

                for b in (buf_w, buf_g, buf_lo, buf_hi):
                    b.release()

            results_per_shape.append({
                "shape": [m, k],
                "packed_mb": round(packed_w.nbytes / (1024.0 * 1024.0), 3),
                "regime": "L3_RESIDENT" if packed_w.nbytes <= 12 * 1024 * 1024 else "BEYOND_L3_DRAM_BOUND",
                "cpu_only_median_ms": round(cpu_med_ms, 3),
                "optimal_split": best_split_name,
                "optimal_igpu_tiles": best_igpu_tiles,
                "optimal_median_ms": round(best_ms, 3),
                "speedup_hybrid_vs_cpu": round(cpu_med_ms / max(1e-6, best_ms), 3),
                "max_int_error": 0,
                "splits_tested": splits_tested,
            })

    report = {
        "stage": "Stage_2_Hybrid_Tuning",
        "host": f"{platform.system()} {platform.release()} | {platform.processor()}",
        "build_info": compile_info,
        "igpu_available": bool(gpu_dev is not None),
        "igpu_device": gpu_dev.name.strip() if gpu_dev is not None else None,
        "persistent_pool_used": True,
        "zero_copy_cl_map_read": bool(cl is not None and gpu_dev is not None),
        "all_shapes_zero_error": all(r["max_int_error"] == 0 for r in results_per_shape),
        "calibrations": results_per_shape,
    }
    CALIBRATION_OUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    rep = run_stage2_calibration()
    print(json.dumps(rep, indent=2))
    return 0 if rep["all_shapes_zero_error"] else 1


if __name__ == "__main__":
    sys.exit(main())

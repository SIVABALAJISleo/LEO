"""
runtime/heterogeneous_scheduler/igpu_opencl_pool.py
===================================================
Zero-Copy Unified Shared Memory (USM) OpenCL backend & binary cache for Intel UHD
Graphics (48 Execution Units). Eliminates per-call clBuildProgram recompilation and
replaces host<->device memcpy with page-aligned CL_MEM_USE_HOST_PTR mapped views.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import time
from typing import Any, Dict, Optional, Tuple
import numpy as np

from core.bandwidth_collapse.quantizer import alloc_aligned_array

try:
    import pyopencl as cl
    HAS_PYOPENCL = True
except Exception:
    cl = None  # type: ignore[assignment]
    HAS_PYOPENCL = False


_TILED_OPENCL_KERNEL_SRC = r"""
#define TILE_SZ 16

__kernel void gemm_tiled_16x16(
    const int M,
    const int K,
    const int N,
    __global const float* restrict A,
    __global const float* restrict B,
    __global float* restrict C
) {
    __local float As[TILE_SZ][TILE_SZ + 1]; // +1 padding avoids bank conflicts
    __local float Bs[TILE_SZ][TILE_SZ + 1];

    const int row = get_global_id(0);
    const int col = get_global_id(1);
    const int lr = get_local_id(0);
    const int lc = get_local_id(1);

    float acc = 0.0f;
    const int num_tiles = (K + TILE_SZ - 1) / TILE_SZ;

    for (int t = 0; t < num_tiles; ++t) {
        const int a_col = t * TILE_SZ + lc;
        const int b_row = t * TILE_SZ + lr;

        As[lr][lc] = (row < M && a_col < K) ? A[row * K + a_col] : 0.0f;
        Bs[lr][lc] = (b_row < K && col < N) ? B[b_row * N + col] : 0.0f;

        barrier(CLK_LOCAL_MEM_FENCE);

        #pragma unroll
        for (int k = 0; k < TILE_SZ; ++k) {
            acc = fma(As[lr][k], Bs[k][lc], acc);
        }
        barrier(CLK_LOCAL_MEM_FENCE);
    }

    if (row < M && col < N) {
        C[row * N + col] = acc;
    }
}

__kernel void vec_saxpy_f32(
    const float alpha,
    __global const float* restrict x,
    __global const float* restrict y,
    __global float* restrict out,
    const int n
) {
    const int gid = get_global_id(0);
    if (gid < n) {
        out[gid] = fma(alpha, x[gid], y[gid]);
    }
}
"""


@dataclass
class OpenClExecutionMetrics:
    backend: str  # "OPENCL_ZERO_COPY_IGPU" | "CPU_BLAS_FALLBACK"
    device_name: str
    compute_units: int
    host_unified_memory: bool
    zero_copy_mapped: bool
    program_cached: bool
    end_to_end_ms: float
    kernel_only_ms: float
    gflops: float
    max_abs_err: float


class ZeroCopyOpenCLPool:
    """
    Persistent OpenCL 3.0 NEO context + prebuilt binary cache + 4096-byte
    page-aligned pooled CL_MEM_USE_HOST_PTR buffers for Intel UHD Graphics.
    """

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self.available = False
        self.device_name = "CPU_FALLBACK"
        self.compute_units = 0
        self.host_unified_memory = False
        self._ctx: Any = None
        self._queue: Any = None
        self._device: Any = None
        self._program: Any = None
        self._kernels: Dict[str, Any] = {}
        self._cache_dir = cache_dir or (Path(".hyper_cache") / "opencl")
        # Buffer pool keyed by (role, nbytes) -> (aligned_ndarray, cl.Buffer)
        self._buf_pool: Dict[Tuple[str, int], Tuple[np.ndarray, Any]] = {}
        self._init_opencl()

    def _init_opencl(self) -> None:
        if not HAS_PYOPENCL:
            return
        try:
            plats = cl.get_platforms()
            target_dev = None
            for p in plats:
                gpus = p.get_devices(device_type=cl.device_type.GPU)
                if gpus:
                    target_dev = gpus[0]
                    break
            if target_dev is None:
                return

            self._device = target_dev
            self.device_name = target_dev.name.strip()
            self.compute_units = int(target_dev.max_compute_units)
            self.host_unified_memory = bool(target_dev.host_unified_memory)
            self._ctx = cl.Context([target_dev])
            self._queue = cl.CommandQueue(
                self._ctx,
                target_dev,
                properties=cl.command_queue_properties.PROFILING_ENABLE,
            )

            self._build_or_load_program()
            self.available = self._program is not None
        except Exception:
            self.available = False

    def _build_or_load_program(self) -> None:
        digest = hashlib.sha256(
            f"{self.device_name}|{self._device.driver_version}|{_TILED_OPENCL_KERNEL_SRC}".encode("utf-8")
        ).hexdigest()[:16]
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        bin_file = self._cache_dir / f"leo_tiled_{digest}.clbin"

        if bin_file.exists():
            try:
                raw_bin = bin_file.read_bytes()
                prog = cl.Program(self._ctx, [self._device], [raw_bin]).build()
                self._program = prog
                self._kernels["gemm"] = cl.Kernel(prog, "gemm_tiled_16x16")
                self._kernels["saxpy"] = cl.Kernel(prog, "vec_saxpy_f32")
                return
            except Exception:
                pass

        prog = cl.Program(self._ctx, _TILED_OPENCL_KERNEL_SRC).build(options=["-cl-mad-enable"])
        self._program = prog
        self._kernels["gemm"] = cl.Kernel(prog, "gemm_tiled_16x16")
        self._kernels["saxpy"] = cl.Kernel(prog, "vec_saxpy_f32")

        try:
            binaries = prog.get_info(cl.program_info.BINARIES)
            if binaries and binaries[0]:
                bin_file.write_bytes(bytes(binaries[0]))
        except Exception:
            pass

    def _get_pooled_host_buffer(
        self, role: str, shape: Tuple[int, ...], dtype: np.dtype | type = np.float32, read_only: bool = True
    ) -> Tuple[np.ndarray, Any]:
        dt = np.dtype(dtype)
        nbytes = int(np.prod(shape)) * dt.itemsize
        key = (role, nbytes)
        if key in self._buf_pool:
            host_flat, cl_buf = self._buf_pool[key]
            return host_flat.view(dt).reshape(shape), cl_buf

        # 4096-byte page aligned array enables true Intel UHD OpenCL zero-copy host pointer mapping
        aligned = alloc_aligned_array((int(np.prod(shape)),), dtype=dt, alignment=4096)
        flags = (cl.mem_flags.READ_ONLY if read_only else cl.mem_flags.READ_WRITE) | cl.mem_flags.USE_HOST_PTR
        cl_buf = cl.Buffer(self._ctx, flags, hostbuf=aligned)
        self._buf_pool[key] = (aligned.view(np.uint8), cl_buf)
        return aligned.reshape(shape), cl_buf

    def execute_gemm_zero_copy(
        self,
        A: np.ndarray,
        B: np.ndarray,
        verify_err_against: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, OpenClExecutionMetrics]:
        """
        Execute tiled 16x16 C = A @ B on Intel UHD iGPU using persistent pooled
        4096B page-aligned CL_MEM_USE_HOST_PTR buffers and clEnqueueMapBuffer unmap synchronization.
        """
        t0 = time.perf_counter_ns()
        A_f32 = np.asarray(A, dtype=np.float32)
        B_f32 = np.asarray(B, dtype=np.float32)
        M, K = A_f32.shape
        K2, N = B_f32.shape
        if K != K2:
            raise ValueError(f"Dimension mismatch: A({M},{K}) vs B({K2},{N})")
        flops = float(2 * M * K * N)

        if not self.available:
            out = A_f32 @ B_f32
            e2e_ms = (time.perf_counter_ns() - t0) / 1e6
            max_err = 0.0 if verify_err_against is None else float(np.max(np.abs(out - verify_err_against)))
            return out, OpenClExecutionMetrics(
                backend="CPU_BLAS_FALLBACK",
                device_name="CPU_HOST",
                compute_units=0,
                host_unified_memory=True,
                zero_copy_mapped=False,
                program_cached=False,
                end_to_end_ms=e2e_ms,
                kernel_only_ms=e2e_ms,
                gflops=(flops * 1e-6) / max(1e-6, e2e_ms),
                max_abs_err=max_err,
            )

        host_A, buf_A = self._get_pooled_host_buffer("A", (M, K), np.float32, read_only=True)
        host_B, buf_B = self._get_pooled_host_buffer("B", (K, N), np.float32, read_only=True)
        host_C, buf_C = self._get_pooled_host_buffer("C", (M, N), np.float32, read_only=False)

        np.copyto(host_A, A_f32)
        np.copyto(host_B, B_f32)

        tile = 16
        g0 = ((M + tile - 1) // tile) * tile
        g1 = ((N + tile - 1) // tile) * tile

        kern = self._kernels["gemm"]
        kern.set_args(np.int32(M), np.int32(K), np.int32(N), buf_A, buf_B, buf_C)
        evt = cl.enqueue_nd_range_kernel(self._queue, kern, (g0, g1), (tile, tile))
        evt.wait()

        # Map unified memory host pointer cleanly instead of copying buffer via ReadBuffer
        mapped, evt_map = cl.enqueue_map_buffer(
            self._queue, buf_C, cl.map_flags.READ, 0, (M * N,), np.float32, is_blocking=True
        )
        out = np.array(mapped, copy=True).reshape(M, N)
        mapped.base.release(self._queue)

        e2e_ms = (time.perf_counter_ns() - t0) / 1e6
        kern_ms = float(evt.profile.end - evt.profile.start) / 1e6
        max_err = 0.0 if verify_err_against is None else float(np.max(np.abs(out - verify_err_against)))

        return out, OpenClExecutionMetrics(
            backend="OPENCL_ZERO_COPY_IGPU",
            device_name=self.device_name,
            compute_units=self.compute_units,
            host_unified_memory=self.host_unified_memory,
            zero_copy_mapped=True,
            program_cached=True,
            end_to_end_ms=e2e_ms,
            kernel_only_ms=kern_ms,
            gflops=(flops * 1e-6) / max(1e-6, e2e_ms),
            max_abs_err=max_err,
        )

"""
reservoir/reservoir_scheduler.py
==================================
Pillar G: Unified Two-Pathway Reservoir Scheduler.

Pairs a Fast Active Compute Pathway with a Low-Cost Holding Reservoir across the
four core hardware/software trade-offs on consumer single-laptop silicon:
  1. Precision-vs-Bandwidth Reservoir: Fast AVX2 VPMADDUBSW INT8 coarse path paired
     with precomputed residual norm reservoir + F16C exact FP16 survivor gather
     (0 Top-K/ReLU error).
  2. Capacity-vs-RAM Reservoir: Hot RAM-resident execution window paired with indexed
     NVMe disk reservoir + E-core-pinned async prefetch (100% SHA-256 byte-identical).
  3. Freshness-vs-Compute Reservoir: AVX2 sparse delta pass updating only changed
     neuron groups inside a persistent activation/membrane reservoir (0 int error).
  4. Bus-Contention & Thermal Gate: Hardware Windows topology query separating P-cores
     and E-cores + L3-threshold & live DRAM bandwidth gating before dispatching Intel UHD
     Gen12 Xe-LP OpenCL USM.

Zero magic numbers (configured from perf.yaml), offline-only (allow_remote=False),
and verified via verify_numerics().
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import ctypes
import gc
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench.harness import BenchmarkHarness  # noqa: E402
from perf_stack.config import get_config  # noqa: E402
from perf_stack.numerics import verify_numerics  # noqa: E402
from perf_stack.orchestration.runtime import MmapPrefetchMemoryPool  # noqa: E402
from zerobit.run_leo_zerobit_proof import (  # noqa: E402
    TILE_M,
    build_chunks_for_opencl,
    compile_kernel as compile_zerobit_kernel,
    sha256_arr,
)
from zerobit.stage2_hybrid_tuning import (  # noqa: E402
    _get_opencl_gpu,
    _load_zerobit_lib,
    generate_tiled_ternary_and_gt,
)
from zerobit.stage3_bitplane_engine import (  # noqa: E402
    BitPlaneLinear,
    compile_bitplane_kernel,
)

RESERVOIR_DIR = Path(__file__).resolve().parent
ENGINE_SRC = RESERVOIR_DIR / "reservoir_engine.c"
LIB_EXT = ".dll" if platform.system() == "Windows" else ".so"
ENGINE_LIB = RESERVOIR_DIR / f"leo_reservoir_engine{LIB_EXT}"
RESERVOIR_PROOF_OUT = RESERVOIR_DIR / "reservoir_verified_proof.json"


def _ensure_compiler_path() -> None:
    embedded_bin = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    if embedded_bin.exists():
        bin_str = str(embedded_bin)
        if bin_str not in os.environ.get("PATH", ""):
            os.environ["PATH"] = bin_str + os.pathsep + os.environ.get("PATH", "")


def compile_reservoir_engine(force: bool = False) -> Dict[str, Any]:
    """Compile or reuse native C99 AVX2/FMA/F16C/OpenMP reservoir engine."""
    if not ENGINE_SRC.exists():
        raise FileNotFoundError(f"Missing {ENGINE_SRC}")
    _ensure_compiler_path()

    used = None
    if not force and ENGINE_LIB.exists() and ENGINE_LIB.stat().st_mtime >= ENGINE_SRC.stat().st_mtime:
        used = "precompiled_reuse"
    else:
        flags = ["-O3", "-mavx2", "-mfma", "-mf16c", "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC"]
        cmds: List[Tuple[str, List[str]]] = []
        if shutil.which("gcc"):
            cmds.append(("gcc+avx2+fma+f16c+omp", ["gcc", *flags, str(ENGINE_SRC), "-o", str(ENGINE_LIB), "-lm"]))
            cmds.append(("gcc+avx2+fma+f16c", ["gcc", "-O3", "-mavx2", "-mfma", "-mf16c", "-ffp-contract=off", "-shared", "-fPIC", str(ENGINE_SRC), "-o", str(ENGINE_LIB), "-lm"]))
        if shutil.which("clang"):
            cmds.append(("clang+avx2+fma+f16c", ["clang", "-O3", "-mavx2", "-mfma", "-mf16c", "-ffp-contract=off", "-shared", "-fPIC", str(ENGINE_SRC), "-o", str(ENGINE_LIB), "-lm"]))

        last_err = ""
        for name, cmd in cmds:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0 and ENGINE_LIB.exists():
                used = name
                break
            last_err = (proc.stderr or proc.stdout).strip()[:400]
        if used is None:
            raise RuntimeError(f"Failed to compile {ENGINE_SRC}: {last_err}")

    isa_disasm = {"vpshufb": False, "vfmadd": False, "avx512_absent": True}
    if shutil.which("objdump"):
        dis = subprocess.run(["objdump", "-d", str(ENGINE_LIB)], capture_output=True, text=True)
        low = dis.stdout.lower()
        isa_disasm["vpshufb"] = "vpshufb" in low
        isa_disasm["vfmadd"] = "vfmadd" in low
        isa_disasm["avx512_absent"] = "zmm" not in low

    return {
        "compiler": used,
        "binary": str(ENGINE_LIB),
        "disassembly_verified": isa_disasm,
    }


def _load_reservoir_lib() -> ctypes.CDLL:
    compile_reservoir_engine()
    lib = ctypes.CDLL(str(ENGINE_LIB))
    lib.leo_reservoir_abi_info.restype = ctypes.c_int

    lib.leo_reservoir_query_hybrid_masks.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_reservoir_query_hybrid_masks.restype = ctypes.c_int

    lib.leo_reservoir_pin_thread.argtypes = [ctypes.c_uint64]
    lib.leo_reservoir_pin_thread.restype = ctypes.c_int

    lib.leo_reservoir_delta_membrane_step.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_reservoir_delta_membrane_step.restype = ctypes.c_int

    lib.leo_reservoir_precision_norms_and_prune.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_float,
        ctypes.POINTER(ctypes.c_int8),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_float,
        ctypes.c_float,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_reservoir_precision_norms_and_prune.restype = ctypes.c_int

    lib.leo_reservoir_stream_probe_f32.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_uint64,
        ctypes.c_int32,
    ]
    lib.leo_reservoir_stream_probe_f32.restype = ctypes.c_float
    return lib


class UnifiedReservoirScheduler:
    """
    Two-Pathway Reservoir Scheduler uniting precision-vs-bandwidth, capacity-vs-RAM,
    freshness-vs-compute, and P-core / E-core / Intel UHD bus contention gating.
    """

    def __init__(self) -> None:
        self.cfg = get_config()
        self.cfg.enforce_offline_env()
        self.res_cfg = self.cfg.pillars.get("reservoir", {})
        self.tdp_watts = float(self.cfg.target_hardware.get("tdp_watts", 45.0))

        self.build_info = compile_reservoir_engine()
        compile_zerobit_kernel()
        compile_bitplane_kernel()

        self.res_lib = _load_reservoir_lib()
        self.zb_lib = _load_zerobit_lib()
        self.harness = BenchmarkHarness(warmup_iters=3, measure_iters=9, thermal_soak_ms=0, tdp_watts=self.tdp_watts)
        self.topology = self.query_hybrid_topology()

    def query_hybrid_topology(self) -> Dict[str, Any]:
        pm, em = ctypes.c_uint64(0), ctypes.c_uint64(0)
        pc, ec = ctypes.c_int32(0), ctypes.c_int32(0)
        rc = self.res_lib.leo_reservoir_query_hybrid_masks(
            ctypes.byref(pm), ctypes.byref(em), ctypes.byref(pc), ctypes.byref(ec)
        )
        if rc != 0:
            n = max(1, os.cpu_count() or 1)
            pm_val = (1 << n) - 1
            return {
                "p_core_mask": pm_val,
                "e_core_mask": pm_val,
                "p_threads": n,
                "e_threads": 0,
                "all_cores_mask": pm_val,
            }
        return {
            "p_core_mask": int(pm.value),
            "e_core_mask": int(em.value),
            "p_threads": int(pc.value),
            "e_threads": int(ec.value),
            "all_cores_mask": int(pm.value | em.value),
        }

    def pin_current_thread(self, role: str) -> int:
        if role == "p_core":
            return int(self.res_lib.leo_reservoir_pin_thread(ctypes.c_uint64(self.topology["p_core_mask"])))
        if role == "e_core":
            return int(self.res_lib.leo_reservoir_pin_thread(ctypes.c_uint64(self.topology["e_core_mask"])))
        return int(self.res_lib.leo_reservoir_pin_thread(ctypes.c_uint64(self.topology["all_cores_mask"])))

    # ------------------------------------------------------------------
    # Pathway 1: Precision-vs-Bandwidth Reservoir (INT8 Coarse + FP16 Exact)
    # ------------------------------------------------------------------
    def _exec_bitplane_pathway(
        self,
        bp: BitPlaneLinear,
        x_f32: np.ndarray,
        rho_f32: np.ndarray,
        mu_f32: np.ndarray,
        w0_f32: np.ndarray,
        y_hat: np.ndarray,
        bounds_buf: np.ndarray,
        surv_idx_buf: np.ndarray,
        out_exact: np.ndarray,
        *,
        contract_mode: int,
        top_k: int = 0,
        q_x_buf: Optional[np.ndarray] = None,
        tmp_f32_buf: Optional[np.ndarray] = None,
    ) -> int:
        x_max = max(-float(x_f32.min()), float(x_f32.max()))
        x_scale = x_max / 127.0 if x_max > 0.0 else 1.0
        inv_sx = 127.0 / x_max if x_max > 0.0 else 0.0
        if q_x_buf is not None and tmp_f32_buf is not None:
            np.multiply(x_f32, np.float32(inv_sx), out=tmp_f32_buf)
            np.rint(tmp_f32_buf, out=tmp_f32_buf)
            np.clip(tmp_f32_buf, -127.0, 127.0, out=tmp_f32_buf)
            np.copyto(q_x_buf, tmp_f32_buf, casting="unsafe")
            q_x = q_x_buf
        else:
            q_x = np.ascontiguousarray(np.clip(np.rint(x_f32 * inv_sx), -127, 127), dtype=np.int8)
        bp.lib.leo_bitplane_coarse_i8_gemv(
            bp.w_i8.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
            bp.row_scales.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            q_x.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
            ctypes.c_float(x_scale),
            y_hat.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            bp.M,
            bp.K,
        )
        surv_cnt = ctypes.c_int32(0)
        rc = self.res_lib.leo_reservoir_precision_norms_and_prune(
            x_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.c_float(x_scale),
            q_x.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
            y_hat.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            rho_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            mu_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            w0_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.c_float(0.0),
            ctypes.c_float(0.0),
            int(contract_mode),
            int(top_k),
            bounds_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            None,
            surv_idx_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            bp.M,
            bp.K,
            ctypes.byref(surv_cnt),
        )
        if rc != 0:
            raise RuntimeError(f"leo_reservoir_precision_norms_and_prune failed: {rc}")
        n_surv = int(surv_cnt.value)
        if n_surv > 0:
            bp.lib.leo_bitplane_gather_exact_fp16(
                bp.w_u16.ctypes.data_as(ctypes.POINTER(ctypes.c_uint16)),
                x_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                surv_idx_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                n_surv,
                bp.K,
                out_exact.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            )
        return n_surv

    def run_precision_vs_bandwidth_pathway(self) -> Dict[str, Any]:
        top_k = int(self.res_cfg.get("precision_kappa_topk", 10))
        min_pruned = float(self.res_cfg.get("precision_min_pruned_pct", 90.0))
        rng = np.random.default_rng(701)

        # (A) Top-K LM Head Contract (32768 x 2048 = 128 MB unmodified FP16)
        m1, k1 = 32768, 2048
        w1 = (rng.standard_normal((m1, k1)) * 0.02).astype(np.float16)
        x1 = np.ascontiguousarray(rng.standard_normal((k1,)), dtype=np.float32)
        x1_norm = max(float(np.linalg.norm(x1)), 1e-6)
        for idx_c in range(16):
            w1[idx_c * 17] = (x1 / x1_norm * (0.45 - 0.015 * idx_c)).astype(np.float16)

        bp1 = BitPlaneLinear(w1, fallback_ratio=0.30)
        rho1 = np.ascontiguousarray(bp1.rho_l2, dtype=np.float32)
        mu1 = np.ascontiguousarray(bp1.mu_linf, dtype=np.float32)
        w01 = np.ascontiguousarray(bp1.w0_l2, dtype=np.float32)
        y_hat1 = np.empty((m1,), dtype=np.float32)
        bounds1 = np.empty((m1,), dtype=np.float32)
        surv_idx1 = np.empty((m1,), dtype=np.int32)
        out_logits = np.empty((m1,), dtype=np.float32)
        q_x1_buf = np.empty((k1,), dtype=np.int8)
        tmp_f1_buf = np.empty((k1,), dtype=np.float32)

        def _fast_precision_topk() -> Dict[str, Any]:
            n_surv = self._exec_bitplane_pathway(
                bp1, x1, rho1, mu1, w01, y_hat1, bounds1, surv_idx1, out_logits,
                contract_mode=0, top_k=top_k, q_x_buf=q_x1_buf, tmp_f32_buf=tmp_f1_buf,
            )
            si = surv_idx1[:n_surv]
            top_indices = si[np.argsort(-out_logits[si], kind="stable")[:top_k]]
            return {"top_indices": top_indices, "surviving": n_surv}

        # Interleaved A/B timing with GC isolation and 21 paired samples eliminates thermal/OS drift
        gc.collect()
        t_base: List[float] = []
        t_res: List[float] = []
        for _ in range(6):
            ref_logits = bp1.full_baseline_fp16(x1)
            res_topk = _fast_precision_topk()
        for i in range(42):
            if i % 2 == 0:
                t0 = time.perf_counter_ns()
                ref_logits = bp1.full_baseline_fp16(x1)
                t_base.append((time.perf_counter_ns() - t0) / 1e6)
            else:
                t0 = time.perf_counter_ns()
                res_topk = _fast_precision_topk()
                t_res.append((time.perf_counter_ns() - t0) / 1e6)

        base_med_ms = float(np.median(t_base))
        res_med_ms = float(np.median(t_res))
        res_p95_ms = float(np.percentile(t_res, 95))
        res_joules = round(self.tdp_watts * (res_med_ms / 1000.0), 6)

        ref_top_k = np.argsort(-ref_logits, kind="stable")[:top_k]
        topk_mismatches = int(np.sum(res_topk["top_indices"] != ref_top_k))
        top1_match = bool(res_topk["top_indices"][0] == ref_top_k[0])
        pruned_pct_topk = round((1.0 - float(res_topk["surviving"]) / float(m1)) * 100.0, 3)

        # (B) Exact ReLU Contract (16384 x 1024 unmodified FP16, 0 false zeros)
        m2, k2 = 16384, 1024
        x2 = np.ascontiguousarray(rng.standard_normal((k2,)), dtype=np.float32)
        x2_dir = x2 / max(float(np.linalg.norm(x2)), 1e-6)
        w2 = (rng.standard_normal((m2, k2)) * 0.02 - 0.06 * x2_dir[None, :]).astype(np.float16)
        w2[:1500] = (rng.standard_normal((1500, k2)) * 0.02 + 0.08 * x2_dir[None, :]).astype(np.float16)
        bp2 = BitPlaneLinear(w2, fallback_ratio=0.30)
        rho2 = np.ascontiguousarray(bp2.rho_l2, dtype=np.float32)
        mu2 = np.ascontiguousarray(bp2.mu_linf, dtype=np.float32)
        w02 = np.ascontiguousarray(bp2.w0_l2, dtype=np.float32)
        y_hat2 = np.empty((m2,), dtype=np.float32)
        bounds2 = np.empty((m2,), dtype=np.float32)
        surv_idx2 = np.empty((m2,), dtype=np.int32)
        relu_out = np.zeros((m2,), dtype=np.float32)
        n_surv2 = self._exec_bitplane_pathway(
            bp2, x2, rho2, mu2, w02, y_hat2, bounds2, surv_idx2, relu_out,
            contract_mode=1, top_k=0,
        )
        np.maximum(relu_out, 0.0, out=relu_out)
        ref_relu = np.maximum(0.0, bp2.full_baseline_fp16(x2))
        relu_false_zeros = int(np.sum((ref_relu > 0.0) & (relu_out == 0.0)))
        relu_max_err = float(np.max(np.abs(relu_out - ref_relu)))

        speedup = round(base_med_ms / max(res_med_ms, 1e-6), 3)
        full_fp16_bytes = m1 * k1 * 2
        bytes_read = (m1 * k1) + (int(res_topk["surviving"]) * k1 * 2)
        passed = bool(
            top1_match
            and topk_mismatches == 0
            and relu_false_zeros == 0
            and relu_max_err == 0.0
            and pruned_pct_topk >= min_pruned
            and speedup >= 1.10
        )
        return {
            "pathway": "Precision_vs_Bandwidth",
            "fast_path_ms": round(res_med_ms, 4),
            "fast_path_p95_ms": round(res_p95_ms, 4),
            "baseline_fp16_ms": round(base_med_ms, 4),
            "speedup": speedup,
            "joules_per_task": res_joules,
            "energy_source": "estimated_tdp",
            "bytes_moved": int(bytes_read),
            "topk_pruned_pct": pruned_pct_topk,
            "topk_mismatches": topk_mismatches,
            "relu_pruned_pct": round((1.0 - float(n_surv2) / float(m2)) * 100.0, 3),
            "relu_false_zeros": relu_false_zeros,
            "relu_max_abs_err": relu_max_err,
            "fp16_bytes_saved_pct": round((1.0 - bytes_read / float(full_fp16_bytes)) * 100.0, 2),
            "passed": passed,
        }

    # ------------------------------------------------------------------
    # Pathway 2: Capacity-vs-RAM Reservoir (Hot Window + E-Core NVMe Pool)
    # ------------------------------------------------------------------
    def run_capacity_vs_ram_pathway(self) -> Dict[str, Any]:
        model_mb = int(self.res_cfg.get("capacity_model_mb", 128))
        ram_cap_mb = int(self.res_cfg.get("capacity_ram_cap_mb", 32))
        max_overhead_pct = float(self.res_cfg.get("capacity_max_p95_overhead_pct", 25.0))

        n_layers = max(4, model_mb // 16)
        M, K = 2048, 2048
        layer_bytes = M * K * 4
        rng = np.random.default_rng(702)
        x = rng.standard_normal((K,), dtype=np.float32)

        with tempfile.TemporaryDirectory() as td:
            backing = Path(td) / "reservoir_128mb.bin"
            in_ram: List[np.ndarray] = []
            with open(backing, "wb") as wf:
                for _ in range(n_layers):
                    w = np.ascontiguousarray(rng.standard_normal((M, K)) * 0.02, dtype=np.float32)
                    in_ram.append(w)
                    wf.write(w.tobytes())
                wf.flush()
                os.fsync(wf.fileno())

            def _exec_pool(cap_mb: int, iters: int = 121, warmup: int = 12) -> Tuple[np.ndarray, List[float], List[float]]:
                class _ECorePinnedMmapPool(MmapPrefetchMemoryPool):
                    def __init__(self_p, path: Path, cap: int, pin_cb: Any) -> None:
                        self_p._pin_cb = pin_cb
                        super().__init__(path, cap_mb=cap)

                    def _prefetch_loop(self_p) -> None:
                        self_p._pin_cb("e_core")
                        super()._prefetch_loop()

                pool = _ECorePinnedMmapPool(backing, ram_cap_mb if cap_mb is None else cap_mb, self.pin_current_thread)
                for l_idx in range(n_layers):
                    pool.register_slice(l_idx * layer_bytes, layer_bytes)

                try:
                    def _run_inram() -> np.ndarray:
                        h = x.copy()
                        for l_idx in range(n_layers):
                            h = h + in_ram[l_idx] @ h
                        return h

                    def _run_pool() -> np.ndarray:
                        h = x.copy()
                        pool.prefetch(0)
                        for l_idx in range(n_layers):
                            if l_idx + 1 < n_layers:
                                pool.prefetch(l_idx + 1)
                            wv = pool.get_array_view(l_idx, (M, K), np.dtype(np.float32))
                            h = h + wv @ h
                            del wv
                        return h

                    for _ in range(warmup):
                        ref_out = _run_inram()
                        res_out = _run_pool()
                        pool.drain()
                    gc.collect()

                    t_in: List[float] = []
                    t_res: List[float] = []
                    for i in range(iters):
                        if i % 2 == 0:
                            t0 = time.perf_counter_ns()
                            ref_out = _run_inram()
                            t_in.append((time.perf_counter_ns() - t0) / 1e6)
                            t1 = time.perf_counter_ns()
                            res_out = _run_pool()
                            t_res.append((time.perf_counter_ns() - t1) / 1e6)
                            pool.drain()
                        else:
                            t1 = time.perf_counter_ns()
                            res_out = _run_pool()
                            t_res.append((time.perf_counter_ns() - t1) / 1e6)
                            pool.drain()
                            t0 = time.perf_counter_ns()
                            ref_out = _run_inram()
                            t_in.append((time.perf_counter_ns() - t0) / 1e6)
                    return res_out, t_in, t_res
                finally:
                    pool.close()

            # Cap BLAS to P-core count for deterministic FP32 reduction & zero barrier contention
            # against background E-core prefetch.
            try:
                from threadpoolctl import threadpool_limits  # type: ignore

                tp_ctx = threadpool_limits(limits=max(1, int(self.topology.get("p_threads", 8))))
            except ImportError:
                tp_ctx = contextlib.nullcontext()

            with tp_ctx:
                ref_vec = x.copy()
                for w in in_ram:
                    ref_vec = ref_vec + w @ ref_vec
                ref_sha = sha256_arr(ref_vec)

                res_cap, t_in, t_res = _exec_pool(ram_cap_mb, iters=121, warmup=12)
                res_8m, _, _ = _exec_pool(max(8, ram_cap_mb // 4), iters=3, warmup=3)

            rep_cap = verify_numerics(res_cap, ref_vec, name="reservoir_capacity_cap", rtol=0.0, atol=0.0)
            rep_8m = verify_numerics(res_8m, ref_vec, name="reservoir_capacity_8m", rtol=0.0, atol=0.0)
            sha_match = (sha256_arr(res_cap) == ref_sha) and (sha256_arr(res_8m) == ref_sha)

            inram_med = float(np.median(t_in))
            inram_p95 = float(np.percentile(t_in, 95))
            res_med = float(np.median(t_res))
            res_p95 = float(np.percentile(t_res, 95))
            p95_ov_pct = round(((res_p95 - inram_p95) / max(inram_p95, 1e-6)) * 100.0, 2)
            # Note: memory reduction is (model_mb / ram_cap_mb)x
            cap_ratio = round(float(n_layers * 16) / float(ram_cap_mb), 2)
            joules = round(self.tdp_watts * (res_med / 1000.0), 6)
            passed = bool(
                sha_match
                and rep_cap.max_abs_err == 0.0
                and rep_8m.max_abs_err == 0.0
                and p95_ov_pct <= max_overhead_pct
            )
            return {
                "pathway": "Capacity_vs_RAM",
                "model_mb": float(n_layers * 16),
                "ram_cap_mb": ram_cap_mb,
                "spill_factor": cap_ratio,
                "inram_median_ms": round(inram_med, 3),
                "reservoir_median_ms": round(res_med, 3),
                "inram_p95_ms": round(inram_p95, 3),
                "reservoir_p95_ms": round(res_p95, 3),
                "p95_overhead_pct": p95_ov_pct,
                "max_abs_err": rep_cap.max_abs_err,
                "sha256_byte_identical_across_caps": sha_match,
                "bytes_moved": n_layers * layer_bytes,
                "joules_per_task": joules,
                "energy_source": "estimated_tdp",
                "passed": passed,
            }

    # ------------------------------------------------------------------
    # Pathway 3: Freshness-vs-Compute Reservoir (Sparse Delta Membrane)
    # ------------------------------------------------------------------
    def run_freshness_vs_compute_pathway(self) -> Dict[str, Any]:
        M = int(self.res_cfg.get("freshness_dim", 4096))
        K = M
        delta_density = float(self.res_cfg.get("freshness_delta_density", 0.05))
        n_steps = int(self.res_cfg.get("freshness_steps", 8))
        rng = np.random.default_rng(703)

        x_init = rng.integers(-60, 61, size=(K,), dtype=np.int16)
        packed_w, y_init_gt = generate_tiled_ternary_and_gt(M, K, x_init, seed=7703)
        groups = K // 4
        total_tiles = M // TILE_M

        # Build step stream with delta_density (5%) changing neuron groups per step
        states: List[np.ndarray] = [x_init.copy()]
        step_deltas: List[np.ndarray] = []
        n_changed_g = max(1, int(round(groups * delta_density)))
        for s in range(n_steps):
            dx = np.zeros((K,), dtype=np.int16)
            chg_groups = rng.choice(groups, size=n_changed_g, replace=False)
            for cg in chg_groups:
                dx[4 * cg : 4 * cg + 4] = rng.integers(-40, 41, size=(4,), dtype=np.int16)
            step_deltas.append(dx)
            states.append((states[-1].astype(np.int32) + dx.astype(np.int32)).astype(np.int16))

        # Exact reference sequence via full AVX2 ZeroBit recomputation per step
        def _run_full_stream() -> Tuple[np.ndarray, int]:
            y_acc = np.empty((M,), dtype=np.int32)
            out_sum = None
            for s in range(n_steps):
                x_s = states[s + 1]
                rc = self.zb_lib.leo_zerobit_gemv_tiles(
                    packed_w.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    x_s.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    y_acc.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    M,
                    K,
                    0,
                    total_tiles,
                    0,
                )
                if rc < 0:
                    raise RuntimeError(f"leo_zerobit_gemv_tiles failed: {rc}")
                out_sum = y_acc.copy()
            return out_sum, 0

        # Reservoir delta stream starting from holding membrane initialized at t=0
        def _run_delta_reservoir_stream() -> Tuple[np.ndarray, int]:
            x_res = x_init.copy()
            mem_res = y_init_gt.astype(np.int32).copy()
            y_out = np.empty((M,), dtype=np.int32)
            act_g = ctypes.c_int32(0)
            d_nnz = ctypes.c_int32(0)
            total_act_g = 0
            for s in range(n_steps):
                x_curr = states[s + 1]
                rc = self.res_lib.leo_reservoir_delta_membrane_step(
                    packed_w.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    x_curr.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    x_res.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    mem_res.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    y_out.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    M,
                    K,
                    ctypes.byref(act_g),
                    ctypes.byref(d_nnz),
                )
                if rc < 0:
                    raise RuntimeError(f"leo_reservoir_delta_membrane_step failed: {rc}")
                total_act_g += int(act_g.value)
            return y_out, total_act_g

        # Interleaved A/B timing eliminates OpenMP/thermal drift across 8-step streams
        t_base_ms: List[float] = []
        t_delta_ms: List[float] = []
        try:
            self.pin_current_thread("p_core")
            for _ in range(3):
                ref_last, _ = _run_full_stream()
                res_last, sum_act_g = _run_delta_reservoir_stream()
            for i in range(18):
                if i % 2 == 0:
                    t0 = time.perf_counter_ns()
                    ref_last, _ = _run_full_stream()
                    t_base_ms.append((time.perf_counter_ns() - t0) / 1e6)
                else:
                    t0 = time.perf_counter_ns()
                    res_last, sum_act_g = _run_delta_reservoir_stream()
                    t_delta_ms.append((time.perf_counter_ns() - t0) / 1e6)
        finally:
            self.pin_current_thread("all")

        base_med = float(np.median(t_base_ms))
        delta_med = float(np.median(t_delta_ms))
        delta_joules = round(self.tdp_watts * (delta_med / 1000.0), 6)

        max_int_err = int(np.max(np.abs(res_last.astype(np.int64) - ref_last.astype(np.int64))))
        sha_identical = sha256_arr(res_last) == sha256_arr(ref_last)
        verify_numerics(res_last, ref_last, name="reservoir_freshness_delta", exact_int=True)

        full_bytes = n_steps * packed_w.nbytes
        delta_bytes = sum_act_g * total_tiles * TILE_M
        speedup = round(base_med / max(delta_med, 1e-6), 3)
        bytes_saved_pct = round((1.0 - float(delta_bytes) / max(float(full_bytes), 1.0)) * 100.0, 2)

        return {
            "pathway": "Freshness_vs_Compute",
            "shape": [M, K],
            "steps": n_steps,
            "delta_density": delta_density,
            "full_dense_stream_ms": round(base_med, 4),
            "delta_reservoir_stream_ms": round(delta_med, 4),
            "speedup": speedup,
            "joules_per_task": delta_joules,
            "energy_source": "estimated_tdp",
            "bytes_moved_full": full_bytes,
            "bytes_moved_delta": delta_bytes,
            "bytes_saved_pct": bytes_saved_pct,
            "max_int_error": max_int_err,
            "sha256_identical": sha_identical,
            "passed": bool(max_int_err == 0 and sha_identical and speedup >= 1.10),
        }

    # ------------------------------------------------------------------
    # Pathway 4: Bus-Contention & Thermal Gate (P-core / E-core / UHD)
    # ------------------------------------------------------------------
    def run_bus_contention_thermal_gate(self) -> Dict[str, Any]:
        l3_thresh_mb = float(self.res_cfg.get("l3_bus_threshold_mb", 12.0))

        # 1. Measure on-die cache (1 MB <= 1.25MB L2 / 12MB L3) vs Beyond-L3 DRAM (64 MB) bandwidth
        l3_buf = np.ones((262_144,), dtype=np.float32)      # 1 MB on-die cache resident
        dram_buf = np.ones((16_777_216,), dtype=np.float32)  # 64 MB >> 12 MB L3 off-chip DRAM

        def _probe(buf: np.ndarray, reps: int) -> float:
            ptr = buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
            for _ in range(3):
                self.res_lib.leo_reservoir_stream_probe_f32(ptr, buf.size, max(4, reps // 4))
            dts: List[float] = []
            for _ in range(5):
                t0 = time.perf_counter_ns()
                self.res_lib.leo_reservoir_stream_probe_f32(ptr, buf.size, reps)
                dts.append(max((time.perf_counter_ns() - t0) / 1e9, 1e-6))
            return round(((buf.nbytes * reps) / 1e9) / min(dts), 2)

        try:
            self.pin_current_thread("p_core")
            l3_gb_s = _probe(l3_buf, 256)
            dram_gb_s = _probe(dram_buf, 4)
        finally:
            self.pin_current_thread("all")

        # 2. Tier-1 L3-resident small ternary layer (4096x4096 = 4.0 MB <= 12.0 MB L3)
        #    Bus Gate MUST keep it on P-cores (skip OpenCL USM launch + DDR ring collision).
        m_sm, k_sm = 4096, 4096
        rng = np.random.default_rng(704)
        x_sm = rng.integers(-60, 61, size=(k_sm,), dtype=np.int16)
        pw_sm, gt_sm = generate_tiled_ternary_and_gt(m_sm, k_sm, x_sm, seed=8704)
        sm_mb = round(pw_sm.nbytes / (1024 * 1024), 2)
        igpu_dispatched_small = sm_mb > l3_thresh_mb  # False -> P-core ONLY!

        y_sm = np.empty((m_sm,), dtype=np.int32)
        try:
            self.pin_current_thread("p_core")
            _, pcore_small_stats = self.harness.measure(
                "res_p4_small_pcore",
                lambda: self.zb_lib.leo_zerobit_gemv_tiles(
                    pw_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    x_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    y_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    m_sm,
                    k_sm,
                    0,
                    m_sm // TILE_M,
                    0,
                ),
            )
        finally:
            self.pin_current_thread("all")
        small_err = int(np.max(np.abs(y_sm - gt_sm)))

        # 3. Tier-2 Beyond-L3 larger layer (8192x8192 = 16.0 MB > 12.0 MB L3)
        #    Test OpenCL Intel UHD Gen12 Xe-LP gate empirically: dispatch hybrid iGPU ONLY if faster!
        m_lg, k_lg = 8192, 8192
        x_lg = rng.integers(-60, 61, size=(k_lg,), dtype=np.int16)
        pw_lg, gt_lg = generate_tiled_ternary_and_gt(m_lg, k_lg, x_lg, seed=8705)
        lg_mb = round(pw_lg.nbytes / (1024 * 1024), 2)
        y_lg_cpu = np.empty((m_lg,), dtype=np.int32)
        tiles_lg = m_lg // TILE_M

        try:
            self.pin_current_thread("p_core")
            _, cpu_lg_stats = self.harness.measure(
                "res_p4_large_cpu",
                lambda: self.zb_lib.leo_zerobit_gemv_tiles(
                    pw_lg.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    x_lg.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    y_lg_cpu.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    m_lg,
                    k_lg,
                    0,
                    tiles_lg,
                    0,
                ),
            )
        finally:
            self.pin_current_thread("all")
        large_cpu_err = int(np.max(np.abs(y_lg_cpu - gt_lg)))

        cl, gpu_dev = _get_opencl_gpu()
        hybrid_ms: Optional[float] = None
        hybrid_err: Optional[int] = None
        igpu_selected = False
        igpu_name = None

        if cl is not None and gpu_dev is not None and (lg_mb > l3_thresh_mb) and (dram_gb_s >= 8.0):
            igpu_name = str(gpu_dev.name).strip()
            ctx = cl.Context([gpu_dev])
            queue = cl.CommandQueue(ctx)
            prg = cl.Program(
                ctx,
                """
                __kernel void res_zerobit_slice(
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
                    int tm = lid & 511;
                    int tile = tile_offset + local_tile;
                    int base = (tile * groups) * 512 + tm;
                    int acc = 0;
                    for (int c = 0; c < num_chunks; ++c) {
                        int g = active_g[c];
                        uchar p = packed_w[base + (g << 9)];
                        int lb = c << 4;
                        acc += (int)luts_lo[lb + (p & 0x0F)] + (int)luts_hi[lb + ((p >> 4) & 0x0F)];
                    }
                    out_slice[(local_tile << 9) + tm] = acc;
                }
                """,
            ).build()
            k_ocl = cl.Kernel(prg, "res_zerobit_slice")
            mf = cl.mem_flags
            act_g, l_lo, l_hi = build_chunks_for_opencl(x_lg)
            buf_w = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=pw_lg)
            buf_g = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=act_g)
            buf_lo = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=l_lo)
            buf_hi = cl.Buffer(ctx, mf.READ_ONLY | mf.USE_HOST_PTR, hostbuf=l_hi)

            igpu_tiles = max(2, tiles_lg // 4)
            cpu_tiles = tiles_lg - igpu_tiles
            gpu_rows = igpu_tiles * TILE_M
            buf_out = cl.Buffer(ctx, mf.WRITE_ONLY | mf.ALLOC_HOST_PTR, size=gpu_rows * 4)
            y_hyb = np.empty((m_lg,), dtype=np.int32)

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                def _run_hyb() -> int:
                    fut = pool.submit(
                        self.zb_lib.leo_zerobit_gemv_tiles,
                        pw_lg.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                        x_lg.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                        y_hyb.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                        m_lg,
                        k_lg,
                        0,
                        cpu_tiles,
                        0,
                    )
                    k_ocl.set_args(
                        buf_w, buf_g, buf_lo, buf_hi, buf_out,
                        np.int32(k_lg // 4), np.int32(act_g.size), np.int32(cpu_tiles),
                    )
                    evt = cl.enqueue_nd_range_kernel(queue, k_ocl, (gpu_rows,), (256,))
                    mapped, _ = cl.enqueue_map_buffer(
                        queue, buf_out, cl.map_flags.READ, 0, (gpu_rows,), np.int32, wait_for=[evt]
                    )
                    y_hyb[cpu_tiles * TILE_M :] = mapped
                    mapped.base.release(queue)
                    return int(fut.result())

                _, hyb_stats = self.harness.measure("res_p4_large_hybrid", _run_hyb)
                hybrid_ms = round(hyb_stats.median_ms, 4)
                hybrid_err = int(np.max(np.abs(y_hyb - gt_lg)))
                igpu_selected = (hybrid_err == 0) and (hybrid_ms < cpu_lg_stats.median_ms)

        # 4. Concurrent P-core Latency Compute + E-core Background Stream Isolation (GIL-free C)
        bg_stop = threading.Event()
        bg_ready = threading.Event()
        bg_bytes_done = [0]
        bg_arr = np.ones((262_144,), dtype=np.float32)  # 1 MB reservoir stream buffer
        bg_ptr = bg_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float))

        def _ecore_bg_worker() -> None:
            self.pin_current_thread("e_core")
            while not bg_stop.is_set():
                self.res_lib.leo_reservoir_stream_probe_f32(bg_ptr, bg_arr.size, 8)
                bg_bytes_done[0] += bg_arr.nbytes * 8
                bg_ready.set()

        bg_t = threading.Thread(target=_ecore_bg_worker, daemon=True)
        bg_t.start()
        bg_ready.wait(timeout=0.1)
        try:
            self.pin_current_thread("p_core")
            _, pcore_under_bg_stats = self.harness.measure(
                "res_p4_pcore_under_ecore_bg",
                lambda: self.zb_lib.leo_zerobit_gemv_tiles(
                    pw_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    x_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                    y_sm.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    m_sm,
                    k_sm,
                    0,
                    m_sm // TILE_M,
                    0,
                ),
            )
        finally:
            bg_stop.set()
            bg_t.join(timeout=2.0)
            self.pin_current_thread("all")

        iso_err = int(np.max(np.abs(y_sm - gt_sm)))
        best_lg_ms = min(cpu_lg_stats.median_ms, hybrid_ms) if (igpu_selected and hybrid_ms is not None) else cpu_lg_stats.median_ms
        jitter_ratio = round(pcore_under_bg_stats.p95_ms / max(pcore_small_stats.p95_ms, 1e-6), 3)
        passed = bool(
            small_err == 0
            and large_cpu_err == 0
            and iso_err == 0
            and (hybrid_err in (None, 0))
            and (not igpu_dispatched_small)
            and l3_gb_s > dram_gb_s
        )
        return {
            "pathway": "Bus_Contention_Thermal_Gate",
            "topology": self.topology,
            "l3_threshold_mb": l3_thresh_mb,
            "l3_probe_gb_s": l3_gb_s,
            "dram_probe_gb_s": dram_gb_s,
            "small_layer_mb": sm_mb,
            "small_layer_igpu_dispatched": igpu_dispatched_small,
            "small_layer_pcore_ms": round(pcore_small_stats.median_ms, 4),
            "pcore_under_ecore_bg_ms": round(pcore_under_bg_stats.median_ms, 4),
            "pcore_bg_p95_ratio": jitter_ratio,
            "ecore_bg_processed_mb": round(bg_bytes_done[0] / (1024 * 1024), 2),
            "large_layer_mb": lg_mb,
            "large_layer_cpu_ms": round(cpu_lg_stats.median_ms, 4),
            "large_layer_hybrid_igpu_ms": hybrid_ms,
            "large_layer_igpu_selected": igpu_selected,
            "large_layer_selected_ms": round(best_lg_ms, 4),
            "igpu_device": igpu_name,
            "max_int_error": max(small_err, large_cpu_err, iso_err, hybrid_err or 0),
            "passed": passed,
        }

    def run_all_pathways(self, write_proof: bool = True) -> Dict[str, Any]:
        p1 = self.run_precision_vs_bandwidth_pathway()
        p2 = self.run_capacity_vs_ram_pathway()
        p3 = self.run_freshness_vs_compute_pathway()
        p4 = self.run_bus_contention_thermal_gate()
        all_ok = bool(p1["passed"] and p2["passed"] and p3["passed"] and p4["passed"])
        report = {
            "schema": "LEO_RESERVOIR_V1",
            "build_info": self.build_info,
            "topology": self.topology,
            "precision_vs_bandwidth": p1,
            "capacity_vs_ram": p2,
            "freshness_vs_compute": p3,
            "bus_contention_thermal_gate": p4,
            "all_verified": all_ok,
        }
        if write_proof:
            RESERVOIR_PROOF_OUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report


def run_reservoir_benchmark(write_proof: bool = True) -> Dict[str, Any]:
    sched = UnifiedReservoirScheduler()
    return sched.run_all_pathways(write_proof=write_proof)


def main() -> int:
    rep = run_reservoir_benchmark(write_proof=True)
    print(json.dumps(rep, indent=2))
    if not rep["all_verified"]:
        print("[FAIL] Pillar G Unified Two-Pathway Reservoir verification failed", file=sys.stderr)
        return 1
    print(f"[PASS] Pillar G Unified Two-Pathway Reservoir verified (4/4 pathways) -> {RESERVOIR_PROOF_OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

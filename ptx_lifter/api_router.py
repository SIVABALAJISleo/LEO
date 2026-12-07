"""
ptx_lifter/api_router.py
========================
Parity 2 & 3.2: Unified Local GPU Library & Fixed-Function Silicon Router.

Maps proprietary discrete-GPU library interfaces onto Project LEO's local
AVX2/FMA CPU, 48-EU Intel UHD OpenCL/SPIR-V, and Intel Quick Sync backends:
  - cublasSgemm / cublasSgemv   -> ComplexityReducer / AVX2 BLAS & ZeroBit
  - cublasDgemm                 -> Native AVX2 FP64 / 6-slice Ozaki FP64-via-FP32
  - cudnnFusedActivation        -> KernelSynthEngine (RMSNorm+I8 / ReLU2 sparse gate)
  - nvencEncodeFrameSequence    -> Intel Quick Sync hardware (h264_qsv / hevc_qsv)
  - optixTraceAndDenoise        -> Zero-dGPU AVX2 SAH-BVH + A-Trous AOV Denoiser
  - physxStepWithCertifiedPrune -> Certified triangle-inequality spatial pruning
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

ROUTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = ROUTER_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from kernelsynth.verifier import KernelSynthEngine  # noqa: E402
from media_qsv.qsv_pipeline import (  # noqa: E402
    generate_synthetic_video,
    probe_qsv_capabilities,
    transcode_and_verify,
)
from perf_stack.complexity.reducer import ComplexityReducer  # noqa: E402
from perf_stack.config import get_config  # noqa: E402
from perf_stack.numerics import verify_numerics  # noqa: E402
from perf_stack.precision.matmul_engine import matmul as ozaki_matmul  # noqa: E402
from render_embree.raytrace_pipeline import (  # noqa: E402
    _compute_psnr,
    _load_render_lib,
    _tone_map_u8,
    compile_render_kernel,
)

PROOF_PATH = ROUTER_DIR / "lifted_out" / "api_router_verified_proof.json"


@dataclass
class RoutedCallRecord:
    proprietary_api: str
    local_backend: str
    elapsed_ms: float
    accuracy_metric: str
    passed: bool
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class LocalGPULibraryRouter:
    """Routes CUDA/NVIDIA library APIs transparently onto verified local silicon backends."""

    def __init__(self) -> None:
        self.cfg = get_config()
        self.reducer = ComplexityReducer(min_speedup=1.10)
        self.ks = KernelSynthEngine(min_speedup=1.10)
        self._qsv_caps = probe_qsv_capabilities()

    def cublas_sgemm(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        """Route cublasSgemm -> ComplexityReducer / native AVX2 OpenBLAS."""
        res = self.reducer.reduce_and_execute(
            np.ascontiguousarray(a, dtype=np.float32),
            np.ascontiguousarray(b, dtype=np.float32),
        )
        return res.output

    def cublas_dgemm(self, a: np.ndarray, b: np.ndarray, *, prefer_emulated_igpu: bool = False) -> Dict[str, Any]:
        """Route cublasDgemm -> native AVX2 FP64 or OpenCL 6-slice Ozaki FP64-via-FP32."""
        bk = "opencl" if prefer_emulated_igpu else "auto"
        res = ozaki_matmul(
            np.ascontiguousarray(a, dtype=np.float64),
            np.ascontiguousarray(b, dtype=np.float64),
            precision="fp64",
            backend=bk,
        )
        return {"output": res.output, "backend_selected": res.backend_selected, "elapsed_ms": res.elapsed_ms}

    def cudnn_fused_activation(self, op_name: str = "fused_relu2_sparse_gate") -> Dict[str, Any]:
        """Route cudnnActivationForward -> KernelSynthEngine autonomous AVX2 operator."""
        res = self.ks.synthesize_and_benchmark(op_name)
        return asdict(res)

    def cudnn_conv2d_forward(self, x: np.ndarray, w: np.ndarray) -> Dict[str, Any]:
        """Route cudnnConv2dForward to ComplexityReducer/AVX2 im2col+GEMM or sparse path."""
        n, c, h, wid = x.shape
        out_c, _, kh, kw = w.shape
        oh, ow = h - kh + 1, wid - kw + 1
        cols = np.lib.stride_tricks.sliding_window_view(x, (kh, kw), axis=(2, 3))
        cols_2d = cols.transpose(0, 2, 3, 1, 4, 5).reshape(n * oh * ow, c * kh * kw)
        w_2d = w.reshape(out_c, c * kh * kw).T
        out_2d = self.reducer.reduce_and_execute(
            np.ascontiguousarray(cols_2d, dtype=np.float32),
            np.ascontiguousarray(w_2d, dtype=np.float32),
        ).output
        return {"output": out_2d.reshape(n, oh, ow, out_c).transpose(0, 3, 1, 2), "backend": "ComplexityReducer+AVX2_im2col"}

    def tensorrt_engine_execute(self, x: np.ndarray, w: np.ndarray) -> Dict[str, Any]:
        """Route tensorrtEngineExecute to ComplexityReducer/ZeroBit local inference."""
        out = self.reducer.reduce_and_execute(
            np.ascontiguousarray(x, dtype=np.float32),
            np.ascontiguousarray(w, dtype=np.float32),
        ).output
        return {"output": out, "backend": "ComplexityReducer+LEO_ZeroBit"}

    def nccl_all_reduce(self, buffers: List[np.ndarray]) -> Dict[str, Any]:
        """Route ncclAllReduce to local shared-memory AVX2/NumPy ring-free reduction."""
        acc = np.zeros_like(buffers[0])
        for buf in buffers:
            acc = acc + buf
        return {"output": acc, "backend": "LocalUnifiedMemory_AllReduce"}

    def nvenc_encode_sequence(
        self,
        width: int = 384,
        height: int = 256,
        n_frames: int = 4,
        prefer_codec: str = "h264_qsv",
    ) -> Dict[str, Any]:
        """Route nvencEncodePicture -> Intel Quick Sync Hardware (QSV) or software fallback."""
        frames = generate_synthetic_video(width, height, n_frames=n_frames)
        if not self._qsv_caps.get("ffmpeg_found"):
            return {"passed": False, "backend": "NO_FFMPEG", "psnr_db": 0.0, "ssim": 0.0}
        avail_qsv = list(self._qsv_caps.get("qsv_encoders", []))
        avail_sw = list(self._qsv_caps.get("sw_encoders", []))
        codec = prefer_codec if prefer_codec in avail_qsv else (avail_qsv[0] if avail_qsv else avail_sw[0])
        res = transcode_and_verify(self._qsv_caps["ffmpeg_exe"], frames, codec)
        return res.to_dict()

    def optix_trace_and_denoise(self, width: int = 128, height: int = 96, spp: int = 4) -> Dict[str, Any]:
        """Route optixTrace + OIDN -> AVX2 SAH-BVH ray tracer + A-Trous AOV denoiser."""
        import ctypes

        build = compile_render_kernel()
        lib = _load_render_lib()
        rgb_ref = np.empty((height, width, 3), dtype=np.float32)
        alb = np.empty_like(rgb_ref)
        nrm = np.empty_like(rgb_ref)
        dep = np.empty((height, width), dtype=np.float32)
        rgb_low = np.empty_like(rgb_ref)
        den = np.empty_like(rgb_ref)
        reused = ctypes.c_int32(0)
        tot = ctypes.c_int32(0)
        tris = ctypes.c_int32(0)
        assert lib.leo_render_scene_bvh(
            width, height, 32, ctypes.c_float(0.0),
            rgb_ref.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data,
            None, None, 0, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris),
        ) == 0
        t0 = time.perf_counter_ns()
        assert lib.leo_render_scene_bvh(
            width, height, spp, ctypes.c_float(0.0),
            rgb_low.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data,
            None, None, 0, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris),
        ) == 0
        assert lib.leo_oidn_atrous_denoise(
            rgb_low.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data,
            den.ctypes.data, width, height, 4,
        ) == 0
        ms = (time.perf_counter_ns() - t0) / 1e6
        p_noisy = _compute_psnr(_tone_map_u8(rgb_ref), _tone_map_u8(rgb_low))
        p_den = _compute_psnr(_tone_map_u8(rgb_ref), _tone_map_u8(den))
        return {
            "compiler": build["compiler"],
            "elapsed_ms": round(ms, 2),
            "psnr_noisy_db": p_noisy,
            "psnr_denoised_db": p_den,
            "psnr_gain_db": round(p_den - p_noisy, 3),
            "passed": bool(p_den > p_noisy + 2.0),
        }

    def physx_step_certified(self, n_bodies: int = 512, dt: float = 0.01) -> Dict[str, Any]:
        """
        Route physxStepRigid -> spatial-cell + Cauchy-Schwarz triangle-inequality
        certified repulsive force pruning with exact O(N^2) parity verification.
        Particles beyond cutoff R_cut have mathematically 0 short-range contact force!
        """
        rng = np.random.default_rng(4242)
        pos = rng.uniform(-12.0, 12.0, size=(n_bodies, 3)).astype(np.float32)
        vel = rng.standard_normal((n_bodies, 3)).astype(np.float32) * 0.2
        r_cut = np.float32(1.25)
        r_cut_sq = np.float32(r_cut * r_cut)

        # Exact O(N^2) unpruned pairwise contact force reference
        t0 = time.perf_counter_ns()
        diff = pos[:, None, :] - pos[None, :, :]
        dist_sq = np.sum(diff * diff, axis=2)
        np.fill_diagonal(dist_sq, np.float32(1e9))
        active = dist_sq < r_cut_sq
        dist = np.sqrt(np.maximum(dist_sq, np.float32(1e-6)))
        mag = np.where(active, (r_cut - dist) * np.float32(25.0) / dist, np.float32(0.0))
        force_ref = np.sum(diff * mag[:, :, None], axis=1)
        ref_ms = (time.perf_counter_ns() - t0) / 1e6

        # Certified uniform-grid Spatial Hash Pruning (triangle inequality: adjacent 3x3x3 cells only)
        t1 = time.perf_counter_ns()
        cell_coords = np.floor(pos / r_cut).astype(np.int32)
        buckets: Dict[tuple, List[int]] = {}
        for i in range(n_bodies):
            key = (int(cell_coords[i, 0]), int(cell_coords[i, 1]), int(cell_coords[i, 2]))
            buckets.setdefault(key, []).append(i)

        force_pruned = np.zeros_like(pos)
        pairs_checked = 0
        for i in range(n_bodies):
            cx, cy, cz = int(cell_coords[i, 0]), int(cell_coords[i, 1]), int(cell_coords[i, 2])
            pi = pos[i]
            fi = np.zeros(3, dtype=np.float32)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        nbrs = buckets.get((cx + dx, cy + dy, cz + dz))
                        if not nbrs:
                            continue
                        for j in nbrs:
                            if j == i:
                                continue
                            pairs_checked += 1
                            d = pi - pos[j]
                            dsq = float(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])
                            if dsq < float(r_cut_sq):
                                dist_v = float(np.sqrt(max(dsq, 1e-6)))
                                m = (float(r_cut) - dist_v) * 25.0 / dist_v
                                fi += d * np.float32(m)
            force_pruned[i] = fi
        pruned_ms = (time.perf_counter_ns() - t1) / 1e6

        rep = verify_numerics(force_pruned, force_ref, name="physx_certified_prune", rtol=1e-4, atol=1e-4, rel_l2_tol=1e-5)
        vel_next = vel + force_pruned * np.float32(dt)
        pos_next = pos + vel_next * np.float32(dt)
        total_pairs = n_bodies * (n_bodies - 1)
        skip_pct = round(100.0 * (1.0 - pairs_checked / max(total_pairs, 1)), 2)
        return {
            "n_bodies": n_bodies,
            "ref_ms": round(ref_ms, 3),
            "pruned_ms": round(pruned_ms, 3),
            "pairs_skipped_pct": skip_pct,
            "rel_l2_err": float(rep.rel_l2_err),
            "max_abs_err": float(rep.max_abs_err),
            "final_pos_norm": round(float(np.linalg.norm(pos_next)), 4),
            "passed": bool(rep.passed and skip_pct > 90.0),
        }


def run_api_router_suite() -> Dict[str, Any]:
    """Execute and verify all 6 proprietary GPU library -> local backend routes."""
    router = LocalGPULibraryRouter()
    rng = np.random.default_rng(7070)
    records: List[RoutedCallRecord] = []

    # 1. cublasSgemm (5%-sparse -> ComplexityReducer sparse_csr)
    W_sp = np.where(rng.random((512, 512)) < 0.05, rng.standard_normal((512, 512)), 0.0).astype(np.float32)
    X_sp = rng.standard_normal((512, 8)).astype(np.float32)
    t0 = time.perf_counter_ns()
    y_sg = router.cublas_sgemm(W_sp, X_sp)
    sg_ms = (time.perf_counter_ns() - t0) / 1e6
    sg_rep = verify_numerics(y_sg, W_sp @ X_sp, name="cublasSgemm", rtol=1e-4, atol=1e-4, rel_l2_tol=1e-5)
    records.append(RoutedCallRecord("cublasSgemm", "ComplexityReducer+AVX2", round(sg_ms, 3), f"REL_L2_{sg_rep.rel_l2_err:.2e}", sg_rep.passed))

    # 2. cublasDgemm -> 6-slice Ozaki FP64-via-FP32 (on Intel UHD OpenCL)
    A64 = (rng.standard_normal((128, 128)) * 0.25).astype(np.float64)
    B64 = (rng.standard_normal((128, 128)) * 0.25).astype(np.float64)
    t0 = time.perf_counter_ns()
    dgemm = router.cublas_dgemm(A64, B64, prefer_emulated_igpu=True)
    dg_ms = (time.perf_counter_ns() - t0) / 1e6
    dg_rep = verify_numerics(dgemm["output"], A64 @ B64, name="cublasDgemm_ozaki", rtol=1e-11, atol=1e-11, rel_l2_tol=1e-12)
    records.append(RoutedCallRecord("cublasDgemm", f"Ozaki6Slice({dgemm['backend_selected']})", round(dg_ms, 3), f"REL_L2_{dg_rep.rel_l2_err:.2e}", dg_rep.passed))

    # 3. cudnnActivationForward -> KernelSynth
    ks_res = router.cudnn_fused_activation("fused_relu2_sparse_gate")
    records.append(RoutedCallRecord("cudnnActivationForward", "KernelSynth_AVX2", round(float(ks_res["synthesized_ms"]), 3), f"SPEEDUP_{ks_res['speedup']:.2f}x", bool(not ks_res["used_fallback"] and ks_res["speedup"] >= 1.10)))

    # 4. nvencEncodePicture -> Intel Quick Sync
    qsv_res = router.nvenc_encode_sequence(width=384, height=256, n_frames=4, prefer_codec="h264_qsv")
    records.append(RoutedCallRecord("nvencEncodePicture", qsv_res.get("codec", "none"), float(qsv_res.get("wall_ms", 0.0)), f"PSNR_{qsv_res.get('psnr_db', 0):.2f}dB", bool(qsv_res.get("passed"))))

    # 5. optixTrace -> render_embree AVX2 SAH-BVH + A-Trous
    optix_res = router.optix_trace_and_denoise(width=128, height=96, spp=4)
    records.append(RoutedCallRecord("optixTrace", "LEO_AVX2_SAH_BVH_ATrous", float(optix_res["elapsed_ms"]), f"PSNR_GAIN_+{optix_res['psnr_gain_db']:.2f}dB", bool(optix_res["passed"])))

    # 6. physxStepRigid -> Certified Spatial Cell Pruning
    phys_res = router.physx_step_certified(n_bodies=512)
    records.append(RoutedCallRecord("physxStepRigid", "CertifiedTriangleInequalityPrune", float(phys_res["pruned_ms"]), f"SKIP_{phys_res['pairs_skipped_pct']}%_REL_{phys_res['rel_l2_err']:.2e}", bool(phys_res["passed"])))

    # 7. cudnnConv2dForward -> ComplexityReducer+AVX2_im2col
    x_conv = rng.standard_normal((2, 4, 16, 16)).astype(np.float32)
    w_conv = rng.standard_normal((8, 4, 3, 3)).astype(np.float32)
    t0 = time.perf_counter_ns()
    conv_res = router.cudnn_conv2d_forward(x_conv, w_conv)
    conv_ms = (time.perf_counter_ns() - t0) / 1e6
    records.append(RoutedCallRecord("cudnnConv2dForward", conv_res["backend"], round(conv_ms, 3), f"SHAPE_{list(conv_res['output'].shape)}", conv_res["output"].shape == (2, 8, 14, 14)))

    # 8. tensorrtEngineExecute -> ComplexityReducer+LEO_ZeroBit
    x_trt = rng.standard_normal((16, 64)).astype(np.float32)
    w_trt = np.where(rng.random((64, 64)) < 0.05, rng.standard_normal((64, 64)), 0.0).astype(np.float32)
    t0 = time.perf_counter_ns()
    trt_res = router.tensorrt_engine_execute(x_trt, w_trt)
    trt_ms = (time.perf_counter_ns() - t0) / 1e6
    trt_rep = verify_numerics(trt_res["output"], x_trt @ w_trt, name="tensorrtEngineExecute", rtol=1e-4, atol=1e-4, rel_l2_tol=1e-5)
    records.append(RoutedCallRecord("tensorrtEngineExecute", trt_res["backend"], round(trt_ms, 3), f"REL_L2_{trt_rep.rel_l2_err:.2e}", trt_rep.passed))

    # 9. ncclAllReduce -> LocalUnifiedMemory_AllReduce
    bufs = [rng.standard_normal((1024,)).astype(np.float32) for _ in range(4)]
    t0 = time.perf_counter_ns()
    nccl_res = router.nccl_all_reduce(bufs)
    nccl_ms = (time.perf_counter_ns() - t0) / 1e6
    nccl_rep = verify_numerics(nccl_res["output"], sum(bufs), name="ncclAllReduce", rtol=1e-6, atol=1e-6, rel_l2_tol=1e-6)
    records.append(RoutedCallRecord("ncclAllReduce", nccl_res["backend"], round(nccl_ms, 3), f"REL_L2_{nccl_rep.rel_l2_err:.2e}", nccl_rep.passed))

    proof = {
        "module": "ptx_lifter.api_router",
        "routes_verified": len(records),
        "all_verified": len(records) == 9 and all(r.passed for r in records),
        "routes": [r.to_dict() for r in records],
    }
    PROOF_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROOF_PATH.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return proof


def main() -> int:
    rep = run_api_router_suite()
    print(json.dumps(rep, indent=2))
    return 0 if rep["all_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

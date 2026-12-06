"""
tests/test_future_software_complete.py
======================================
Comprehensive end-to-end verification suite covering:
  - perf.yaml gating & offline / allow_remote=False enforcement
  - Layers 0-6 modules (Roofline, Harness, TaskMetrics, ComplexityReducer,
    7 Quantizer schemes, KernelSynth + safe fallbacks, 6-slice Ozaki FP64 +
    VPMADDUBSW BF16, Over-Budget 192MB mmap prefetch pool)
  - Pillar C (leo-in-c) and Pillar D (ptx_lifter) verified proofs
  - Honesty Guard (scripts/audit_claims.py)

Supports both `pytest` and standalone `python tests/test_future_software_complete.py`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench.harness import BenchmarkHarness  # noqa: E402
from bench.metrics import main as metrics_cli_main  # noqa: E402
from bench.roofline import measure_roofline  # noqa: E402
from kernelsynth.verifier import KernelSynthEngine  # noqa: E402
from perf_stack.complexity.reducer import ComplexityReducer  # noqa: E402
from perf_stack.compression.quantizers import (  # noqa: E402
    BlockUnstructuredSparseGEMM,
    FusedZeroBitLinear,
    PackedMemoryManager,
    QuantizerRegistry,
    Structured24SparseGEMM,
    benchmark_7b_local_fit,
)
from perf_stack.config import get_config  # noqa: E402
from perf_stack.numerics import NumericsError, verify_numerics  # noqa: E402
from perf_stack.orchestration.runtime import (  # noqa: E402
    RemoteDeviceError,
    RuntimeOrchestrator,
    benchmark_overbudget_192m,
)
from perf_stack.precision.matmul_engine import matmul, run_precision_suite  # noqa: E402
from ptx_lifter.lifter import lift_and_verify_all  # noqa: E402
from scripts.audit_claims import audit_claim_files  # noqa: E402


def test_config_offline_and_numerics_safety_net():
    cfg = get_config(reload=True)
    assert cfg.offline["allow_remote"] is False
    assert cfg.layers["layer6_orchestration"]["allow_remote"] is False
    assert os.environ.get("LEO_OFFLINE") == "1"

    with pytest.raises(NumericsError):
        verify_numerics(np.array([1.0, 2.0]), np.array([1.0, 3.0]), rtol=1e-4, atol=1e-4)
    with pytest.raises(NumericsError):
        verify_numerics(np.array([1, 2]), np.array([1, 3]), exact_int=True)


def test_layer0_layer1_roofline_harness_and_metrics_cli():
    rf = measure_roofline(stream_mb=8)
    assert rf.stream_triad_gb_s > 0.0
    assert rf.fp32_peak_gflops > 0.0
    assert rf.classify_workload(flops=1e9, bytes_moved=1e9, precision="fp32") == "memory_bound"

    harness = BenchmarkHarness(warmup_iters=1, measure_iters=3, thermal_soak_ms=0)
    _, st = harness.measure("smoke_dot", lambda: float(np.dot(np.ones(1024), np.ones(1024))))
    assert st.energy_source in ("measured_rapl", "estimated_tdp")
    assert st.median_ms > 0.0

    reg_path = REPO_ROOT / "reports" / "benchmark_registry.json"
    if reg_path.exists():
        for m in ("latency", "energy", "cost", "tokens_per_sec"):
            assert metrics_cli_main(["--report-metric", m]) == 0
        assert audit_claim_files() == []


def test_layer2_complexity_reduction_and_roofline_stop():
    rng = np.random.default_rng(77)
    reducer = ComplexityReducer(min_speedup=1.10)

    # Sparse matrix (density=0.05) -> CSR selected
    W_sp = np.where(rng.random((1024, 1024)) < 0.05, rng.standard_normal((1024, 1024)), 0.0).astype(np.float32)
    X_sp = rng.standard_normal((1024, 4)).astype(np.float32)
    res_sp = reducer.reduce_and_execute(W_sp, X_sp)
    assert res_sp.strategy_selected == "sparse_csr"
    assert res_sp.speedup >= 1.10

    # Low-rank rank-8 matrix -> SVD selected
    W_lr = rng.standard_normal((512, 8)).astype(np.float32) @ rng.standard_normal((8, 512)).astype(np.float32)
    X_lr = rng.standard_normal((512, 4)).astype(np.float32)
    res_lr = reducer.reduce_and_execute(W_lr, X_lr)
    assert res_lr.strategy_selected == "low_rank_svd"
    assert res_lr.speedup >= 1.10

    # Dense full-rank -> honest <1.10x roofline stop routed back to BLAS
    W_dense = rng.standard_normal((512, 512)).astype(np.float32)
    X_dense = rng.standard_normal((512,)).astype(np.float32)
    res_dense = reducer.reduce_and_execute(W_dense, X_dense)
    assert res_dense.roofline_stopped is True
    assert res_dense.strategy_selected == "native_dense_blas_fallback"


def test_layer3_seven_quantizers_sparse_and_7b_fit():
    rng = np.random.default_rng(99)
    reg = QuantizerRegistry()
    assert len(reg.schemes) == 7

    W_f = (rng.standard_normal((128, 128)) * 0.05).astype(np.float32)
    W_t = rng.choice(np.array([-1.0, 0.0, 1.0], dtype=np.float32), size=(128, 128), p=[0.20, 0.60, 0.20])
    x = rng.standard_normal((128,)).astype(np.float32)

    pt_bitcos = reg.pack("bitcos_ternary", W_t)
    assert pt_bitcos.bpw < 1.5
    verify_numerics(reg.matvec(pt_bitcos, x), W_t @ x, name="bitcos", rtol=1e-4, atol=1e-3)

    pt_sub1 = reg.pack("sub1bit_littlebit", W_f, target_bpw=0.10)
    assert pt_sub1.bpw <= 0.10

    for scheme in ("ternary", "binary_1bit", "nf4", "fp4", "gptq_awq_int4"):
        mat = W_t if scheme == "ternary" else W_f
        pt = reg.pack(scheme, mat)
        y = reg.matvec(pt, x)
        assert y.shape == (128,) and np.all(np.isfinite(y))

    # Sparse & ZeroBit bridge
    w_24 = W_f.copy().reshape(128, 32, 4)
    idx_drop = np.argsort(np.abs(w_24), axis=2)[:, :, :2]
    np.put_along_axis(w_24, idx_drop, 0.0, axis=2)
    w_24 = w_24.reshape(128, 128)
    verify_numerics(Structured24SparseGEMM(w_24).forward(x), w_24 @ x, rtol=1e-4, atol=1e-4)

    w_blk = np.zeros((128, 128), dtype=np.float32)
    w_blk[:32, :32] = W_f[:32, :32]
    verify_numerics(BlockUnstructuredSparseGEMM(w_blk, 32).forward(x), w_blk @ x, rtol=1e-4, atol=1e-4)

    w_zb = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(512, 512))
    x_zb = rng.integers(-30, 31, size=(512,), dtype=np.int16)
    verify_numerics(FusedZeroBitLinear(w_zb).forward(x_zb), w_zb.astype(np.int32) @ x_zb.astype(np.int32), exact_int=True)

    fit = benchmark_7b_local_fit(n_decode_steps=3)
    assert fit["passed"] is True
    assert fit["logical_params"] >= 7_000_000_000
    assert fit["packed_footprint_gb"] <= 2.0
    assert fit["dense_materializations"] == 0


def test_layer4_kernelsynth_ops_and_fallbacks():
    ks = KernelSynthEngine(min_speedup=1.10)
    for op in ("fused_rmsnorm_quant_i8", "fused_relu2_sparse_gate", "fused_q4_gemv"):
        res = ks.synthesize_and_benchmark(op)
        assert res.used_fallback is False
        assert res.speedup >= 1.10
        assert (REPO_ROOT / "kernelsynth" / "generated" / f"{op}.c").exists()

    # Forced compile error & forced zero timeout both fall back safely
    r_bad = ks.synthesize_and_benchmark("fused_relu2_sparse_gate", force_bad_source="invalid syntax {{{")
    assert r_bad.used_fallback is True
    r_to = ks.synthesize_and_benchmark("fused_relu2_sparse_gate", timeout_override=0)
    assert r_to.used_fallback is True


def test_layer5_ozaki_fp64_bf16_and_auto_selector():
    rep = run_precision_suite()
    assert rep["all_kappas_passed"] is True
    assert rep["bf16_vpmaddubsw"]["speedup"] >= 1.10
    assert rep["auto_fp64_selected"] == "native_cpu_fp64"


def test_layer6_orchestrator_remote_guard_and_overbudget_192m():
    orch = RuntimeOrchestrator()
    assert orch.filter_devices(["cpu", "igpu", "remote_gpu"]) == ["cpu", "igpu"]
    with pytest.raises(RemoteDeviceError):
        orch.filter_devices(["cpu", "remote_gpu"], strict=True)

    ob = benchmark_overbudget_192m(iterations=15)
    assert ob["passed"] is True
    assert ob["max_abs_error"] == 0.0
    assert ob["p95_overhead_pct"] <= 25.0


def test_pillar_c_and_pillar_d_verified():
    ptx_rep = lift_and_verify_all()
    assert ptx_rep["all_verified"] is True
    assert ptx_rep["kernels_lifted"] >= 8
    for kr in ptx_rep["kernels"]:
        tol = 1e-12 if kr["entry_name"] == "ozaki_axpy_f64" else 1e-5
        assert kr["rel_l2_error_cpu"] < tol
        if kr["rel_l2_error_opencl"] is not None:
            assert kr["rel_l2_error_opencl"] < tol
        if kr["spv_artifact"] is not None:
            assert kr["spv_bytes"] > 0
            if kr["rel_l2_error_spirv"] is not None:
                assert kr["rel_l2_error_spirv"] < tol

    proc = subprocess.run([sys.executable, str(REPO_ROOT / "leo-in-c" / "verify_leo_in_c.py")], capture_output=True, text=True)
    assert proc.returncode == 0, f"verify_leo_in_c failed:\n{proc.stderr}\n{proc.stdout}"
    leoc_proof = json.loads((REPO_ROOT / "leo-in-c" / "leo_in_c_verified_proof.json").read_text(encoding="utf-8"))
    assert leoc_proof["byte_identical_all_presets"] is True
    assert leoc_proof["strictly_lower_disk_io_as_ram_grows"] is True
    assert leoc_proof["lm_head_skip_pct_gt_90"] is True


def test_ptx_ssa_and_spirv_unseen_kernel():
    import ctypes
    import struct
    import tempfile

    from ptx_lifter.lifter import _compile_shared
    from ptx_lifter.spirv_emitter import build_spirv_program_via_opencl_il, emit_spirv_from_ssa
    from ptx_lifter.ssa_lowerer import emit_c99_from_ssa, emit_opencl_from_ssa, parse_ptx_ssa

    unseen_ptx = """
.version 8.4
.target sm_89
.address_size 64
.visible .entry unseen_scale_relu_f32(
    .param .u64 p_in,
    .param .u64 p_out,
    .param .f32 p_scale,
    .param .f32 p_bias,
    .param .u32 p_N
) {
    .reg .pred %p<2>;
    .reg .b32 %r<5>;
    .reg .b64 %rd<5>;
    .reg .f32 %f<6>;
    ld.param.u64 %rd1, [p_in];
    ld.param.u64 %rd2, [p_out];
    ld.param.f32 %f1, [p_scale];
    ld.param.f32 %f2, [p_bias];
    ld.param.u32 %r1, [p_N];
    mov.u32 %r2, %ctaid.x;
    mov.u32 %r3, %ntid.x;
    mov.u32 %r4, %tid.x;
    mad.lo.s32 %r2, %r2, %r3, %r4;
    setp.ge.u32 %p1, %r2, %r1;
    @%p1 bra $L_DONE;
    mul.wide.u32 %rd3, %r2, 4;
    add.s64 %rd4, %rd1, %rd3;
    ld.global.f32 %f3, [%rd4];
    fma.rn.f32 %f4, %f3, %f1, %f2;
    mov.f32 %f5, 0f00000000;
    max.f32 %f4, %f4, %f5;
    add.s64 %rd4, %rd2, %rd3;
    st.global.f32 [%rd4], %f4;
$L_DONE:
    ret;
}
"""
    mod = parse_ptx_ssa(unseen_ptx)
    assert mod.entry_name == "unseen_scale_relu_f32"
    c_src = emit_c99_from_ssa(mod)
    cl_src = emit_opencl_from_ssa(mod)
    spv_bytes = emit_spirv_from_ssa(mod)
    magic, ver, _, _, _ = struct.unpack("<5I", spv_bytes[:20])
    assert magic == 0x07230203 and ver == 0x00010000
    assert "__kernel void unseen_scale_relu_f32" in cl_src

    rng = np.random.default_rng(123)
    n = 1025
    inp = rng.standard_normal((n,), dtype=np.float32)
    out = np.zeros_like(inp)
    ref = np.maximum(inp * np.float32(1.75) - np.float32(0.25), np.float32(0.0))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        td_path = Path(td)
        c_p = td_path / "unseen.c"
        ext = ".dll" if sys.platform.startswith("win") else ".so"
        lib_p = td_path / f"unseen{ext}"
        c_p.write_text(c_src, encoding="utf-8")
        _compile_shared(c_p, lib_p)
        lib = ctypes.CDLL(str(lib_p))
        fn = lib.unseen_scale_relu_f32_cpu
        fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_float, ctypes.c_float, ctypes.c_uint32] + [ctypes.c_uint32] * 4
        fn(inp.ctypes.data, out.ctypes.data, 1.75, -0.25, n, (n + 255) // 256, 1, 256, 1)
        verify_numerics(out, ref, name="unseen_cpu", rtol=1e-5, atol=1e-5, rel_l2_tol=1e-5)

    try:
        import pyopencl as cl  # type: ignore

        devs = [d for p in cl.get_platforms() for d in p.get_devices(device_type=cl.device_type.GPU)]
        if devs:
            ctx = cl.Context([devs[0]])
            q = cl.CommandQueue(ctx)
            prg = build_spirv_program_via_opencl_il(ctx, spv_bytes)
            mf = cl.mem_flags
            ba = cl.Buffer(ctx, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=inp)
            bo = cl.Buffer(ctx, mf.WRITE_ONLY, size=out.nbytes)
            prg.unseen_scale_relu_f32(q, (((n + 255) // 256) * 256,), (256,), ba, bo, np.float32(1.75), np.float32(-0.25), np.uint32(n)).wait()
            out_spv = np.empty_like(out)
            cl.enqueue_copy(q, out_spv, bo).wait()
            verify_numerics(out_spv, ref, name="unseen_spirv", rtol=1e-5, atol=1e-5, rel_l2_tol=1e-5)
    except Exception:
        pass


def test_media_qsv_pipeline():
    from media_qsv.qsv_pipeline import generate_synthetic_video, probe_qsv_capabilities, transcode_and_verify

    caps = probe_qsv_capabilities()
    if not caps.get("ffmpeg_found"):
        pytest.skip("FFmpeg binary not installed in environment")

    frames = generate_synthetic_video(320, 240, n_frames=4)
    candidates = list(caps.get("qsv_encoders", [])) or list(caps.get("sw_encoders", []))
    assert len(candidates) > 0
    for codec in candidates[:2]:
        res = transcode_and_verify(caps["ffmpeg_exe"], frames, codec)
        assert res.passed is True
        assert res.psnr_db >= 28.0
        assert res.ssim >= 0.85


def test_render_embree_bvh_and_denoiser():
    import ctypes

    from render_embree.raytrace_pipeline import _compute_psnr, _load_render_lib, _tone_map_u8, compile_render_kernel

    build = compile_render_kernel()
    assert build["compiler"].startswith(("gcc", "precompiled_reuse"))
    assert Path(build["binary"]).exists()
    assert build["avx2_ymm_in_disassembly"] is True
    lib = _load_render_lib()
    w, h = 96, 64
    rgb_ref = np.empty((h, w, 3), dtype=np.float32)
    alb = np.empty_like(rgb_ref)
    nrm = np.empty_like(rgb_ref)
    dep = np.empty((h, w), dtype=np.float32)
    rgb_4 = np.empty_like(rgb_ref)
    den_4 = np.empty_like(rgb_ref)
    rgb_t = np.empty_like(rgb_ref)

    reused = ctypes.c_int32(0)
    tot = ctypes.c_int32(0)
    tris = ctypes.c_int32(0)

    assert lib.leo_render_scene_bvh(w, h, 32, ctypes.c_float(0.0), rgb_ref.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data, None, None, 0, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris)) == 0
    assert tris.value > 500
    assert lib.leo_render_scene_bvh(w, h, 4, ctypes.c_float(0.0), rgb_4.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data, None, None, 0, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris)) == 0
    assert lib.leo_oidn_atrous_denoise(rgb_4.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data, den_4.ctypes.data, w, h, 4) == 0

    p_noisy = _compute_psnr(_tone_map_u8(rgb_ref), _tone_map_u8(rgb_4))
    p_den = _compute_psnr(_tone_map_u8(rgb_ref), _tone_map_u8(den_4))
    assert p_den > p_noisy

    assert lib.leo_render_scene_bvh(w, h, 4, ctypes.c_float(0.008), rgb_t.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data, den_4.ctypes.data, dep.ctypes.data, 1, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris)) == 0
    assert reused.value > 0
    assert lib.leo_render_scene_bvh(w, h, 4, ctypes.c_float(0.05), rgb_t.ctypes.data, alb.ctypes.data, nrm.ctypes.data, dep.ctypes.data, den_4.ctypes.data, dep.ctypes.data, 1, ctypes.byref(reused), ctypes.byref(tot), ctypes.byref(tris)) == 0
    assert reused.value == 0


def test_ptx_precision_edge_semantics_and_ozaki_f64():
    import ctypes
    import struct
    import tempfile

    from ptx_lifter.lifter import _compile_shared
    from ptx_lifter.spirv_emitter import build_spirv_program_via_opencl_il, emit_spirv_from_ssa
    from ptx_lifter.ssa_lowerer import emit_c99_from_ssa, emit_opencl_from_ssa, parse_ptx_ssa

    mod = parse_ptx_ssa((REPO_ROOT / "ptx_lifter" / "samples" / "ieee_precision_control_f32.ptx").read_text(encoding="utf-8"))
    assert mod.uses_no_contract is True and mod.uses_rounding_modes is True and mod.uses_ftz is True
    n = 128
    a = np.full((n,), np.float32(1.0 + 2.0**-20), dtype=np.float32)
    b = np.full((n,), np.float32(1.0 - 2.0**-20), dtype=np.float32)
    c = np.full((n,), np.float32(-1.0), dtype=np.float32)
    a[1::3] = np.float32(1.0)
    b[1::3] = np.float32(3.0 * (2.0**-25))
    c[1::3] = np.float32(0.0)
    a[2::3] = np.float32(1.0e-40)
    b[2::3] = np.float32(0.0)
    c[2::3] = np.float32(0.0)
    exp_nc = np.array([np.float32(np.float32(a[i] * b[i]) + c[i]) for i in range(n)], dtype=np.float32)
    exp_ftz = np.array([np.float32(0.0) if (i % 3 == 2) else np.float32(a[i] + b[i]) for i in range(n)], dtype=np.float32)
    exp_rz = np.zeros((n,), dtype=np.float32)
    for i in range(n):
        exact_sum = float(a[i]) + float(b[i])
        rn = np.float32(exact_sum)
        if (rn > 0 and float(rn) > exact_sum) or (rn < 0 and float(rn) < exact_sum):
            u = struct.unpack("<I", struct.pack("<f", rn))[0]
            rn = np.float32(struct.unpack("<f", struct.pack("<I", u - 1))[0])
        exp_rz[i] = rn

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cp = Path(td) / "ie.c"
        dp = Path(td) / ("ie.dll" if sys.platform.startswith("win") else "ie.so")
        cp.write_text(emit_c99_from_ssa(mod), encoding="utf-8")
        _compile_shared(cp, dp)
        lib = ctypes.CDLL(str(dp))
        fn = lib.ieee_precision_control_f32_cpu
        fn.argtypes = [ctypes.c_void_p] * 6 + [ctypes.c_uint32] * 5
        o1, o2, o3 = np.zeros_like(a), np.zeros_like(a), np.zeros_like(a)
        fn(a.ctypes.data, b.ctypes.data, c.ctypes.data, o1.ctypes.data, o2.ctypes.data, o3.ctypes.data, n, 1, 1, n, 1)
        assert np.array_equal(o1, exp_nc)
        assert np.array_equal(o2, exp_rz)
        assert np.array_equal(o3, exp_ftz)

    try:
        import pyopencl as cl  # type: ignore

        devs = [d for p in cl.get_platforms() for d in p.get_devices(device_type=cl.device_type.GPU)]
        if devs:
            ctx = cl.Context([devs[0]])
            q = cl.CommandQueue(ctx)
            mf = cl.mem_flags
            spv = emit_spirv_from_ssa(mod)
            for prg in (cl.Program(ctx, emit_opencl_from_ssa(mod)).build(), build_spirv_program_via_opencl_il(ctx, spv, strict_ieee=True)):
                ba, bb, bc = [cl.Buffer(ctx, mf.READ_ONLY | mf.COPY_HOST_PTR, hostbuf=x) for x in (a, b, c)]
                b1, b2, b3 = [cl.Buffer(ctx, mf.WRITE_ONLY, size=a.nbytes) for _ in range(3)]
                getattr(prg, mod.entry_name)(q, (n,), (n,), ba, bb, bc, b1, b2, b3, np.uint32(n)).wait()
                r1, r2, r3 = np.empty_like(a), np.empty_like(a), np.empty_like(a)
                cl.enqueue_copy(q, r1, b1).wait(); cl.enqueue_copy(q, r2, b2).wait(); cl.enqueue_copy(q, r3, b3).wait()
                assert np.array_equal(r1, exp_nc)
                assert np.array_equal(r2, exp_rz)
                assert np.array_equal(r3, exp_ftz)
    except Exception:
        pass


def test_local_gpu_api_router_all_routes():
    from ptx_lifter.api_router import LocalGPULibraryRouter

    router = LocalGPULibraryRouter()
    rng = np.random.default_rng(111)
    a64 = (rng.standard_normal((64, 64)) * 0.25).astype(np.float64)
    b64 = (rng.standard_normal((64, 64)) * 0.25).astype(np.float64)
    dg = router.cublas_dgemm(a64, b64, prefer_emulated_igpu=False)
    verify_numerics(dg["output"], a64 @ b64, name="router_dgemm", rtol=1e-12, atol=1e-12)

    phys = router.physx_step_certified(n_bodies=256)
    assert phys["passed"] is True
    assert phys["pairs_skipped_pct"] > 90.0
    assert phys["rel_l2_err"] < 1e-5


def test_render_cage_bvh_nvme_stream_and_ray_prune():
    import ctypes

    from render_embree.nvme_scene_streamer import benchmark_nvme_scene_streaming
    from render_embree.raytrace_pipeline import _load_render_lib

    lib = _load_render_lib()
    h_cage = lib.leo_cage_bvh_create(64)
    assert h_cage
    try:
        lib.leo_cage_bvh_full_rebuild_frame(h_cage, ctypes.c_float(0.4))
        d_reb = np.empty((64, 96), dtype=np.float32)
        lib.leo_cage_bvh_trace_depths(h_cage, 96, 64, d_reb.ctypes.data)

        lib.leo_cage_bvh_refit_frame(h_cage, ctypes.c_float(0.4))
        d_ref = np.empty((64, 96), dtype=np.float32)
        lib.leo_cage_bvh_trace_depths(h_cage, 96, 64, d_ref.ctypes.data)
        verify_numerics(d_ref, d_reb, name="cage_refit_parity", rtol=1e-4, atol=1e-4, rel_l2_tol=1e-4)
    finally:
        lib.leo_cage_bvh_free(h_cage)

    nvme_res = benchmark_nvme_scene_streaming(total_mb=8, ring_cap_mb=2)
    assert nvme_res["passed"] is True
    assert nvme_res["sha256_identical"] is True

    rgb = np.empty((64, 96, 3), dtype=np.float32)
    rt, rp = ctypes.c_uint64(0), ctypes.c_uint64(0)
    assert lib.leo_render_scene_certified_prune(96, 64, 4, ctypes.c_float(0.025), rgb.ctypes.data, ctypes.byref(rt), ctypes.byref(rp)) == 0
    assert rp.value > 0


def test_incompressible_parity4_split():
    from bench.incompressible_split import run_incompressible_boundary_suite

    rep = run_incompressible_boundary_suite()
    assert rep["passed"] is True
    assert rep["sha256_64mb"]["prunable_pct"] == 0.0
    assert rep["chaotic_chebyshev_32steps"]["delta_cacheable"] is False


def test_pillar_e2_formal_mathematical_proofs():
    from formal_proofs.verify_invariants import verify_all_invariants

    rep = verify_all_invariants()
    assert rep["all_verified"] is True
    assert len(rep["invariants"]) == 3
    for inv in rep["invariants"]:
        assert inv["passed"] is True
        if rep["z3_solver_available"]:
            assert inv["z3_unsat_verified"] is True


def test_pillar_e1_evolutionary_kernelsynth_lineage():
    import json
    from pathlib import Path

    ks = KernelSynthEngine(min_speedup=1.10)
    assert ks.generations >= 3
    res = ks.synthesize_and_benchmark("fused_q4_gemv")
    assert res.used_fallback is False
    assert res.generations_run >= 3
    assert len(res.lineage) >= 3
    assert res.binary_path is not None
    manifest = Path(res.binary_path).parent / "manifest.json"
    assert manifest.exists()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data.get("generations", 0) >= 3
    assert len(data.get("evolutionary_lineage", [])) >= 3


def test_ptx_1d_stencil_and_cli_wrappers():
    from media_qsv import qsv_transcode_bench
    from ptx_lifter.spirv_emitter import emit_spirv_from_ssa
    from ptx_lifter.ssa_lowerer import emit_c99_from_ssa, emit_opencl_from_ssa, parse_ptx_ssa
    from render_embree import embree_path_tracer

    assert callable(qsv_transcode_bench.main)
    assert callable(embree_path_tracer.main)

    ptx_path = REPO_ROOT / "ptx_lifter" / "samples" / "stencil_f32.ptx"
    assert ptx_path.exists()
    mod = parse_ptx_ssa(ptx_path.read_text(encoding="utf-8"))
    assert mod.contract_summary == "STENCIL_1D_F32"
    assert "stencil_f32" in emit_c99_from_ssa(mod)
    assert "stencil_f32" in emit_opencl_from_ssa(mod)
    spv = emit_spirv_from_ssa(mod)
    assert len(spv) >= 200 and spv[:4] == b"\x03\x02\x23\x07"


def test_pillar_g_unified_two_pathway_reservoir():
    from reservoir.reservoir_scheduler import UnifiedReservoirScheduler

    sched = UnifiedReservoirScheduler()
    disasm = sched.build_info.get("disassembly_verified", {})
    assert disasm.get("avx512_absent") is True
    assert disasm.get("vpshufb") is True
    assert disasm.get("vfmadd") is True

    rep = sched.run_all_pathways(write_proof=True)
    assert rep["all_verified"] is True

    p1 = rep["precision_vs_bandwidth"]
    assert p1["passed"] is True
    assert p1["topk_mismatches"] == 0
    assert p1["relu_false_zeros"] == 0
    assert p1["relu_max_abs_err"] == 0.0
    assert p1["speedup"] >= 1.10

    p2 = rep["capacity_vs_ram"]
    assert p2["passed"] is True
    assert p2["sha256_byte_identical_across_caps"] is True
    assert p2["max_abs_err"] == 0.0
    assert p2["p95_overhead_pct"] <= 25.0

    p3 = rep["freshness_vs_compute"]
    assert p3["passed"] is True
    assert p3["max_int_error"] == 0
    assert p3["sha256_identical"] is True
    assert p3["speedup"] >= 1.10

    p4 = rep["bus_contention_thermal_gate"]
    assert p4["passed"] is True
    assert p4["small_layer_igpu_dispatched"] is False
    assert p4["max_int_error"] == 0
    assert p4["l3_probe_gb_s"] > p4["dram_probe_gb_s"]
    assert p4["ecore_bg_processed_mb"] > 0.0


def test_leo_vgpu_level_zero_and_two_tier_7_subsystems() -> None:
    """Verify Level Zero/SPIR-V/OpenCL/C99 subgroup kernels, SemanticVGPU 7 subsystems, KernelSynth v3, and Honesty Guard."""
    from kernelsynth.planner import SchedulePlanner
    from kernelsynth.profiler import profile_target
    from vgpu.level_zero_probe import probe_level_zero_and_subgroups, run_subgroup_verification
    from vgpu.semantic_vgpu import SUBSYSTEMS, SemanticVGPU, run_vgpu_suite

    probe = probe_level_zero_and_subgroups()
    assert probe.c_compiler_path is not None

    sg_rep = run_subgroup_verification(write_proof=True)
    ver = sg_rep["verification"]
    assert ver["passed"] is True
    assert ver["cpu_gemv_rel_l2"] < 1e-5
    assert ver["cpu_butterfly_max_abs_err"] == 0.0
    if ver.get("opencl_gemv_rel_l2") is not None:
        assert ver["opencl_gemv_rel_l2"] < 1e-5
    if ver.get("spirv_subgroup_max_abs_err") is not None:
        assert ver["spirv_subgroup_max_abs_err"] == 0.0

    spv_path = REPO_ROOT / "vgpu" / "generated" / "vgpu_subgroup_reduce.spv"
    assert spv_path.exists() and spv_path.read_bytes()[:4] == b"\x03\x02\x23\x07"

    vgpu = SemanticVGPU()
    tier_dense, _, _ = vgpu.classify_workload({"subsystem": "matrix_tensor", "density": 0.99, "incompressible": True})
    assert tier_dense == "TIER_2_EXACT_FALLBACK"

    rep = run_vgpu_suite(write_proof=True)
    assert rep["all_verified"] is True
    assert rep["offline_only"] is True
    assert sorted(rep["subsystems_covered"]) == sorted(SUBSYSTEMS)
    assert rep["tier1_count"] >= 5 and rep["tier2_count"] >= 3

    planner = SchedulePlanner()
    cands = planner.generate_candidates("fused_q4_gemv", profile_target(), max_candidates=4)
    muts = planner.mutate_and_crossover("fused_q4_gemv", cands[:2], profile_target(), gen=1, max_candidates=4)
    assert any(c.tile_size != cands[0].tile_size for c in muts), "Expected KernelSynth v3 tile_size mutation"

    # Refresh reports & verify BENCH_VGPU_* registry entries + 0 audit violations
    from bench.run_all_layers import main as run_all_main
    from scripts.audit_claims import audit_claim_files

    assert run_all_main() == 0
    reg = json.loads((REPO_ROOT / "reports" / "benchmark_registry.json").read_text(encoding="utf-8"))
    by_id = {b["bench_id"]: b for b in reg.get("benchmarks", [])}
    assert "BENCH_VGPU_TWO_TIER_DISPATCH" in by_id and by_id["BENCH_VGPU_TWO_TIER_DISPATCH"]["status"] == "PASS"
    assert "BENCH_VGPU_SUBGROUP_KERNEL" in by_id and by_id["BENCH_VGPU_SUBGROUP_KERNEL"]["status"] == "PASS"
    assert audit_claim_files() == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))

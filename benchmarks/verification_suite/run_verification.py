"""
benchmarks/verification_suite/run_verification.py
===============================================
Reproducible end-to-end benchmark harness comparing Baseline vs Upgraded Compute Engine:
  1. Throughput (Ops/sec, GB/s)
  2. Memory Footprint (Peak RSS MB, DRAM bytes transferred)
  3. Accuracy / Fidelity (MAE, RMSE, max_abs_err, SHA-256 bit-exactness)
  4. Thermal & Power Stability (sustained stress loop checking clock/latency drift)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any, Dict
import numpy as np
import psutil

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.reversible_graph import (
    InvertiblePipeline,
    StructuredSparsityEnforcer,
    SymbolicEarlyExitGate,
)
from core.bandwidth_collapse import (
    BandwidthCollapseNative,
    EntropyGatedDeltaCodec,
    SubByteQuantizer,
)
from core.delta_state_dag import AsyncPipelineRunner, DirtyStateDAG
from runtime.heterogeneous_scheduler import HeterogeneousScheduler, ThermalAwarePacer


def bench_pillar1_reversible_and_skipping() -> Dict[str, Any]:
    pip_int = InvertiblePipeline.build_bit_exact_integer_stack(8, 256)
    x_int = np.arange(64 * 256, dtype=np.int64).reshape(64, 256)
    _, _, rep_int = pip_int.forward_and_backward(x_int, force_strategy="INVERTIBLE_REMATERIALIZE")

    pip_fp = InvertiblePipeline.build_fp32_stack(16, 512, hidden_dim=256)
    x_fp = np.random.default_rng(7).standard_normal((1024, 512)).astype(np.float32) * 0.5
    _, _, rep_fp = pip_fp.forward_and_backward(x_fp)

    gate = SymbolicEarlyExitGate()
    A_const = np.full((512, 512), 2.5, dtype=np.float32)
    B = np.random.default_rng(9).standard_normal((512, 512)).astype(np.float32)
    t0 = time.perf_counter_ns()
    ref_const = A_const @ B
    dense_const_ms = (time.perf_counter_ns() - t0) / 1e6
    res_const = gate.matmul_with_short_circuit(A_const, B)
    const_mae = float(np.mean(np.abs(res_const.output - ref_const)))

    sp = StructuredSparsityEnforcer(tile_k=64)
    W = np.random.default_rng(11).standard_normal((512, 1024)).astype(np.float32)
    x_sp = np.zeros(1024, dtype=np.float32)
    x_sp[128:192] = 1.5
    t0 = time.perf_counter_ns()
    ref_sp = W @ x_sp
    dense_sp_ms = (time.perf_counter_ns() - t0) / 1e6
    sp_res = sp.execute_tile_sparse_gemv(W, x_sp)
    sp_mae = float(np.mean(np.abs(sp_res.output - ref_sp)))

    return {
        "integer_invertible_bit_exact": rep_int.bit_exact_match,
        "integer_saved_bytes": rep_int.memory_saved_bytes,
        "fp32_strategy": rep_fp.strategy_used,
        "fp32_saved_bytes": rep_fp.memory_saved_bytes,
        "fp32_reconstruction_mae": rep_fp.reconstruction_mae,
        "fp32_reconstruction_rmse": rep_fp.reconstruction_rmse,
        "symbolic_const_path": res_const.path_taken,
        "symbolic_const_dense_ms": dense_const_ms,
        "symbolic_const_upgraded_ms": res_const.latency_ms,
        "symbolic_const_mae": const_mae,
        "sparse_tiles_active": sp_res.active_tiles,
        "sparse_tiles_total": sp_res.total_tiles,
        "sparse_dense_ms": dense_sp_ms,
        "sparse_upgraded_ms": sp_res.latency_ms,
        "sparse_mae": sp_mae,
    }


def bench_pillar2_bandwidth_collapse() -> Dict[str, Any]:
    native = BandwidthCollapseNative(auto_build=True)
    M, K = 2048, 2048
    rng = np.random.default_rng(2026)
    W_tern = rng.choice([-1, 0, 1], size=(M, K)).astype(np.float32)
    x = rng.standard_normal(K).astype(np.float32)

    qt = SubByteQuantizer.quantize_ternary_tmac(W_tern)
    ref_y = W_tern @ x
    y_tmac = qt.gemv(x)
    tern_mae = float(np.mean(np.abs(y_tmac - ref_y)))
    tern_rmse = float(np.sqrt(np.mean((y_tmac - ref_y) ** 2)))

    for _ in range(5):
        _ = qt.gemv(x)
        _ = W_tern @ x

    iters = 40
    t0 = time.perf_counter_ns()
    for _ in range(iters):
        _ = qt.gemv(x)
    tmac_ms = ((time.perf_counter_ns() - t0) / 1e6) / iters

    t0 = time.perf_counter_ns()
    for _ in range(iters):
        _ = W_tern @ x
    blas_ms = ((time.perf_counter_ns() - t0) / 1e6) / iters

    W_fp = rng.standard_normal((M, K)).astype(np.float32)
    q4 = SubByteQuantizer.quantize_int4_tmac(W_fp)
    ref_fp = W_fp @ x
    y_q4 = q4.gemv(x)
    q4_mae = float(np.mean(np.abs(y_q4 - ref_fp)))
    q4_rmse = float(np.sqrt(np.mean((y_q4 - ref_fp) ** 2)))

    for _ in range(5):
        _ = q4.gemv(x)
    t0 = time.perf_counter_ns()
    for _ in range(iters):
        _ = q4.gemv(x)
    q4_ms = ((time.perf_counter_ns() - t0) / 1e6) / iters

    codec = EntropyGatedDeltaCodec()
    smooth = (np.sin(np.linspace(0, 20, 8192)) * 500).astype(np.int16)
    enc_s, rep_s = codec.encode_i16(smooth)
    dec_s = codec.decode_i16(enc_s, 8192)
    smooth_exact = bool(np.array_equal(smooth, dec_s))

    noise = rng.integers(-30000, 30000, size=8192, dtype=np.int16)
    enc_n, rep_n = codec.encode_i16(noise)
    dec_n = codec.decode_i16(enc_n, 8192)
    noise_exact = bool(np.array_equal(noise, dec_n))

    return {
        "native_avx2_loaded": native.available,
        "pcore_workers": native.pcore_count(),
        "blas_fp32_gemv_ms": blas_ms,
        "ternary_vpshufb_gemv_ms": tmac_ms,
        "ternary_ops_per_sec": 1000.0 / max(1e-6, tmac_ms),
        "ternary_dram_bytes": qt.compressed_nbytes,
        "fp32_dram_bytes": qt.original_nbytes,
        "ternary_mae": tern_mae,
        "ternary_rmse": tern_rmse,
        "int4_vpshufb_gemv_ms": q4_ms,
        "int4_ops_per_sec": 1000.0 / max(1e-6, q4_ms),
        "int4_dram_bytes": q4.compressed_nbytes,
        "int4_mae": q4_mae,
        "int4_rmse": q4_rmse,
        "delta_smooth_mode": rep_s.codec_mode,
        "delta_smooth_bytes": rep_s.encoded_bytes,
        "delta_raw_bytes": rep_s.raw_bytes,
        "delta_smooth_bit_exact": smooth_exact,
        "delta_noise_mode": rep_n.codec_mode,
        "delta_noise_bit_exact": noise_exact,
    }


def bench_pillar3_dag_and_heterogeneous(stress_seconds: float = 5.0) -> Dict[str, Any]:
    rng = np.random.default_rng(77)
    dag = DirtyStateDAG()
    W1 = rng.standard_normal((256, 256)).astype(np.float32)
    W2 = rng.standard_normal((256, 256)).astype(np.float32)
    X_a = rng.standard_normal((64, 256)).astype(np.float32)
    X_b = rng.standard_normal((64, 256)).astype(np.float32)
    dag.set_input("in_a", X_a)
    dag.set_input("in_b", X_b)
    dag.register_node("branch_a", ["in_a"], lambda a: a @ W1, is_linear=True, linear_matrix=W1)
    dag.register_node("branch_b", ["in_b"], lambda b: b @ W2, is_linear=True, linear_matrix=W2)
    dag.register_node("merge", ["branch_a", "branch_b"], lambda a, b: a + b)
    _, rep_init = dag.execute_dirty()

    # Mutate 2 rows of in_a only -> branch_b completely skipped, branch_a uses sparse delta
    X_a2 = X_a.copy()
    X_a2[0:2] += 0.5
    dag.set_input("in_a", X_a2)
    out_dag, rep_delta = dag.execute_dirty()
    exact_merge = (X_a2 @ W1) + (X_b @ W2)
    dag_mae = float(np.mean(np.abs(out_dag["merge"] - exact_merge)))

    # Lock-free SPSC overlap test
    items = [rng.standard_normal((64, 64)).astype(np.float32) for _ in range(16)]
    _, pipe_m = AsyncPipelineRunner.run_overlapped(
        items,
        stage_produce=lambda arr: arr * 1.01,
        stage_consume=lambda arr: arr @ arr.T,
    )

    sched = HeterogeneousScheduler()
    A = rng.standard_normal((512, 512)).astype(np.float32)
    B = rng.standard_normal((512, 512)).astype(np.float32)
    _, het_rep = sched.execute_gemm(A, B, mode="HYBRID", verify_against_blas=True)

    # Sustained thermal pacing check
    pacer = ThermalAwarePacer()
    t_end = time.perf_counter() + max(1.0, float(stress_seconds))
    while time.perf_counter() < t_end:
        t_step0 = time.perf_counter_ns()
        _ = A @ B
        step_ms = (time.perf_counter_ns() - t_step0) / 1e6
        pacer.observe_step(step_ms, apply_cooldown=True)
    therm_summary = pacer.summary()
    sched.shutdown()

    return {
        "dag_init_ms": rep_init.elapsed_ms,
        "dag_delta_ms": rep_delta.elapsed_ms,
        "dag_reused_nodes": rep_delta.reused_nodes,
        "dag_sparse_delta_nodes": rep_delta.sparse_delta_nodes,
        "dag_mae": dag_mae,
        "spsc_items": pipe_m.items_processed,
        "spsc_pipelined_ms": pipe_m.pipelined_ms,
        "heterogeneous_device_path": het_rep.device_path,
        "heterogeneous_igpu_zero_copy": het_rep.zero_copy_igpu_used,
        "heterogeneous_gflops": het_rep.gflops,
        "heterogeneous_max_abs_err": het_rep.max_abs_err,
        "thermal_stress_seconds": stress_seconds,
        "thermal_summary": therm_summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Project LEO Compute Engine Verification Suite")
    parser.add_argument("--stress-seconds", type=float, default=5.0, help="Duration of thermal pacing stress loop (use 300-600 for 5-10 min soak)")
    args = parser.parse_args()

    proc = psutil.Process()
    rss_start_mb = float(proc.memory_info().rss) / (1024.0 * 1024.0)

    report = {
        "timestamp": time.time(),
        "rss_start_mb": rss_start_mb,
        "pillar1_reversible_and_skipping": bench_pillar1_reversible_and_skipping(),
        "pillar2_bandwidth_collapse": bench_pillar2_bandwidth_collapse(),
        "pillar3_dag_and_heterogeneous": bench_pillar3_dag_and_heterogeneous(stress_seconds=args.stress_seconds),
        "rss_end_mb": float(proc.memory_info().rss) / (1024.0 * 1024.0),
    }

    out_path = Path(__file__).resolve().parent / "verification_report.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

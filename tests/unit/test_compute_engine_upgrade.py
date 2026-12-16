"""
tests/unit/test_compute_engine_upgrade.py
=========================================
Unit & integration verification tests for Pillars 1, 2, and 3:
  - Pillar 1: InvertiblePipeline (integer bit-exact + FP32), SymbolicEarlyExitGate, StructuredSparsityEnforcer
  - Pillar 2: SubByteQuantizer (Ternary & INT4 VPSHUFB GEMV), EntropyGatedDeltaCodec
  - Pillar 3: DirtyStateDAG, LockFreeSPSCRingBuffer, HeterogeneousScheduler, ThermalAwarePacer
"""

import numpy as np
import pytest

from core.reversible_graph import (
    InvertiblePipeline,
    RematerializationCostModel,
    StructuredSparsityEnforcer,
    SymbolicEarlyExitGate,
)
from core.bandwidth_collapse import (
    EntropyGatedDeltaCodec,
    SubByteQuantizer,
    alloc_aligned_array,
)
from core.delta_state_dag import (
    AsyncPipelineRunner,
    DirtyStateDAG,
    LockFreeSPSCRingBuffer,
)
from runtime.heterogeneous_scheduler import (
    HeterogeneousScheduler,
    HybridTopologyManager,
    ThermalAwarePacer,
)


def test_pillar1_invertible_integer_bit_exact():
    pip = InvertiblePipeline.build_bit_exact_integer_stack(num_layers=6, feature_dim=128)
    x = np.arange(32 * 128, dtype=np.int64).reshape(32, 128)
    y, dx, rep = pip.forward_and_backward(x, force_strategy="INVERTIBLE_REMATERIALIZE")
    assert y.shape == x.shape
    assert dx.shape == x.shape
    assert rep.bit_exact_match is True
    assert rep.reconstruction_max_abs_err == 0.0
    assert rep.memory_saved_bytes > 0


def test_pillar1_invertible_fp32_cost_model():
    cm = RematerializationCostModel()
    small_dec = cm.decide_policy(num_layers=2, activation_bytes_per_layer=4096, flops_per_layer=8192)
    assert small_dec.strategy == "CACHE_IN_L2_L3"

    pip = InvertiblePipeline.build_fp32_stack(num_layers=12, feature_dim=512, hidden_dim=128)
    x = np.random.default_rng(1).standard_normal((1024, 512)).astype(np.float32) * 0.25
    _, _, rep = pip.forward_and_backward(x)
    assert rep.strategy_used == "INVERTIBLE_REMATERIALIZE"
    assert rep.reconstruction_mae < 1e-4
    assert rep.memory_saved_bytes > 0


def test_pillar1_symbolic_gate_and_sparse_tiles():
    gate = SymbolicEarlyExitGate()
    rng = np.random.default_rng(2)
    A_const = np.full((64, 64), 3.0, dtype=np.float32)
    B = rng.standard_normal((64, 64)).astype(np.float32)
    res = gate.matmul_with_short_circuit(A_const, B)
    assert res.path_taken == "CONSTANT_COLLAPSE"
    np.testing.assert_allclose(res.output, A_const @ B, rtol=1e-4, atol=1e-4)

    # Repeat call on dense matrix hits signature cache
    A_dense = rng.standard_normal((64, 64)).astype(np.float32)
    res_d1 = gate.matmul_with_short_circuit(A_dense, B)
    assert res_d1.path_taken == "DENSE_FULL"
    res_d2 = gate.matmul_with_short_circuit(A_dense, B)
    assert res_d2.path_taken == "CACHE_SIGNATURE_HIT"

    sp = StructuredSparsityEnforcer(tile_k=64)
    W = rng.standard_normal((128, 256)).astype(np.float32)
    x = np.zeros(256, dtype=np.float32)
    x[64:128] = 2.0
    sp_res = sp.execute_tile_sparse_gemv(W, x)
    assert sp_res.used_sparse_path is True
    assert sp_res.active_tiles == 1
    np.testing.assert_allclose(sp_res.output, W @ x, rtol=1e-5, atol=1e-5)


def test_pillar2_alignment_quantizers_and_delta_codec():
    arr = alloc_aligned_array((128, 64), dtype=np.float32, alignment=64)
    assert (int(arr.ctypes.data) % 64) == 0

    rng = np.random.default_rng(3)
    W_tern = rng.choice([-1, 0, 1], size=(128, 128)).astype(np.float32)
    x = rng.standard_normal(128).astype(np.float32)
    qt = SubByteQuantizer.quantize_ternary_tmac(W_tern)
    y_t = qt.gemv(x)
    ref_t = W_tern @ x
    rel_t = float(np.linalg.norm(y_t - ref_t) / (np.linalg.norm(ref_t) + 1e-12))
    assert rel_t < 0.05

    W_fp = rng.standard_normal((128, 128)).astype(np.float32)
    q4 = SubByteQuantizer.quantize_int4_tmac(W_fp)
    y_4 = q4.gemv(x)
    ref_4 = W_fp @ x
    rel_4 = float(np.linalg.norm(y_4 - ref_4) / (np.linalg.norm(ref_4) + 1e-12))
    assert rel_4 < 0.15

    codec = EntropyGatedDeltaCodec()
    smooth = (np.sin(np.linspace(0, 12, 2048)) * 400).astype(np.int16)
    enc_s, rep_s = codec.encode_i16(smooth)
    dec_s = codec.decode_i16(enc_s, 2048)
    assert np.array_equal(smooth, dec_s)

    noise = rng.integers(-30000, 30000, size=2048, dtype=np.int16)
    enc_n, rep_n = codec.encode_i16(noise)
    dec_n = codec.decode_i16(enc_n, 2048)
    assert rep_n.codec_mode == "RAW_PASSTHROUGH"
    assert np.array_equal(noise, dec_n)


def test_pillar3_dirty_dag_spsc_and_scheduler():
    rng = np.random.default_rng(4)
    dag = DirtyStateDAG()
    W1 = rng.standard_normal((64, 64)).astype(np.float32)
    W2 = rng.standard_normal((64, 64)).astype(np.float32)
    Xa = rng.standard_normal((32, 64)).astype(np.float32)
    Xb = rng.standard_normal((32, 64)).astype(np.float32)

    dag.set_input("a", Xa)
    dag.set_input("b", Xb)
    dag.register_node("na", ["a"], lambda x: x @ W1, is_linear=True, linear_matrix=W1)
    dag.register_node("nb", ["b"], lambda x: x @ W2, is_linear=True, linear_matrix=W2)
    dag.register_node("out", ["na", "nb"], lambda u, v: u + v)
    dag.execute_dirty()

    Xa2 = Xa.copy()
    Xa2[0:2] += 1.0
    dag.set_input("a", Xa2)
    res, rep = dag.execute_dirty()
    assert "nb" in rep.reused_nodes
    assert "na" in rep.sparse_delta_nodes
    np.testing.assert_allclose(res["out"], (Xa2 @ W1) + (Xb @ W2), rtol=1e-4, atol=1e-4)

    ring = LockFreeSPSCRingBuffer(capacity_pow2=8)
    assert ring.try_push(42) is True
    ok, val = ring.try_pop()
    assert ok is True and val == 42

    items = [np.ones((16, 16), dtype=np.float32) * i for i in range(6)]
    outs, _ = AsyncPipelineRunner.run_overlapped(items, lambda a: a + 1.0, lambda a: float(np.sum(a)))
    assert len(outs) == 6

    topo = HybridTopologyManager().topology
    assert topo.logical_threads >= 1

    pacer = ThermalAwarePacer()
    adj = pacer.observe_step(1.5)
    assert adj.baseline_latency_ms > 0.0

    sched = HeterogeneousScheduler()
    A = rng.standard_normal((128, 128)).astype(np.float32)
    B = rng.standard_normal((128, 128)).astype(np.float32)
    C, hrep = sched.execute_gemm(A, B, mode="CPU_ONLY")
    np.testing.assert_allclose(C, A @ B, rtol=1e-4, atol=1e-4)
    assert hrep.gflops > 0.0
    sched.shutdown()

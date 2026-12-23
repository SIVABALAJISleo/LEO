"""
tests/test_leo_native_core.py
Verification suite for the compiled leo_native_core C++20/AVX2/OpenMP engine.
Zero mocks, zero skipped math checks.
"""

from __future__ import annotations

import numpy as np
import pytest

import leo_native_core as core
from leo_native_core.build import build


@pytest.fixture(scope="module", autouse=True)
def ensure_built():
    if not core.is_available():
        build(force=False)
    assert core.is_available(), f"leo_native_core failed to load: {core.get_load_error()}"


def test_cpuid_and_isa_flags():
    info = core.cpu_info()
    assert info["abi_version"] == 1
    assert isinstance(info["cpu_brand"], str) and len(info["cpu_brand"]) > 4
    assert info["logical_threads"] >= 1
    assert info["avx2"] is True
    assert info["popcnt"] is True
    assert info["fma3"] is True
    assert info["f16c"] is True


@pytest.mark.parametrize("sparsity", [0.0, 0.85, 0.96])
def test_ternary_lut_vpshufb_exact_zero_error(sparsity: float):
    rng = np.random.default_rng(42)
    M, K = 1024, 512
    w = rng.choice([-1, 0, 1], size=(M, K)).astype(np.int8)
    packed = core.pack_ternary_tile_major(w)
    assert packed.ctypes.data % 64 == 0

    x = rng.integers(-500, 501, size=(K,), dtype=np.int16)
    if sparsity > 0.0:
        mask = rng.random(K) < sparsity
        x[mask] = 0

    y, active_g, skipped_g = core.ternary_lut_gemv_i16(packed, x, accumulate=False)
    ref = w.astype(np.int64) @ x.astype(np.int64)
    assert np.array_equal(y.astype(np.int64), ref), "Non-zero integer error in VPSHUFB ternary LUT!"
    assert active_g + skipped_g == K // 4
    if sparsity >= 0.85:
        assert skipped_g > 0


def test_ternary_lut_extreme_int16_overflow_free_and_accumulate():
    rng = np.random.default_rng(7)
    M, K = 512, 1024
    w = rng.choice([-1, 1], size=(M, K)).astype(np.int8)
    packed = core.pack_ternary_tile_major(w)

    x_base = rng.choice([-32768, 32767, -12000, 12000], size=(K,)).astype(np.int16)
    y0, _, _ = core.ternary_lut_gemv_i16(packed, x_base, accumulate=False)
    ref0 = w.astype(np.int64) @ x_base.astype(np.int64)
    assert np.array_equal(y0.astype(np.int64), ref0)

    delta = np.zeros((K,), dtype=np.int16)
    idx = rng.choice(K, size=32, replace=False)
    delta[idx] = rng.integers(-32768, 32768, size=32, dtype=np.int16)
    y1, active_g, skipped_g = core.ternary_lut_gemv_i16(packed, delta, out=y0.copy(), accumulate=True)
    ref1 = ref0 + (w.astype(np.int64) @ delta.astype(np.int64))
    assert np.array_equal(y1.astype(np.int64), ref1)
    assert active_g <= 32
    assert skipped_g >= (K // 4) - 32


def test_ternary_tmac_2bit_rowmajor_f32_exact():
    rng = np.random.default_rng(123)
    M, K = 256, 512
    w = rng.choice([-1, 0, 1], size=(M, K)).astype(np.int8)
    scales = rng.uniform(0.25, 2.5, size=(M,)).astype(np.float32)
    x = rng.standard_normal(K).astype(np.float32)

    code = (w + 1).astype(np.uint8)
    packed = np.ascontiguousarray(
        code[:, 0::4] | (code[:, 1::4] << 2) | (code[:, 2::4] << 4) | (code[:, 3::4] << 6),
        dtype=np.uint8,
    )
    out = core.tmac_gemv_2bit_f32(packed, scales, x, M, K)
    ref = (w.astype(np.float32) @ x) * scales
    rel_err = float(np.linalg.norm(out - ref) / (np.linalg.norm(ref) + 1e-12))
    assert rel_err < 1e-5


def test_veclut_160bpw_1to16_exact_zero_error():
    rng = np.random.default_rng(99)
    M, K = 256, 125
    w = rng.choice([-1, 0, 1], size=(M, K)).astype(np.int8)
    x = rng.integers(-100, 101, size=(K, 16), dtype=np.int16)

    codes = core.pack_veclut_160bpw(w)
    assert int(codes.max()) <= 242
    lut = core.veclut_build_lut16(x)
    out = core.veclut_1to16_gemm_i32(codes, lut)
    ref = w.astype(np.int64) @ x.astype(np.int64)
    assert np.array_equal(out.astype(np.int64), ref)


def test_int8_gemv_exact_zero_error():
    rng = np.random.default_rng(55)
    M, K = 256, 512
    x = rng.integers(0, 256, size=(K,), dtype=np.uint8)
    w = rng.integers(-128, 128, size=(M, K), dtype=np.int8)
    out, used_vnni = core.int8_gemv(x, w)
    ref = w.astype(np.int64) @ x.astype(np.int64)
    assert np.array_equal(out.astype(np.int64), ref)
    assert used_vnni == core.cpu_info()["avx_vnni"]


def test_vsa_primitives_bind_permute_bundle_query():
    rng = np.random.default_rng(2026)
    nq = 160  # 10,240 bits
    a = rng.integers(0, np.iinfo(np.uint64).max, size=(nq,), dtype=np.uint64)
    b = rng.integers(0, np.iinfo(np.uint64).max, size=(nq,), dtype=np.uint64)

    bound = core.vsa_bind_xor(a, b)
    assert np.array_equal(core.vsa_bind_xor(bound, b), a)  # self-inverse XOR bind

    # Exact cyclic shift roundtrip across word boundaries
    rot = core.vsa_permute_rotl(a, 137)
    unrot = core.vsa_permute_rotl(rot, -137)
    assert np.array_equal(unrot, a)

    # Exact Hamming parity vs Python reference
    d_native = core.vsa_hamming(a, b)
    d_ref = sum(int(x).bit_count() for x in np.bitwise_xor(a, b))
    assert d_native == d_ref

    # Majority bundling retains similarity to all members
    vecs = rng.integers(0, np.iinfo(np.uint64).max, size=(5, nq), dtype=np.uint64)
    bundle = core.vsa_bundle_majority(vecs)
    total_bits = nq * 64
    for v in vecs:
        assert core.vsa_hamming(bundle, v) < int(total_bits * 0.42)

    # Associative top-1 query finds exact nearest hypervector
    bank = rng.integers(0, np.iinfo(np.uint64).max, size=(128, nq), dtype=np.uint64)
    target_idx = 73
    noisy = bank[target_idx].copy()
    noisy[:5] ^= np.uint64(0xFFFF)  # flip 80 bits out of 10,240
    best_idx, best_dist = core.vsa_query_top1(noisy, bank)
    assert best_idx == target_idx
    assert best_dist == 80


def test_dirty_dag_exact_parity_and_symbolic_early_exit():
    rng = np.random.default_rng(314)
    n_inputs = 32
    dim = 64
    dag_dirty = core.LeoDirtyDAG(max_nodes=160, block_dim=dim)
    dag_full = core.LeoDirtyDAG(max_nodes=160, block_dim=dim)

    def build_same(d: core.LeoDirtyDAG):
        inputs = []
        outputs = []
        for _ in range(n_inputs):
            x = rng.uniform(-2.0, 2.0, size=(dim,)).astype(np.float32)
            i_id = d.add_node(core.DAG_OP_INPUT, init_data=x)
            s_id = d.add_node(core.DAG_OP_SCALE_BIAS, param_a=0.5, param_b=-3.0)
            c_id = d.add_node(core.DAG_OP_CLAMP_RELU, param_a=0.0, param_b=10.0)
            d.add_edge(i_id, s_id)
            d.add_edge(s_id, c_id)
            inputs.append((i_id, x))
            outputs.append(c_id)
        const_id = d.add_node(core.DAG_OP_CONST_SHORT, param_a=7.0)
        d.finalize()
        return inputs, outputs, const_id

    in_d, out_d, _ = build_same(dag_dirty)
    in_f, out_f, _ = build_same(dag_full)

    dag_dirty.step_dirty()
    dag_full.step_full_baseline()

    # Unchanged input update must NOT trigger dirty propagation
    changed = dag_dirty.update_input(in_d[0][0], in_d[0][1])
    assert changed is False
    stats_noop = dag_dirty.step_dirty()
    assert stats_noop["evaluated"] == 0

    # Mutate only 1 of 32 subgraphs -> O(Delta) update
    new_x = np.full((dim,), -10.0, dtype=np.float32)  # provably <= clamp threshold after scale_bias
    assert dag_dirty.update_input(in_d[3][0], new_x) is True
    assert dag_full.update_input(in_f[3][0], new_x) is True

    stats = dag_dirty.step_dirty()
    full_evals = dag_full.step_full_baseline()

    assert stats["evaluated"] <= 2
    assert stats["symbolic_exits"] >= 1  # CLAMP_RELU provably all-zero short-circuited
    assert stats["skipped"] > n_inputs * 2
    assert full_evals > stats["evaluated"] * 10

    for od, of in zip(out_d, out_f):
        assert np.array_equal(dag_dirty.get_state(od), dag_full.get_state(of))

    dag_dirty.close()
    dag_full.close()


def test_entropy_gated_delta_packer_roundtrip():
    rng = np.random.default_rng(100)
    n = 4096
    pred = rng.integers(-1000, 1000, size=(n,), dtype=np.int32)

    # Case 1: Sparse predictable delta (98% zero residual) -> must compress losslessly
    curr_sparse = pred.copy()
    mut = rng.choice(n, size=80, replace=False)
    curr_sparse[mut] += rng.integers(-50, 51, size=80, dtype=np.int32)
    packed_s, mode_s, ent_s = core.delta_pack_i32(curr_sparse, pred, entropy_threshold=0.85)
    assert mode_s == "RLE_ZIGZAG_VARINT"
    assert len(packed_s) < n * 4 // 10
    assert ent_s < 0.85
    unpacked_s = core.delta_unpack_i32(packed_s, pred)
    assert np.array_equal(unpacked_s, curr_sparse)

    # Case 2: High-entropy incompressible residual -> entropy gate bypasses compression
    curr_noise = rng.integers(np.iinfo(np.int32).min, np.iinfo(np.int32).max, size=(n,), dtype=np.int32)
    packed_n, mode_n, ent_n = core.delta_pack_i32(curr_noise, pred, entropy_threshold=0.85)
    assert mode_n == "RAW_BYPASS"
    assert ent_n > 0.85
    unpacked_n = core.delta_unpack_i32(packed_n, pred)
    assert np.array_equal(unpacked_n, curr_noise)


def test_utility_kernels_bilateral_mezo_fwht():
    rng = np.random.default_rng(2025)
    img = rng.uniform(0.0, 1.0, size=(64, 64)).astype(np.float32)
    out = core.bilateral_3x3_f32(img, sigma_r_sq=0.05)
    assert out.shape == img.shape
    assert np.isfinite(out).all()
    assert float(np.std(out)) <= float(np.std(img)) + 1e-5

    # FWHT involution: H(H(x)) == n * x
    vec = rng.standard_normal(1024).astype(np.float32)
    orig = vec.copy()
    core.fwht_f32(vec)
    core.fwht_f32(vec)
    assert np.allclose(vec, orig * 1024.0, rtol=1e-4, atol=1e-3)

    # MeZo reversible perturbation: +scale then -scale restores weights
    w = rng.standard_normal(4096).astype(np.float32)
    w0 = w.copy()
    core.mezo_perturb_f32(w, seed=999, scale=0.01)
    assert not np.array_equal(w, w0)
    core.mezo_perturb_f32(w, seed=999, scale=-0.01)
    assert np.allclose(w, w0, atol=1e-6)


def test_lmul_dual_safeguard_and_accuracy():
    x = np.array([0.0, -0.0, 1e-40, 1.0, 1.5, -2.0, 1e25, 3.0], dtype=np.float32)
    y = np.array([5.0, 2.0, 1.0, 1.0, 1.5, 4.0, 1e25, -0.5], dtype=np.float32)
    out = core.lmul_f32(x, y)
    assert out[0] == 0.0 and out[1] == 0.0 and out[2] == 0.0  # zero/subnormal safeguarded
    assert np.isfinite(out[6])  # overflow clamped cleanly to FLT_MAX
    assert np.isclose(out[3], 1.0625, rtol=1e-4)  # 1.0 * 1.0 with l=2^-4
    assert np.isclose(out[4], 2.125, rtol=1e-4)   # 1.5 * 1.5 = 2.25 -> ~2.125 (-5.5%)
    assert np.isclose(out[5], -8.5, rtol=1e-4)    # sign preserved
    assert np.isclose(out[7], -1.5625, rtol=1e-4)    # -(1 + 0.5 + 0 + 2^-4) * 2^0


def test_kv_fwht_polar_qjl_and_entropy_bypass():
    rng = np.random.default_rng(2026)
    dim = 128
    # Structured low-entropy vector -> compresses cleanly
    base = np.repeat(rng.choice([-1.0, -0.5, 0.0, 0.5, 1.0], size=(8,)).astype(np.float32), dim // 8)
    enc = core.kv_qjl_encode(base, entropy_threshold=0.85)
    assert enc["mode"] == "FWHT_POLAR_QJL"

    # Build rotated query using same Rademacher + FWHT / sqrt(d)
    q = rng.standard_normal(dim).astype(np.float32)
    q_rot = np.empty_like(q)
    for i in range(dim):
        st = (0x51A7C0DE20261222 ^ (i * 0x9E3779B97F4A7C15)) & 0xFFFFFFFFFFFFFFFF
        st = (st + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = ((st ^ (st >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        z = (z ^ (z >> 31)) & 0xFFFFFFFFFFFFFFFF
        q_rot[i] = q[i] * (1.0 if (z & 1) else -1.0)
    core.fwht_f32(q_rot)
    q_rot /= np.sqrt(float(dim))

    approx = core.kv_qjl_dot(q_rot, enc)
    exact = float(np.dot(q, base))
    assert abs(approx - exact) / (abs(exact) + 1e-6) < 0.05

    # High-entropy random float bytes trigger ENTROPY_BYPASS_EXACT
    noise = rng.standard_normal(dim).astype(np.float32)
    enc_n = core.kv_qjl_encode(noise, entropy_threshold=0.50)
    assert enc_n["mode"] == "ENTROPY_BYPASS_EXACT"


def test_suffix_drafter_and_ema_breakeven_gate():
    tokens = np.array([10, 20, 30, 40, 50, 99, 10, 20, 30], dtype=np.int32)
    drafts, match_len = core.suffix_draft(tokens, max_ctx=6, draft_k=3)
    assert match_len == 3
    assert drafts.tolist() == [40, 50, 99]

    ema, enabled = core.suffix_update_ema(0.8, accepted=0, proposed=4, decay=0.5, min_alpha_breakeven=0.55)
    assert ema < 0.55 and enabled is False
    ema2, enabled2 = core.suffix_update_ema(0.5, accepted=4, proposed=4, decay=0.5, min_alpha_breakeven=0.55)
    assert ema2 >= 0.55 and enabled2 is True


def test_engram_lookup_confidence_gate():
    cap, dim = 64, 8
    keys = np.zeros((cap,), dtype=np.uint64)
    confs = np.zeros((cap,), dtype=np.float32)
    vals = np.zeros((cap, dim), dtype=np.float32)
    t_hi = np.array([1, 2, 3, 4], dtype=np.int32)
    t_lo = np.array([5, 6, 7, 8], dtype=np.int32)
    h_hi = core.engram_hash_ngram(t_hi)
    h_lo = core.engram_hash_ngram(t_lo)
    s_hi = h_hi % cap
    s_lo = h_lo % cap
    if s_lo == s_hi:
        s_lo = (s_lo + 1) % cap
    keys[s_hi] = h_hi; confs[s_hi] = 0.94; vals[s_hi] = np.arange(dim, dtype=np.float32)
    keys[s_lo] = h_lo; confs[s_lo] = 0.42; vals[s_lo] = np.ones(dim, dtype=np.float32)

    hit, c, v = core.engram_lookup(h_hi, keys, confs, vals, conf_threshold=0.85)
    assert hit is True and c > 0.85 and np.array_equal(v, vals[s_hi])
    hit_lo, c_lo, v_lo = core.engram_lookup(h_lo, keys, confs, vals, conf_threshold=0.85)
    assert hit_lo is False and v_lo is None and np.isclose(c_lo, 0.42)


def test_mpo_contract2_exact_vs_materialized():
    rng = np.random.default_rng(77)
    o0, i0, r, o1, i1 = 4, 8, 3, 6, 16
    c0 = rng.standard_normal((o0, i0, r)).astype(np.float32)
    c1 = rng.standard_normal((r, o1, i1)).astype(np.float32)
    x = rng.standard_normal((i0, i1)).astype(np.float32)

    y_mpo = core.mpo_contract2_f32(c0, c1, x)
    # Materialized reference W[a,c,b,d] = sum_r c0[a,b,r]*c1[r,c,d]
    W = np.einsum("abr,rcd->acbd", c0, c1).reshape(o0 * o1, i0 * i1)
    y_ref = (W @ x.reshape(-1)).reshape(o0, o1)
    assert np.allclose(y_mpo, y_ref, rtol=1e-4, atol=1e-4)


def test_freivalds_exact_and_corruption_detection():
    rng = np.random.default_rng(88)
    A_i = rng.integers(-20, 21, size=(64, 48), dtype=np.int32)
    B_i = rng.integers(-20, 21, size=(48, 32), dtype=np.int32)
    C_i = (A_i.astype(np.int64) @ B_i.astype(np.int64)).astype(np.int32)
    assert core.freivalds_verify_i32(A_i, B_i, C_i, trials=30) is True
    C_bad = C_i.copy(); C_bad[17, 9] += 1
    assert core.freivalds_verify_i32(A_i, B_i, C_bad, trials=30) is False

    A_f = rng.standard_normal((64, 48)).astype(np.float32)
    B_f = rng.standard_normal((48, 32)).astype(np.float32)
    C_f = A_f @ B_f
    ok, rel = core.freivalds_verify_f32(A_f, B_f, C_f, trials=30, rel_tol=1e-4)
    assert ok is True and rel < 1e-4
    C_f_bad = C_f.copy(); C_f_bad[5, 5] += 0.5
    ok_bad, rel_bad = core.freivalds_verify_f32(A_f, B_f, C_f_bad, trials=30, rel_tol=1e-4)
    assert ok_bad is False and rel_bad > 1e-4


def test_kv_chunk_scorer():
    rng = np.random.default_rng(11)
    q = rng.standard_normal(64).astype(np.float32)
    cent = rng.standard_normal((128, 64)).astype(np.float32)
    scores = core.kv_score_chunks_f32(q, cent)
    ref = cent @ q
    assert np.allclose(scores, ref, rtol=1e-4, atol=1e-4)


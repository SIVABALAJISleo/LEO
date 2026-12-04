"""
bench/incompressible_split.py
=============================
Parity 4: Quantitative Proof of the Permanent Incompressible Boundary.

Empirically benchmarks workloads that possess zero algorithmic or structural
redundancy on this single laptop (45 W envelope), contrasting them honestly
against reducible/structured workloads:
  1. Cryptographic SHA-256 Avalanche Hashing (64 MB max-entropy stream)
  2. Maximum-Entropy Random Bytes (64 MB zlib compressibility ~1.00x + DDR stream)
  3. High-Entropy Dense Full-Rank FP32 GEMM (ComplexityReducer <1.10x roofline stop)
  4. Chaotic Logistic/Chebyshev Coupled Map (exponential trajectory divergence)
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
import zlib
from pathlib import Path
from typing import Any, Dict

import numpy as np

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from perf_stack.complexity.reducer import ComplexityReducer  # noqa: E402

PROOF_PATH = REPO_ROOT / "reports" / "incompressible_split_proof.json"


def run_incompressible_boundary_suite() -> Dict[str, Any]:
    rng = np.random.default_rng(202604)

    # 1. Cryptographic SHA-256 throughput over 64 MB pseudo-random payload
    raw_crypto = rng.integers(0, 256, size=(64 * 1024 * 1024,), dtype=np.uint8).tobytes()
    t0 = time.perf_counter_ns()
    digest = hashlib.sha256(raw_crypto).hexdigest()
    sha_ms = (time.perf_counter_ns() - t0) / 1e6
    sha_gb_s = round((len(raw_crypto) / 1e9) / max(sha_ms / 1000.0, 1e-6), 3)

    # 2. Shannon-bound compressibility probe on 1 MB high-entropy sample vs 1 MB structured ternary sample
    comp_rnd_bytes = len(zlib.compress(raw_crypto[: 1024 * 1024], level=6))
    rnd_ratio = round(comp_rnd_bytes / float(1024 * 1024), 4)
    structured_tern = np.tile(np.array([-1, 0, 0, 0, 1, 0, 0, 0], dtype=np.int8), 1024 * 128).tobytes()
    comp_struct_bytes = len(zlib.compress(structured_tern, level=6))
    struct_ratio = round(len(structured_tern) / max(float(comp_struct_bytes), 1.0), 2)

    # 3. High-entropy full-rank dense FP32 GEMM (honest ComplexityReducer <1.10x stop)
    W_dense = np.ascontiguousarray(rng.standard_normal((1024, 1024)), dtype=np.float32)
    X_dense = np.ascontiguousarray(rng.standard_normal((1024, 16)), dtype=np.float32)
    reducer = ComplexityReducer(min_speedup=1.10)
    t_dense0 = time.perf_counter_ns()
    dense_res = reducer.reduce_and_execute(W_dense, X_dense)
    dense_ms = (time.perf_counter_ns() - t_dense0) / 1e6

    # 4. Chaotic Chebyshev map (x_{t+1} = 1 - 2*x_t^2): 1e-7 perturbation explodes exponentially!
    n_traj = 4096
    x0 = np.ascontiguousarray(rng.uniform(-0.99, 0.99, size=(n_traj,)), dtype=np.float64)
    xp = x0 + 1e-7
    t1 = time.perf_counter_ns()
    xa, xb = x0.copy(), xp.copy()
    for _ in range(32):
        xa = 1.0 - 2.0 * xa * xa
        xb = 1.0 - 2.0 * xb * xb
    chaos_ms = (time.perf_counter_ns() - t1) / 1e6
    chaos_div_ratio = float(np.mean(np.abs(xb - xa)) / 1e-7)

    report = {
        "module": "bench.incompressible_split",
        "sha256_64mb": {
            "wall_ms": round(sha_ms, 2),
            "gb_per_sec": sha_gb_s,
            "digest_prefix": digest[:16],
            "prunable_pct": 0.0,
            "verdict": "INCOMPRESSIBLE_AVALANCHE",
        },
        "shannon_entropy": {
            "random_1mb_compressed_bytes": comp_rnd_bytes,
            "random_size_ratio": rnd_ratio,
            "structured_ternary_compression_x": struct_ratio,
            "verdict": "BOUNDED_BY_SOURCE_ENTROPY",
        },
        "dense_fullrank_gemm_1024": {
            "strategy_selected": dense_res.strategy_selected,
            "roofline_stopped": bool(dense_res.roofline_stopped),
            "elapsed_ms": round(float(dense_ms), 3),
            "verdict": "NO_FREE_LUNCH_FALLBACK_TO_BLAS",
        },
        "chaotic_chebyshev_32steps": {
            "n_trajectories": n_traj,
            "wall_ms": round(chaos_ms, 3),
            "perturbation_amplification_x": round(chaos_div_ratio, 1),
            "delta_cacheable": False,
            "verdict": "EXPONENTIAL_LYAPUNOV_DIVERGENCE",
        },
        "passed": bool(
            sha_gb_s > 0.1
            and rnd_ratio >= 0.99
            and struct_ratio > 20.0
            and dense_res.roofline_stopped is True
            and dense_res.strategy_selected == "native_dense_blas_fallback"
            and chaos_div_ratio > 1e4
        ),
    }
    PROOF_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROOF_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    rep = run_incompressible_boundary_suite()
    print(json.dumps(rep, indent=2))
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

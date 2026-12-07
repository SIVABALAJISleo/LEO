from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PQ_DIR = Path(__file__).resolve().parent
PROOF_PATH = PQ_DIR / "polyq_verified_proof.json"


def polyq_quantize_and_matmul(W: np.ndarray, X: np.ndarray, salient_frac: float = 0.02) -> Dict[str, Any]:
    """
    Partition channels by salience s_j = E[|x_j|] * ||W_{:,j}||_2:
    - Top salient_frac (2%) -> INT8
    - Remaining (98%) -> 1.60 bpw ternary
    """
    cols = W.shape[1]
    salience = np.mean(np.abs(X), axis=1) * np.linalg.norm(W, axis=0)
    sal_ratio = float(np.max(salience) / (np.median(salience) + 1e-12))

    # Self-falsification guard: flat spectrum -> route to exact BLAS
    if sal_ratio < 2.5:
        return {
            "routed_to_exact": True,
            "salience_ratio": round(sal_ratio, 3),
            "avg_bpw": 32.0,
            "output": W @ X,
        }

    k_sal = max(1, int(round(cols * salient_frac)))
    sal_idx = np.argsort(salience)[-k_sal:]
    mask_sal = np.zeros(cols, dtype=bool)
    mask_sal[sal_idx] = True
    bulk_idx = np.where(~mask_sal)[0]

    # Salient INT8
    W_sal = W[:, sal_idx]
    s_w = np.max(np.abs(W_sal)) / 127.0 + 1e-12
    W_sal_q = np.round(W_sal / s_w).astype(np.int8)
    out_sal = (W_sal_q.astype(np.float32) * s_w) @ X[sal_idx, :]

    # Bulk ternary (1.60 bpw)
    W_bulk = W[:, bulk_idx]
    scale_b = float(np.mean(np.abs(W_bulk))) + 1e-12
    W_bulk_t = np.where(np.abs(W_bulk) > 0.5 * scale_b, np.sign(W_bulk), 0.0).astype(np.float32) * scale_b
    out_bulk = W_bulk_t @ X[bulk_idx, :]

    avg_bpw = (k_sal * 8.0 + (cols - k_sal) * 1.60) / cols
    return {
        "routed_to_exact": False,
        "salience_ratio": round(sal_ratio, 3),
        "avg_bpw": round(avg_bpw, 3),
        "output": out_sal + out_bulk,
    }


def run_polyq_suite() -> Dict[str, Any]:
    rng = np.random.default_rng(173)
    rows, cols, batch = 256, 512, 16

    # Structured activation outliers (2% salient channels)
    W = (rng.standard_normal((rows, cols)) * 0.1).astype(np.float32)
    X = (rng.standard_normal((cols, batch)) * 0.2).astype(np.float32)
    X[:10, :] *= 15.0  # 2% salient outlier channels

    ref = W @ X
    t0 = time.perf_counter_ns()
    pq = polyq_quantize_and_matmul(W, X, salient_frac=0.02)
    pq_ms = (time.perf_counter_ns() - t0) / 1e6

    out = pq["output"]
    rel_l2 = float(np.linalg.norm(out - ref) / (np.linalg.norm(ref) + 1e-12))
    cos_sim = float(np.sum(out * ref) / (np.linalg.norm(out) * np.linalg.norm(ref) + 1e-12))

    # Self-falsification: flat-spectrum uniform Gaussian matrix
    W_flat = rng.standard_normal((128, 128)).astype(np.float32)
    X_flat = rng.standard_normal((128, 8)).astype(np.float32)
    flat_res = polyq_quantize_and_matmul(W_flat, X_flat, salient_frac=0.02)

    rep = {
        "module": "polyq",
        "benchmark_id": "BENCH_BREAKTHROUGH_POLYQ_FRACTIONAL",
        "avg_bpw": pq["avg_bpw"],
        "polyq_ms": round(pq_ms, 3),
        "rel_l2_err": round(rel_l2, 4),
        "cosine_sim": round(cos_sim, 5),
        "self_falsification": {
            "flat_spectrum_salience_ratio": flat_res["salience_ratio"],
            "routed_to_exact": flat_res["routed_to_exact"],
        },
        "passed": (not pq["routed_to_exact"]) and (cos_sim > 0.90) and flat_res["routed_to_exact"],
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_polyq_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

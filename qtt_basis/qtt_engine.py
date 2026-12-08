from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

QT_DIR = Path(__file__).resolve().parent
PROOF_PATH = QT_DIR / "qtt_verified_proof.json"


def qtt_decompose(vec: np.ndarray, L: int, max_chi: int = 4) -> List[np.ndarray]:
    """Fold N = 2^L vector into L-way (2 x 2 x ... x 2) QTT cores via truncated SVD."""
    cores: List[np.ndarray] = []
    cur = vec.astype(np.float64).reshape(2, -1)
    r_prev = 1
    for _ in range(L - 1):
        u, s, vt = np.linalg.svd(cur, full_matrices=False)
        chi = min(max_chi, len(s))
        cores.append(u[:, :chi].reshape(r_prev, 2, chi))
        cur = (s[:chi, None] * vt[:chi, :]).reshape(chi * 2, -1)
        r_prev = chi
    cores.append(cur.reshape(r_prev, 2, 1))
    return cores


def qtt_reconstruct(cores: List[np.ndarray]) -> np.ndarray:
    cur = cores[0].reshape(-1, cores[0].shape[2])
    for c in cores[1:]:
        r0, p, r1 = c.shape
        cur = np.einsum("ai,ipj->apj", cur, c).reshape(-1, r1)
    return cur.reshape(-1)


def run_qtt_suite() -> Dict[str, Any]:
    L = 14  # N = 16384
    N = 1 << L
    x = np.linspace(0.0, 4.0 * np.pi, N, dtype=np.float64)
    smooth = np.sin(x) + 0.5 * np.cos(2.0 * x)

    t0 = time.perf_counter_ns()
    cores = qtt_decompose(smooth, L=L, max_chi=4)
    qtt_ms = (time.perf_counter_ns() - t0) / 1e6
    rec = qtt_reconstruct(cores)
    rel_l2 = float(np.linalg.norm(rec - smooth) / (np.linalg.norm(smooth) + 1e-12))

    dense_bytes = smooth.nbytes
    qtt_bytes = sum(c.nbytes for c in cores)

    # Self-falsification: random white noise at chi=4 -> high error -> fallback to dense
    rng = np.random.default_rng(77)
    noise = rng.standard_normal(N)
    noise_cores = qtt_decompose(noise, L=L, max_chi=4)
    noise_rec = qtt_reconstruct(noise_cores)
    noise_err = float(np.linalg.norm(noise_rec - noise) / (np.linalg.norm(noise) + 1e-12))
    fallback_triggered = noise_err > 0.5

    rep = {
        "module": "qtt_basis",
        "benchmark_id": "BENCH_BREAKTHROUGH_QTT_FIELD",
        "N": N,
        "L": L,
        "max_chi": 4,
        "dense_bytes": dense_bytes,
        "qtt_bytes": qtt_bytes,
        "compression_ratio": round(dense_bytes / max(1, qtt_bytes), 2),
        "qtt_ms": round(qtt_ms, 3),
        "rel_l2_error": rel_l2,
        "self_falsification": {
            "white_noise_rel_l2_error": round(noise_err, 4),
            "fallback_to_dense": fallback_triggered,
        },
        "passed": (rel_l2 < 1e-6) and (qtt_bytes < dense_bytes) and fallback_triggered,
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_qtt_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

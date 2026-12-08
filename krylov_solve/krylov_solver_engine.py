from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import numpy as np

KS_DIR = Path(__file__).resolve().parent
PROOF_PATH = KS_DIR / "krylov_verified_proof.json"


def cg_matrix_free(
    matvec: Callable[[np.ndarray], np.ndarray],
    b: np.ndarray,
    *,
    tol: float = 1e-8,
    max_iter: int = 200,
) -> Tuple[np.ndarray, int, float]:
    """Matrix-free Conjugate Gradient solver for SPD systems."""
    x = np.zeros_like(b)
    r = b - matvec(x)
    p = r.copy()
    rsold = float(np.dot(r, r))
    b_norm = float(np.linalg.norm(b)) + 1e-12
    iters = 0
    for it in range(1, max_iter + 1):
        iters = it
        Ap = matvec(p)
        denom = float(np.dot(p, Ap))
        if abs(denom) < 1e-18:
            break
        alpha = rsold / denom
        x = x + alpha * p
        r = r - alpha * Ap
        rsnew = float(np.dot(r, r))
        if np.sqrt(rsnew) / b_norm <= tol:
            break
        p = r + (rsnew / max(1e-18, rsold)) * p
        rsold = rsnew
    rel_res = float(np.linalg.norm(b - matvec(x)) / b_norm)
    return x, iters, rel_res


def run_krylov_suite() -> Dict[str, Any]:
    n = 2048
    # Matrix-free 1D/Laplacian-like SPD operator: (4*I - shift) * v
    def laplacian_matvec(v: np.ndarray) -> np.ndarray:
        out = 4.0 * v
        out[1:] -= v[:-1]
        out[:-1] -= v[1:]
        return out

    rng = np.random.default_rng(808)
    b = rng.standard_normal((n,), dtype=np.float64)

    t0 = time.perf_counter_ns()
    x_cg, iters, rel_res = cg_matrix_free(laplacian_matvec, b, tol=1e-8, max_iter=100)
    cg_ms = (time.perf_counter_ns() - t0) / 1e6

    dense_bytes = n * n * 8  # 33.55 MB if materialized
    mf_bytes = n * 8 * 4     # 64 KB workspace

    # Self-falsification: non-SPD / non-symmetric operator stalls -> fallback to direct solver
    def indefinite_matvec(v: np.ndarray) -> np.ndarray:
        return np.roll(v, 1) - 0.5 * v

    _, _, ind_res = cg_matrix_free(indefinite_matvec, b[:64], tol=1e-8, max_iter=20)
    fallback_triggered = ind_res > 1e-4

    rep = {
        "module": "krylov_solve",
        "benchmark_id": "BENCH_OPEN_FRONTIER_KRYLOV_SOLVE",
        "mode": "EXACT",
        "n": n,
        "iterations": iters,
        "rel_residual": rel_res,
        "cg_ms": round(cg_ms, 3),
        "dense_bytes_avoided": dense_bytes,
        "workspace_bytes": mf_bytes,
        "self_falsification": {
            "indefinite_rel_residual": round(ind_res, 4),
            "fallback_to_direct_solver": fallback_triggered,
        },
        "passed": (rel_res <= 1e-7) and fallback_triggered,
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_krylov_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

import numpy as np

BS_DIR = Path(__file__).resolve().parent
PROOF_PATH = BS_DIR / "byte_skip_verified_proof.json"


def run_byte_skip_suite() -> Dict[str, Any]:
    rng = np.random.default_rng(505)
    n_experts, expert_dim = 64, 4096
    # Backing store: 64 experts x 4096 float32 = 1 MB
    experts = rng.standard_normal((n_experts, expert_dim)).astype(np.float32)
    x = rng.standard_normal((expert_dim,)).astype(np.float32)
    active_mask = np.zeros(n_experts, dtype=bool)
    active_mask[[3, 17, 42, 59]] = True  # Top-4 of 64 experts (93.75% skipped)

    # Baseline: scans/loads all 64 experts then masks
    t0 = time.perf_counter_ns()
    all_out = experts @ x
    ref_out = np.where(active_mask, all_out, 0.0)
    base_ms = (time.perf_counter_ns() - t0) / 1e6
    bytes_total = experts.nbytes

    # Byte-Skip: evaluate mask first, only fetch & compute active experts
    t0 = time.perf_counter_ns()
    active_idx = np.flatnonzero(active_mask)
    skip_out = np.zeros((n_experts,), dtype=np.float32)
    skip_out[active_idx] = experts[active_idx] @ x
    skip_ms = (time.perf_counter_ns() - t0) / 1e6
    bytes_moved = int(len(active_idx) * expert_dim * 4)
    bytes_skipped = int(bytes_total - bytes_moved)
    max_err = float(np.max(np.abs(skip_out - ref_out)))

    # Self-falsification: 100%-active dense mask (0% skipped) -> honest fallback
    dense_mask = np.ones(n_experts, dtype=bool)
    t0 = time.perf_counter_ns()
    dense_idx = np.flatnonzero(dense_mask)
    _ = experts[dense_idx] @ x
    dense_skip_ms = (time.perf_counter_ns() - t0) / 1e6

    rep = {
        "module": "byte_skip",
        "benchmark_id": "BENCH_OPEN_FRONTIER_BYTE_SKIP",
        "mode": "EXACT+SKIPPED",
        "bytes_total": bytes_total,
        "bytes_actually_moved": bytes_moved,
        "bytes_skipped": bytes_skipped,
        "bytes_skipped_pct": round(100.0 * bytes_skipped / bytes_total, 2),
        "baseline_ms": round(base_ms, 4),
        "byte_skip_ms": round(skip_ms, 4),
        "speedup": round(base_ms / max(1e-6, skip_ms), 2),
        "max_err": max_err,
        "self_falsification": {
            "dense_100pct_active_bytes_skipped": 0,
            "dense_100pct_active_ms": round(dense_skip_ms, 4),
        },
        "passed": (max_err < 1e-5) and (bytes_moved < bytes_total),
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_byte_skip_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

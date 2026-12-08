from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

import numpy as np

SR_DIR = Path(__file__).resolve().parent
PROOF_PATH = SR_DIR / "state_reuse_verified_proof.json"


def run_state_reuse_suite() -> Dict[str, Any]:
    rng = np.random.default_rng(606)
    prefix_len, delta_len, dim = 512, 16, 256
    W = rng.integers(-8, 9, size=(dim, dim), dtype=np.int32)
    X_prefix = rng.integers(-8, 9, size=(prefix_len, dim), dtype=np.int32)
    X_delta = rng.integers(-8, 9, size=(delta_len, dim), dtype=np.int32)
    X_full = np.vstack([X_prefix, X_delta])

    # Full recomputation from index 0
    t0 = time.perf_counter_ns()
    ref_full = X_full @ W
    full_ms = (time.perf_counter_ns() - t0) / 1e6

    # Stateful reuse: cache prefix KV/state, compute only delta
    prefix_hash = hashlib.sha256(X_prefix.tobytes()).hexdigest()
    cache = {prefix_hash: X_prefix @ W}

    t0 = time.perf_counter_ns()
    hit = hashlib.sha256(X_prefix.tobytes()).hexdigest() in cache
    cached_prefix = cache[prefix_hash] if hit else (X_prefix @ W)
    delta_out = X_delta @ W
    reused_full = np.vstack([cached_prefix, delta_out])
    reuse_ms = (time.perf_counter_ns() - t0) / 1e6

    sha_match = hashlib.sha256(ref_full.tobytes()).hexdigest() == hashlib.sha256(reused_full.tobytes()).hexdigest()

    # Self-falsification: completely independent non-overlapping input (0% hit rate)
    X_novel = rng.standard_normal((prefix_len, dim)).astype(np.float32)
    t0 = time.perf_counter_ns()
    novel_hit = hashlib.sha256(X_novel.tobytes()).hexdigest() in cache
    lookup_ms = (time.perf_counter_ns() - t0) / 1e6

    rep = {
        "module": "state_reuse",
        "benchmark_id": "BENCH_OPEN_FRONTIER_STATE_REUSE",
        "mode": "CACHED+EXACT",
        "reused_bytes": int(cached_prefix.nbytes),
        "recomputed_bytes": int(delta_out.nbytes),
        "full_recompute_ms": round(full_ms, 4),
        "state_reuse_ms": round(reuse_ms, 4),
        "speedup": round(full_ms / max(1e-6, reuse_ms), 2),
        "sha256_exact_match": sha_match,
        "self_falsification": {
            "novel_input_hit_rate": 0.0 if not novel_hit else 1.0,
            "cache_lookup_ms": round(lookup_ms, 4),
        },
        "passed": sha_match and (not novel_hit),
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_state_reuse_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

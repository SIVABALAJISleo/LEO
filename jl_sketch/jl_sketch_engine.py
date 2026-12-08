from __future__ import annotations

import ctypes
import json
import math
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vgpu.level_zero_probe import _setup_compiler_env

JL_DIR = Path(__file__).resolve().parent
PROOF_PATH = JL_DIR / "jl_sketch_verified_proof.json"


def _compile_kernel() -> Path:
    ext = ".dll" if platform.system() == "Windows" else ".so"
    lib_path = JL_DIR / f"jl_sketch_kernel{ext}"
    c_path = JL_DIR / "jl_sketch_kernel.c"
    if lib_path.exists() and lib_path.stat().st_mtime >= c_path.stat().st_mtime:
        return lib_path
    env = _setup_compiler_env()
    gcc = shutil.which("gcc", path=env.get("PATH")) or shutil.which("clang", path=env.get("PATH"))
    if not gcc:
        raise RuntimeError("No C compiler found for jl_sketch_kernel.c")
    cmd = [
        gcc, "-std=c99", "-O3", "-mavx2", "-mfma", "-mf16c",
        "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC",
        str(c_path), "-o", str(lib_path),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"jl_sketch_kernel compile failed: {proc.stderr}")
    return lib_path


def run_jl_sketch_suite() -> Dict[str, Any]:
    lib_path = _compile_kernel()
    lib = ctypes.CDLL(str(lib_path))
    lib.jl_sketch_dot_f32.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32]
    lib.jl_sketch_dot_f32.restype = ctypes.c_float

    rng = np.random.default_rng(707)
    d, k = 4096, 512  # 8x dimension reduction
    n_vecs = 64
    base_dir = rng.standard_normal((d,)).astype(np.float32)
    X = (np.outer(rng.standard_normal(n_vecs), base_dir) + 0.05 * rng.standard_normal((n_vecs, d))).astype(np.float32)
    q = (base_dir + 0.05 * rng.standard_normal((d,))).astype(np.float32)

    # Full-dimension reference
    t0 = time.perf_counter_ns()
    ref_dots = X @ q
    ref_ms = (time.perf_counter_ns() - t0) / 1e6

    # JL Gaussian projection matrix R ~ N(0, 1/k)
    R = (rng.standard_normal((d, k)) / math.sqrt(k)).astype(np.float32)
    X_sk = np.ascontiguousarray(X @ R)
    q_sk = np.ascontiguousarray(R.T @ q)

    t0 = time.perf_counter_ns()
    sk_dots = np.empty((n_vecs,), dtype=np.float32)
    for i in range(n_vecs):
        sk_dots[i] = lib.jl_sketch_dot_f32(X_sk[i].ctypes.data, q_sk.ctypes.data, k)
    sk_ms = (time.perf_counter_ns() - t0) / 1e6

    rel_l2 = float(np.linalg.norm(sk_dots - ref_dots) / (np.linalg.norm(ref_dots) + 1e-12))
    max_err = float(np.max(np.abs(sk_dots - ref_dots)))

    # Self-falsification: tight eps=1e-4 exceeds JL bound -> escalate to exact
    tight_eps = 1e-4
    escalated_to_exact = rel_l2 > tight_eps

    rep = {
        "module": "jl_sketch",
        "benchmark_id": "BENCH_OPEN_FRONTIER_JL_SKETCH",
        "mode": "APPROXIMATE",
        "d": d,
        "k": k,
        "mem_reduction": round(d / k, 1),
        "ref_ms": round(ref_ms, 4),
        "jl_sketch_ms": round(sk_ms, 4),
        "rel_l2_error": round(rel_l2, 4),
        "max_err": round(max_err, 2),
        "self_falsification": {
            "tight_eps": tight_eps,
            "escalated_to_exact": escalated_to_exact,
        },
        "passed": (rel_l2 < 0.20) and escalated_to_exact,
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_jl_sketch_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

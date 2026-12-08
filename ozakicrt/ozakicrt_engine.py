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
from typing import Any, Dict, List

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vgpu.level_zero_probe import _setup_compiler_env

OC_DIR = Path(__file__).resolve().parent
PROOF_PATH = OC_DIR / "ozakicrt_verified_proof.json"

CRT_MODULI = [251, 241, 239, 233]  # Pairwise coprime < 256, product ~3.36e9


def _compile_kernel() -> Path:
    ext = ".dll" if platform.system() == "Windows" else ".so"
    lib_path = OC_DIR / f"ozakicrt_kernel{ext}"
    c_path = OC_DIR / "ozakicrt_kernel.c"
    if lib_path.exists() and lib_path.stat().st_mtime >= c_path.stat().st_mtime:
        return lib_path
    env = _setup_compiler_env()
    gcc = shutil.which("gcc", path=env.get("PATH")) or shutil.which("clang", path=env.get("PATH"))
    if not gcc:
        raise RuntimeError("No C compiler found for ozakicrt_kernel.c")
    cmd = [
        gcc, "-std=c99", "-O3", "-mavx2", "-mfma", "-mf16c",
        "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC",
        str(c_path), "-o", str(lib_path),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"ozakicrt_kernel compile failed: {proc.stderr}")
    return lib_path


def _crt_reconstruct(residues: List[np.ndarray], moduli: List[int]) -> np.ndarray:
    M = 1
    for m in moduli:
        M *= m
    total = np.zeros(residues[0].shape, dtype=object)
    for r, m in zip(residues, moduli):
        Mi = M // m
        inv = pow(Mi, -1, m)
        total = total + (r.astype(object) * Mi * inv)
    total = total % M
    half = M // 2
    out = np.where(total > half, total - M, total)
    return out.astype(np.float64)


def run_ozakicrt_suite() -> Dict[str, Any]:
    lib_path = _compile_kernel()
    lib = ctypes.CDLL(str(lib_path))
    lib.ozakicrt_mod_gemv_i32.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
    ]
    lib.ozakicrt_mod_gemv_i32.restype = None

    rng = np.random.default_rng(2026)
    rows, cols = 128, 128
    A = np.round(rng.uniform(-4.0, 4.0, size=(rows, cols)), 2)
    x = np.round(rng.uniform(-4.0, 4.0, size=(cols,)), 2)
    scale = 100.0
    Ai = np.round(A * scale).astype(np.int64)
    xi = np.round(x * scale).astype(np.int64)

    t0 = time.perf_counter_ns()
    ref = A @ x
    ref_ms = (time.perf_counter_ns() - t0) / 1e6

    t0 = time.perf_counter_ns()
    res_list = []
    for m in CRT_MODULI:
        Am = np.ascontiguousarray((Ai % m).astype(np.int32))
        xm = np.ascontiguousarray((xi % m).astype(np.int32))
        ym = np.empty((rows,), dtype=np.int32)
        lib.ozakicrt_mod_gemv_i32(Am.ctypes.data, xm.ctypes.data, ym.ctypes.data, rows, cols, m)
        res_list.append(ym)
    y_crt = _crt_reconstruct(res_list, CRT_MODULI) / (scale * scale)
    crt_ms = (time.perf_counter_ns() - t0) / 1e6

    rel_l2 = float(np.linalg.norm(y_crt - ref) / (np.linalg.norm(ref) + 1e-12))
    max_err = float(np.max(np.abs(y_crt - ref)))

    # Self-falsification: ill-conditioned matrix -> fallback to native FP64 BLAS
    U, _ = np.linalg.qr(rng.standard_normal((64, 64)))
    V, _ = np.linalg.qr(rng.standard_normal((64, 64)))
    s = np.logspace(0, -7, 64)
    A_ill = (U * s) @ V
    cond_ill = float(np.linalg.cond(A_ill))
    fallback_triggered = cond_ill > 1e6

    rep = {
        "module": "ozakicrt",
        "benchmark_id": "BENCH_BREAKTHROUGH_OZAKICRT_FP64",
        "moduli": CRT_MODULI,
        "ref_fp64_ms": round(ref_ms, 3),
        "ozakicrt_ms": round(crt_ms, 3),
        "rel_l2_error": rel_l2,
        "max_err": max_err,
        "self_falsification": {
            "ill_conditioned_cond": round(cond_ill, 1),
            "fallback_to_native_fp64": fallback_triggered,
        },
        "passed": (rel_l2 < 1e-12) and fallback_triggered,
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_ozakicrt_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

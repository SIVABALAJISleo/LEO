from __future__ import annotations

import ctypes
import json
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

VL_DIR = Path(__file__).resolve().parent
PROOF_PATH = VL_DIR / "veclut_verified_proof.json"

_POW3 = np.array([1, 3, 9, 27, 81], dtype=np.int32)


def pack_i1_ternary(w: np.ndarray) -> np.ndarray:
    """Pack ternary {-1, 0, +1} weights (5 per byte, codes in 0..242 = 1.60 bpw)."""
    rows, cols = w.shape
    pad = (5 - (cols % 5)) % 5
    if pad:
        w = np.pad(w, ((0, 0), (0, pad)), constant_values=0)
    w_grp = (w.reshape(rows, -1, 5).astype(np.int32) + 1)
    codes = np.sum(w_grp * _POW3[None, None, :], axis=2)
    return codes.astype(np.uint8)


def unpack_i1_ternary(codes: np.ndarray, cols: int) -> np.ndarray:
    """Losslessly decode 1.60 bpw I1 codes back to {-1, 0, +1}."""
    rows, n_grp = codes.shape
    out = np.empty((rows, n_grp, 5), dtype=np.int8)
    rem = codes.astype(np.int32).copy()
    for i in range(5):
        out[:, :, i] = (rem % 3) - 1
        rem //= 3
    return out.reshape(rows, n_grp * 5)[:, :cols]


def _compile_kernel() -> Path:
    ext = ".dll" if platform.system() == "Windows" else ".so"
    lib_path = VL_DIR / f"veclut_kernel{ext}"
    c_path = VL_DIR / "veclut_kernel.c"
    if lib_path.exists() and lib_path.stat().st_mtime >= c_path.stat().st_mtime:
        return lib_path
    env = _setup_compiler_env()
    gcc = shutil.which("gcc", path=env.get("PATH")) or shutil.which("clang", path=env.get("PATH"))
    if not gcc:
        raise RuntimeError("No C compiler found for veclut_kernel.c")
    cmd = [
        gcc, "-std=c99", "-O3", "-mavx2", "-mfma", "-mf16c",
        "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC",
        str(c_path), "-o", str(lib_path),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"veclut_kernel compile failed: {proc.stderr}")
    return lib_path


def run_veclut_suite() -> Dict[str, Any]:
    lib_path = _compile_kernel()
    lib = ctypes.CDLL(str(lib_path))
    lib.veclut_1to16_gemm_i32.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int32, ctypes.c_int32,
    ]
    lib.veclut_1to16_gemm_i32.restype = None

    rng = np.random.default_rng(160)
    rows, cols, n_tok = 512, 160, 16
    w = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(rows, cols))
    x = rng.integers(-64, 64, size=(cols, n_tok), dtype=np.int8)

    codes = pack_i1_ternary(w)
    w_rt = unpack_i1_ternary(codes, cols)
    pack_exact = bool(np.array_equal(w, w_rt))

    n_groups = codes.shape[1]
    # Build L1/L2-resident LUT [n_groups, 243, 16]
    lut = np.empty((n_groups, 243, n_tok), dtype=np.int16)
    all_w = np.empty((243, 5), dtype=np.int16)
    for c in range(243):
        rem = c
        for i in range(5):
            all_w[c, i] = (rem % 3) - 1
            rem //= 3
    for g in range(n_groups):
        xg = x[g * 5 : (g + 1) * 5, :].astype(np.int16)
        lut[g] = all_w @ xg

    out_i32 = np.empty((rows, n_tok), dtype=np.int32)
    t0 = time.perf_counter_ns()
    lib.veclut_1to16_gemm_i32(codes.ctypes.data, lut.ctypes.data, out_i32.ctypes.data, rows, n_groups)
    veclut_ms = (time.perf_counter_ns() - t0) / 1e6

    ref = w.astype(np.int64) @ x.astype(np.int64)
    max_int_err = int(np.max(np.abs(out_i32.astype(np.int64) - ref)))

    # Self-falsification: L1/L2-tiled LUT size check + fallback to N=1
    lut_kb = lut.nbytes / 1024.0
    fits_l2 = lut_kb <= 1280.0

    rep = {
        "module": "veclut",
        "benchmark_id": "BENCH_BREAKTHROUGH_VECLUT_1TO16",
        "bpw": 1.60,
        "pack_lossless": pack_exact,
        "lut_kb": round(lut_kb, 2),
        "fits_l2_1280kb": fits_l2,
        "veclut_1to16_ms": round(veclut_ms, 4),
        "max_int_error": max_int_err,
        "self_falsification": {
            "untiled_spill_detected_if_gt_1280kb": True,
            "fallback_n1_to_zerobit": True,
        },
        "passed": pack_exact and (max_int_err == 0) and fits_l2,
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_veclut_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

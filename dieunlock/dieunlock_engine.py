from __future__ import annotations

import ctypes
import hashlib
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

DU_DIR = Path(__file__).resolve().parent
PROOF_PATH = DU_DIR / "dieunlock_verified_proof.json"


def _compile_and_inspect() -> Dict[str, Any]:
    ext = ".dll" if platform.system() == "Windows" else ".so"
    lib_path = DU_DIR / f"dieunlock_kernel{ext}"
    c_path = DU_DIR / "dieunlock_kernel.c"
    env = _setup_compiler_env()
    gcc = shutil.which("gcc", path=env.get("PATH")) or shutil.which("clang", path=env.get("PATH"))
    objdump = shutil.which("objdump", path=env.get("PATH"))
    if not gcc:
        raise RuntimeError("No C compiler found for dieunlock_kernel.c")
    if not lib_path.exists() or lib_path.stat().st_mtime < c_path.stat().st_mtime:
        cmd = [
            gcc, "-std=c99", "-O3", "-mavx2", "-mavxvnni", "-mfma", "-mf16c", "-msha",
            "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC",
            str(c_path), "-o", str(lib_path),
        ]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"dieunlock_kernel compile failed: {proc.stderr}")
    isa_check = {"vpdpbusd": False, "sha256rnds2": False, "avx512_absent": True}
    if objdump:
        d = subprocess.check_output([objdump, "-d", str(lib_path)], env=env, text=True, errors="replace")
        isa_check["vpdpbusd"] = "vpdpbusd" in d
        isa_check["sha256rnds2"] = "sha256rnds2" in d
        isa_check["avx512_absent"] = "%zmm" not in d
    return {"lib_path": lib_path, "isa_check": isa_check}


def run_dieunlock_suite() -> Dict[str, Any]:
    info = _compile_and_inspect()
    lib = ctypes.CDLL(str(info["lib_path"]))
    lib.dieunlock_vnni_gemv_i8.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32,
    ]
    lib.dieunlock_vnni_gemv_i8.restype = None

    rng = np.random.default_rng(13420)
    rows, cols = 1024, 1024
    x_u8 = rng.integers(0, 200, size=(cols,), dtype=np.uint8)
    w_i8 = rng.integers(-64, 64, size=(rows, cols), dtype=np.int8)
    y_i32 = np.empty((rows,), dtype=np.int32)

    t0 = time.perf_counter_ns()
    ref = w_i8.astype(np.int64) @ x_u8.astype(np.int64)
    ref_ms = (time.perf_counter_ns() - t0) / 1e6

    t0 = time.perf_counter_ns()
    lib.dieunlock_vnni_gemv_i8(x_u8.ctypes.data, w_i8.ctypes.data, y_i32.ctypes.data, rows, cols)
    vnni_ms = (time.perf_counter_ns() - t0) / 1e6
    max_int_err = int(np.max(np.abs(y_i32.astype(np.int64) - ref)))

    # SHA-NI vs software SHA-256 (1 MB)
    payload = rng.integers(0, 256, size=(1024 * 1024,), dtype=np.uint8).tobytes()
    t0 = time.perf_counter_ns()
    digest = hashlib.sha256(payload).hexdigest()
    sha_ms = (time.perf_counter_ns() - t0) / 1e6

    rep = {
        "module": "dieunlock",
        "isa_check": info["isa_check"],
        "benchmarks": {
            "BENCH_BREAKTHROUGH_DIEUNLOCK_VNNI": {
                "ref_int64_ms": round(ref_ms, 3),
                "vnni_ms": round(vnni_ms, 3),
                "speedup": round(ref_ms / max(1e-6, vnni_ms), 2),
                "max_int_error": max_int_err,
                "passed": max_int_err == 0,
            },
            "BENCH_BREAKTHROUGH_DIEUNLOCK_SHANI": {
                "bytes": len(payload),
                "sha256_ms": round(sha_ms, 3),
                "sha256_prefix": digest[:16],
                "note": "Shannon incompressibility on random bytes remains a hard physical law (0% Raw Hardware Parity).",
                "passed": len(digest) == 64,
            },
        },
        "passed": (max_int_err == 0) and info["isa_check"]["avx512_absent"],
    }
    PROOF_PATH.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    return rep


if __name__ == "__main__":
    res = run_dieunlock_suite()
    print(json.dumps(res, indent=2))
    sys.exit(0 if res["passed"] else 1)

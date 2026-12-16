"""
core/bandwidth_collapse/native_bridge.py
========================================
Cross-compiler builder & ctypes ABI bridge for Pillar 2 AVX2/FMA/VPSHUFB kernels.
Supports MSVC (cl.exe), MinGW/GCC (g++), Clang (clang++), and python-packaged ziglang (zig c++).
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

_DIR = Path(__file__).resolve().parent
_C_SRC = _DIR / "lut_kernels.c"


def _lib_path() -> Path:
    sys_name = platform.system()
    if sys_name == "Windows":
        return _DIR / "lut_kernels.dll"
    if sys_name == "Darwin":
        return _DIR / "liblut_kernels.dylib"
    return _DIR / "liblut_kernels.so"


def find_cpp_compiler() -> Tuple[Optional[str], Optional[str]]:
    """Locate a C++ compiler capable of AVX2/FMA intrinsics on this host."""
    repo_root = _DIR.parent.parent
    local_gpp = repo_root / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin" / "g++.exe"
    if local_gpp.exists():
        return "g++", str(local_gpp)

    for exe, kind in (("g++", "g++"), ("clang++", "clang++"), ("cl.exe", "msvc"), ("cl", "msvc")):
        found = shutil.which(exe)
        if found and not found.lower().endswith(".cpl"):
            return kind, found

    if platform.system() == "Windows":
        for cand in (
            r"C:\Program Files\LLVM\bin\clang++.exe",
            r"C:\msys64\ucrt64\bin\g++.exe",
            r"C:\msys64\mingw64\bin\g++.exe",
        ):
            if os.path.exists(cand):
                return ("clang++" if "clang" in cand.lower() else "g++"), cand

    if importlib.util.find_spec("ziglang") is not None:
        import ziglang
        zig_bin = Path(ziglang.__file__).resolve().parent / ("zig.exe" if platform.system() == "Windows" else "zig")
        if zig_bin.exists():
            return "zig_cpp", str(zig_bin)
        return "zig_cpp", sys.executable

    return None, None


def build_lut_kernels(force: bool = False) -> Dict[str, Any]:
    """Compile core/bandwidth_collapse/lut_kernels.cpp if missing or stale."""
    out_bin = _lib_path()
    if (
        not force
        and out_bin.exists()
        and _C_SRC.exists()
        and out_bin.stat().st_mtime >= _C_SRC.stat().st_mtime
    ):
        return {
            "success": True,
            "binary_path": str(out_bin),
            "compiler": "cached",
            "rebuilt": False,
        }

    c_kind, c_path = find_cpp_compiler()
    if not c_kind or not c_path:
        return {
            "success": out_bin.exists(),
            "binary_path": str(out_bin) if out_bin.exists() else None,
            "compiler": None,
            "error": "No C++ compiler found (g++, clang++, cl.exe, or ziglang).",
        }

    if c_kind in ("g++", "clang++"):
        cmd = [
            c_path,
            "-std=c99",
            "-O3",
            "-mavx2",
            "-mfma",
            "-mpopcnt",
            "-shared",
            "-fPIC",
            str(_C_SRC),
            "-o",
            str(out_bin),
        ]
        if platform.system() != "Windows":
            cmd.append("-lpthread")
    elif c_kind == "zig_cpp":
        prefix = [c_path, "cc"] if c_path.endswith(("zig", "zig.exe")) else [c_path, "-m", "ziglang", "cc"]
        cmd = [
            *prefix,
            "-std=c99",
            "-O3",
            "-mavx2",
            "-mfma",
            "-mpopcnt",
            "-shared",
            str(_C_SRC),
            "-o",
            str(out_bin),
        ]
    else:
        cmd = [
            c_path,
            "/O2",
            "/arch:AVX2",
            "/LD",
            str(_C_SRC),
            f"/Fe:{out_bin}",
            f"/Fo:{_DIR / 'lut_kernels.obj'}",
        ]

    env = os.environ.copy()
    if c_kind != "zig_cpp":
        c_dir = os.path.dirname(os.path.abspath(c_path))
        env["PATH"] = c_dir + os.pathsep + env.get("PATH", "")

    proc = subprocess.run(cmd, cwd=str(_DIR), env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        return {
            "success": False,
            "binary_path": None,
            "compiler": c_kind,
            "error": f"{proc.stderr}\n{proc.stdout}".strip(),
        }

    return {
        "success": out_bin.exists(),
        "binary_path": str(out_bin),
        "compiler": c_kind,
        "rebuilt": True,
    }


class BandwidthCollapseNative:
    """Thin zero-copy ctypes interface to compiled lut_kernels shared library."""

    def __init__(self, auto_build: bool = True) -> None:
        self.lib: Optional[ctypes.CDLL] = None
        self.compiler_used: Optional[str] = None
        if auto_build:
            info = build_lut_kernels(force=False)
            self.compiler_used = info.get("compiler")
        self._load()

    def _load(self) -> None:
        bin_path = _lib_path()
        if not bin_path.exists():
            return
        try:
            lib = ctypes.CDLL(str(bin_path))
            lib.leo_bc_get_pcore_count.argtypes = []
            lib.leo_bc_get_pcore_count.restype = ctypes.c_int

            lib.leo_bc_has_avx2_fma.argtypes = []
            lib.leo_bc_has_avx2_fma.restype = ctypes.c_int

            lib.leo_bc_pack_ternary_tmac_blocked.argtypes = [
                ctypes.POINTER(ctypes.c_int8),
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
                ctypes.c_size_t,
            ]
            lib.leo_bc_pack_ternary_tmac_blocked.restype = None

            lib.leo_bc_pack_int4_tmac_blocked.argtypes = [
                ctypes.POINTER(ctypes.c_int8),
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
                ctypes.c_size_t,
            ]
            lib.leo_bc_pack_int4_tmac_blocked.restype = None

            lib.leo_bc_vpshufb_ternary_gemv.argtypes = [
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_size_t,
                ctypes.c_size_t,
            ]
            lib.leo_bc_vpshufb_ternary_gemv.restype = None

            lib.leo_bc_vpshufb_int4_gemv.argtypes = [
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_size_t,
                ctypes.c_size_t,
            ]
            lib.leo_bc_vpshufb_int4_gemv.restype = None

            lib.leo_bc_sparse_tile_gemv_f32.argtypes = [
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_size_t,
                ctypes.c_size_t,
                ctypes.c_float,
            ]
            lib.leo_bc_sparse_tile_gemv_f32.restype = ctypes.c_size_t

            lib.leo_bc_shannon_entropy.argtypes = [
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
            ]
            lib.leo_bc_shannon_entropy.restype = ctypes.c_float

            lib.leo_bc_delta_encode_i16.argtypes = [
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_size_t,
                ctypes.c_float,
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.leo_bc_delta_encode_i16.restype = ctypes.c_int

            lib.leo_bc_delta_decode_i16.argtypes = [
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_int16),
                ctypes.c_size_t,
            ]
            lib.leo_bc_delta_decode_i16.restype = ctypes.c_int

            self.lib = lib
        except OSError:
            self.lib = None

    @property
    def available(self) -> bool:
        return self.lib is not None

    def pcore_count(self) -> int:
        if self.lib is None:
            return 1
        return int(self.lib.leo_bc_get_pcore_count())


_GLOBAL_BRIDGE: Optional[BandwidthCollapseNative] = None


def get_bandwidth_native() -> BandwidthCollapseNative:
    global _GLOBAL_BRIDGE
    if _GLOBAL_BRIDGE is None:
        _GLOBAL_BRIDGE = BandwidthCollapseNative(auto_build=True)
    return _GLOBAL_BRIDGE

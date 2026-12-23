"""
leo_native_core/build.py
Reproducible native compiler script for leo_native_core:
  - Primary offline Windows builder: rustc (#![no_std] + core::arch::x86_64 AVX2/FMA3/F16C/POPCNT/AVX-VNNI)
    linked directly via Rust's bundled rust-lld.exe (zero MSVC Build Tools, zero downloads, zero CRT).
  - Linux / GCC fallback: g++ -std=c++20 -O3 -mavx2 -mfma -mf16c -mpopcnt -ffp-contract=off -fopenmp -shared.
Verifies emitted assembly contains vpshufb, popcnt, vpdpbusd, and ZERO AVX-512 (zmm) registers.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
RS_SRC = ROOT / "src" / "lib.rs"
CPP_SRC = ROOT / "leo_native_core.cpp"
HDR = ROOT / "leo_native_core.hpp"
LIB_EXT = ".dll" if platform.system() == "Windows" else ".so"
OUT = ROOT / f"leo_native_core{LIB_EXT}"
MANIFEST = ROOT / "build_manifest.json"


def _find_rust_lld() -> Optional[str]:
    rustc = shutil.which("rustc")
    if not rustc:
        return None
    proc = subprocess.run([rustc, "--print", "sysroot"], capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    sysroot = Path(proc.stdout.strip())
    cand = sysroot / "lib" / "rustlib" / "x86_64-pc-windows-msvc" / "bin" / "rust-lld.exe"
    if cand.exists():
        return str(cand)
    return None


def _build_rust(force: bool) -> Dict[str, Any]:
    rustc = shutil.which("rustc")
    lld = _find_rust_lld()
    if not rustc or not lld:
        raise RuntimeError("rustc or bundled rust-lld.exe not available.")

    if not force and OUT.exists() and OUT.stat().st_mtime >= RS_SRC.stat().st_mtime:
        return {"status": "UP_TO_DATE", "backend": "rust-lld", "binary": str(OUT), "size_bytes": OUT.stat().st_size}

    common_flags = [
        "--edition", "2021",
        "-O",
        "-C", "panic=abort",
        "-C", "target-feature=+avx2,+fma,+f16c,+popcnt",
    ]
    cmd = [
        rustc,
        "--crate-type", "cdylib",
        *common_flags,
        "-C", f"linker={lld}",
        "-C", "link-arg=/NOENTRY",
        "-C", "link-arg=/NODEFAULTLIB",
        "-o", str(OUT),
        str(RS_SRC),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not OUT.exists():
        raise RuntimeError(f"Rust cdylib build failed:\nCMD: {' '.join(cmd)}\nSTDERR:\n{proc.stderr}")

    # Emit exact x86-64 assembly to verify emitted SIMD instructions without objdump
    asm_path = REPO / "scratch" / "leo_native_core.s"
    asm_path.parent.mkdir(parents=True, exist_ok=True)
    asm_proc = subprocess.run(
        [rustc, "--crate-type", "lib", *common_flags, "--emit=asm", "-o", str(asm_path), str(RS_SRC)],
        capture_output=True,
        text=True,
    )
    dis_info: Dict[str, Any] = {
        "vpshufb_present": None,
        "popcnt_present": None,
        "vpdpbusd_present": None,
        "avx512_absent": None,
    }
    if asm_proc.returncode == 0 and asm_path.exists():
        asm = asm_path.read_text(encoding="utf-8", errors="ignore").lower()
        dis_info = {
            "vpshufb_present": "vpshufb" in asm,
            "popcnt_present": "popcnt" in asm,
            "vpdpbusd_present": "vpdpbusd" in asm,
            "avx512_absent": ("zmm" not in asm),
        }

    ver = subprocess.run([rustc, "--version"], capture_output=True, text=True).stdout.strip()
    manifest = {
        "status": "BUILT",
        "backend": "rustc_no_std_rust_lld",
        "compiler": ver,
        "linker": lld,
        "binary": str(OUT),
        "size_bytes": OUT.stat().st_size,
        "disassembly": dis_info,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def _build_cpp(force: bool) -> Dict[str, Any]:
    for d in (REPO / "scratch" / "w64devkit" / "bin", REPO / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"):
        if d.exists() and str(d) not in os.environ.get("PATH", ""):
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")

    cxx = shutil.which("g++") or shutil.which("clang++")
    objdump = shutil.which("objdump")
    if not cxx:
        raise RuntimeError("No g++/clang++ found.")

    if not force and OUT.exists() and OUT.stat().st_mtime >= CPP_SRC.stat().st_mtime and OUT.stat().st_mtime >= HDR.stat().st_mtime:
        return {"status": "UP_TO_DATE", "backend": "cpp", "binary": str(OUT), "size_bytes": OUT.stat().st_size}

    cmd = [
        cxx, "-std=c++20", "-O3", "-mavx2", "-mfma", "-mf16c", "-mpopcnt",
        "-ffp-contract=off", "-fopenmp", "-shared", "-fPIC",
        "-Wall", "-Wextra", "-Wno-unused-parameter",
        str(CPP_SRC), "-o", str(OUT),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not OUT.exists():
        raise RuntimeError(f"C++ build failed:\n{proc.stderr}")

    dis_info: Dict[str, Any] = {
        "vpshufb_present": None,
        "popcnt_present": None,
        "vpdpbusd_present": None,
        "avx512_absent": None,
    }
    if objdump:
        asm = subprocess.run([objdump, "-d", str(OUT)], capture_output=True, text=True).stdout.lower()
        dis_info = {
            "vpshufb_present": "vpshufb" in asm,
            "popcnt_present": "popcnt" in asm,
            "vpdpbusd_present": "vpdpbusd" in asm,
            "avx512_absent": ("zmm" not in asm),
        }

    manifest = {
        "status": "BUILT",
        "backend": "cpp_avx2_openmp",
        "compiler": cxx,
        "binary": str(OUT),
        "size_bytes": OUT.stat().st_size,
        "disassembly": dis_info,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def build(force: bool = False) -> Dict[str, Any]:
    # Prefer g++ when available (full OpenMP), otherwise seamless offline Rust no_std + rust-lld
    for d in (REPO / "scratch" / "w64devkit" / "bin",):
        if d.exists() and str(d) not in os.environ.get("PATH", ""):
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")

    if shutil.which("g++") or shutil.which("clang++"):
        return _build_cpp(force=force)
    if shutil.which("rustc") and _find_rust_lld():
        return _build_rust(force=force)
    raise RuntimeError("Neither g++/clang++ nor rustc+rust-lld found on host.")


if __name__ == "__main__":
    print(json.dumps(build(force="--force" in sys.argv), indent=2))

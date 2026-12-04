"""
tests/test_leo_in_c.py
Integration tests for the standalone <200 KB C99 streaming engine (leo-in-c/leo.c).
Compiles with host GCC (or embedded w64devkit on Windows), verifies binary size < 200 KB,
multi-RAM SHA-256 bit-identical parity, LEO-BitPlane exact LM-head verification,
speculative batching parity, and fail-closed header bounds validation.
"""

from __future__ import annotations

import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LEO_DIR = REPO_ROOT / "leo-in-c"
LEO_C = LEO_DIR / "leo.c"

sys.path.insert(0, str(LEO_DIR))
from gen_test_checkpoint import generate_checkpoint  # noqa: E402


def _find_gcc() -> tuple[str | None, dict[str, str]]:
    env = os.environ.copy()
    embedded = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    if (embedded / "gcc.exe").exists():
        env["PATH"] = f"{embedded}{os.pathsep}{env.get('PATH', '')}"
        return str(embedded / "gcc.exe"), env
    gcc = shutil.which("gcc")
    return gcc, env


def _compile_leo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict[str, str]]:
    gcc, env = _find_gcc()
    if not gcc:
        pytest.skip("GCC compiler unavailable on test host")
    exe = tmp_path / ("leo.exe" if sys.platform == "win32" else "leo")
    cmd = [
        gcc,
        "-std=c99",
        "-O2",
        "-s",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-ffp-contract=off",
        "-fno-associative-math",
    ]
    mach = platform.machine().lower()
    if mach in ("x86_64", "amd64"):
        cmd += ["-mavx2", "-mf16c", "-mfma"]
    cmd += [str(LEO_C), "-o", str(exe), "-lm"]
    if sys.platform != "win32":
        cmd += ["-pthread", "-ldl"]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"GCC build failed:\n{proc.stderr}"
    return exe, env


def _parse_kv(stdout: str) -> dict[str, str]:
    out = {}
    for m in re.finditer(r"(\w+)=([^\s]+)", stdout):
        out[m.group(1)] = m.group(2)
    return out


def test_leo_in_c_binary_parity_and_bounds(tmp_path: pathlib.Path) -> None:
    exe, env = _compile_leo(tmp_path)
    assert exe.stat().st_size < 200 * 1024, f"Binary too large: {exe.stat().st_size} bytes"

    ckpt = tmp_path / "mini_moe_ckpt"
    generate_checkpoint(
        ckpt,
        hidden_size=512,
        intermediate_size=512,
        num_layers=6,
        vocab_size=4096,
        num_experts=4,
        top_k=2,
        draft_rank=8,
        seed=42,
    )

    # 1. Disk-streamed (--ram 6M < ~13 MB checkpoint) vs Scalar vs Full RAM exact SHA-256 parity
    r_avx = subprocess.run(
        [str(exe), "--model", str(ckpt), "--ram", "6M", "--steps", "4", "--verify-lm"],
        env=env, capture_output=True, text=True, check=True,
    )
    r_scl = subprocess.run(
        [str(exe), "--model", str(ckpt), "--ram", "6M", "--steps", "4", "--scalar"],
        env=env, capture_output=True, text=True, check=True,
    )
    r_full = subprocess.run(
        [str(exe), "--model", str(ckpt), "--ram", "full", "--steps", "4"],
        env=env, capture_output=True, text=True, check=True,
    )
    r_spec = subprocess.run(
        [str(exe), "--model", str(ckpt), "--ram", "6M", "--steps", "4", "--spec-k", "3"],
        env=env, capture_output=True, text=True, check=True,
    )

    kv_avx = _parse_kv(r_avx.stdout)
    kv_scl = _parse_kv(r_scl.stdout)
    kv_full = _parse_kv(r_full.stdout)
    kv_spec = _parse_kv(r_spec.stdout)

    assert kv_avx["verify_lm"] == "EXACT_MATCH"
    assert float(kv_avx["bitplane_lm_skip_pct"]) > 0.0
    assert kv_avx["token_sha256"] == kv_scl["token_sha256"]
    assert kv_avx["token_sha256"] == kv_full["token_sha256"]
    assert kv_avx["token_sha256"] == kv_spec["token_sha256"]

    # 2. Fail-closed validation on untrusted/corrupt config & truncated safetensors
    bad_cfg = tmp_path / "bad_cfg"
    bad_cfg.mkdir()
    (bad_cfg / "config.json").write_text('{"hidden_size": 7}', encoding="utf-8")
    (bad_cfg / "model.safetensors").write_bytes(b"\x02\x00\x00\x00\x00\x00\x00\x00{}")
    bad_res = subprocess.run([str(exe), "--model", str(bad_cfg)], env=env, capture_output=True)
    assert bad_res.returncode != 0

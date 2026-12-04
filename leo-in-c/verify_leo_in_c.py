#!/usr/bin/env python3
"""
leo-in-c/verify_leo_in_c.py
===========================
Pillar C End-to-End Verification:
  - Compiles leo.c (-O3 -mavx2 -mfma -mf16c -ffp-contract=off -fopenmp -lm)
  - Asserts binary < 200 KB and vpshufb in disassembly
  - Generates a >140M-parameter 8-layer, 16-expert/layer (Top-2) BitNet MoE +
    unmodified FP16 LM head self-contained .safetensors checkpoint with __metadata__
  - Verifies strict rejection on invalid/incomplete metadata (never guesses)
  - Verifies 100% byte-identical tokens across --ram 2M, --ram 16M, --ram full, and --spec 1
  - Verifies strictly lower NVMe MB read as --ram grows and >90% LM-head disk skip
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

LEO_C_DIR = Path(__file__).resolve().parent
REPO_ROOT = LEO_C_DIR.parent
if str(LEO_C_DIR) not in sys.path:
    sys.path.insert(0, str(LEO_C_DIR))

from gen_test_checkpoint import TILE_M, pack_tile_group_major  # noqa: E402

IS_WIN = platform.system() == "Windows"
BIN_PATH = LEO_C_DIR / ("leo.exe" if IS_WIN else "leo")
PROOF_OUT = LEO_C_DIR / "leo_in_c_verified_proof.json"


def _setup_compiler_env() -> Dict[str, str]:
    env = dict(os.environ)
    embedded_bin = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    if embedded_bin.exists():
        b = str(embedded_bin)
        if b not in env.get("PATH", ""):
            env["PATH"] = b + os.pathsep + env.get("PATH", "")
    return env


def build_leo_binary(env: Dict[str, str]) -> Dict[str, Any]:
    src = LEO_C_DIR / "leo.c"
    if IS_WIN and (LEO_C_DIR / "build.ps1").exists():
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(LEO_C_DIR / "build.ps1"), "-Out", str(BIN_PATH)],
            capture_output=True, text=True, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"build.ps1 failed:\n{proc.stderr}\n{proc.stdout}")
    else:
        cmd = [
            shutil.which("gcc") or shutil.which("clang") or "gcc",
            "-std=c99", "-O3", "-s", "-Wall", "-Wextra", "-Werror",
            "-ffp-contract=off", "-fno-associative-math",
            "-mavx2", "-mf16c", "-mfma", "-fopenmp",
            str(src), "-o", str(BIN_PATH), "-lm",
        ]
        if not IS_WIN:
            cmd.extend(["-pthread", "-ldl"])
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"Compilation failed:\n{proc.stderr}\n{proc.stdout}")

    bin_bytes = BIN_PATH.stat().st_size
    assert bin_bytes < 204800, f"Binary size {bin_bytes} bytes >= 200 KB limit"

    vpshufb_count = 0
    objdump_exe = shutil.which("objdump", path=env.get("PATH"))
    if objdump_exe:
        dis = subprocess.run([objdump_exe, "-d", str(BIN_PATH)], capture_output=True, text=True, env=env)
        vpshufb_count = dis.stdout.lower().count("vpshufb")
    assert vpshufb_count > 0, "Expected vpshufb instruction in disassembly"

    return {
        "binary": str(BIN_PATH),
        "size_bytes": int(bin_bytes),
        "size_kb": round(bin_bytes / 1024.0, 2),
        "under_200kb": bin_bytes < 204800,
        "vpshufb_occurrences": vpshufb_count,
    }


def _build_self_contained_safetensors(path: Path, tensors: Dict[str, np.ndarray], metadata: Dict[str, str]) -> int:
    header: Dict[str, Any] = {"__metadata__": {k: str(v) for k, v in metadata.items()}}
    blobs: List[bytes] = []
    offset = 0
    dtype_map = {
        np.dtype(np.float32): "F32",
        np.dtype(np.float16): "F16",
        np.dtype(np.uint8): "U8",
        np.dtype(np.int8): "I8",
        np.dtype(np.int32): "I32",
    }
    for name, arr in tensors.items():
        c = np.ascontiguousarray(arr)
        raw = c.tobytes()
        header[name] = {
            "dtype": dtype_map[c.dtype],
            "shape": list(c.shape),
            "data_offsets": [offset, offset + len(raw)],
        }
        blobs.append(raw)
        offset += len(raw)

    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    pad = (8 - (len(hdr_bytes) % 8)) % 8
    if pad:
        hdr_bytes += b" " * pad
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack("<Q", len(hdr_bytes)))
        f.write(hdr_bytes)
        for blob in blobs:
            f.write(blob)
    return path.stat().st_size


def generate_140m_moe_safetensors(out_path: Path) -> Dict[str, Any]:
    """
    Generate a >140M-parameter 8-layer, 16-expert/layer (Top-2) BitNet MoE +
    unmodified FP16 LM head self-contained .safetensors checkpoint.
    d_model=1024, d_ff=512, n_layers=8, n_experts=16, top_k=2, vocab=8192 -> 159.38M params.
    """
    H, I, L, V, E, K = 1024, 512, 8, 8192, 16, 2
    draft_rank = 16
    rng = np.random.default_rng(2026140)

    embed_u = rng.normal(0.0, 0.45, size=(V, draft_rank)).astype(np.float32)
    embed_p = rng.normal(0.0, 0.35, size=(draft_rank, H)).astype(np.float32)
    embed_f16 = ((embed_u @ embed_p) + rng.normal(0.0, 0.02, size=(V, H)).astype(np.float32)).astype(np.float16)

    lm_sub_u = rng.normal(0.0, 0.55, size=(V, draft_rank)).astype(np.float32)
    row_gain = (0.35 + 1.4 * (np.arange(V, dtype=np.float32) % 61 == 0).astype(np.float32))[:, None]
    lm_f16 = ((lm_sub_u * row_gain) @ embed_p + rng.normal(0.0, 0.025, size=(V, H)).astype(np.float32)).astype(np.float16)
    lm_f32 = lm_f16.astype(np.float32)

    # BitPlane q4_g32 coarse + residual norm
    nblocks = H // 32
    w_blocks = lm_f32.reshape(V, nblocks, 32)
    blk_max = np.maximum(np.max(np.abs(w_blocks), axis=2), 1e-6)
    blk_scales_f16 = (blk_max / 7.0).astype(np.float16)
    blk_scales_f32 = blk_scales_f16.astype(np.float32)
    q_signed = np.clip(np.round(w_blocks / blk_scales_f32[:, :, None]), -7, 7).astype(np.int32)
    lm_recon = (q_signed.astype(np.float32) * blk_scales_f32[:, :, None]).reshape(V, H)
    lm_res_norm = np.linalg.norm(lm_f32 - lm_recon, axis=1).astype(np.float32)
    codes = (q_signed + 7).astype(np.uint8).reshape(V, H // 2, 2)
    lm_coarse_q4 = ((codes[..., 1] << 4) | (codes[..., 0] & 0x0F)).astype(np.uint8)

    _, _, vt_svd = np.linalg.svd(lm_f32[:min(V, 2048), :], full_matrices=False)
    draft_u = vt_svd[:draft_rank, :].astype(np.float32)
    draft_v = (lm_f32 @ draft_u.T).astype(np.float32)

    tensors: Dict[str, np.ndarray] = {
        "model.embed_tokens.weight": embed_f16,
        "model.norm.weight": np.ones((H,), dtype=np.float32),
        "lm_head.weight": lm_f16,
        "lm_head.coarse_q4": lm_coarse_q4,
        "lm_head.coarse_scale": blk_scales_f16,
        "lm_head.res_norm": lm_res_norm,
        "spec.draft_u": draft_u,
        "spec.draft_v": draft_v,
    }

    logical_params = int(embed_f16.size + lm_f16.size)
    # Reuse balanced ternary prototype patterns across experts for rapid generation while keeping distinct tensors
    p_attn = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(H, H), p=[0.25, 0.50, 0.25])
    pk_attn_base = pack_tile_group_major(p_attn)
    p_up = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(I, H), p=[0.25, 0.50, 0.25])
    pk_up_base = pack_tile_group_major(p_up)
    p_dn = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(H, I), p=[0.25, 0.50, 0.25])
    pk_dn_base = pack_tile_group_major(p_dn)

    for l in range(L):
        tensors[f"layers.{l}.input_layernorm.weight"] = np.ones((H,), dtype=np.float32)
        tensors[f"layers.{l}.attn_proj.weight"] = np.roll(pk_attn_base, shift=l * 17)
        tensors[f"layers.{l}.attn_proj.scale"] = rng.uniform(0.0010, 0.0020, size=(H,)).astype(np.float32)
        tensors[f"layers.{l}.mlp.gate.weight"] = rng.normal(0.0, 0.1, size=(E, H)).astype(np.float16)
        logical_params += int(p_attn.size + E * H)
        for e in range(E):
            tensors[f"layers.{l}.mlp.experts.{e}.up.weight"] = np.roll(pk_up_base, shift=(l * 13 + e * 7))
            tensors[f"layers.{l}.mlp.experts.{e}.up.scale"] = rng.uniform(0.0008, 0.0016, size=(I,)).astype(np.float32)
            tensors[f"layers.{l}.mlp.experts.{e}.down.weight"] = np.roll(pk_dn_base, shift=(l * 11 + e * 5))
            tensors[f"layers.{l}.mlp.experts.{e}.down.scale"] = rng.uniform(0.0008, 0.0016, size=(H,)).astype(np.float32)
            logical_params += int(p_up.size + p_dn.size)

    metadata = {
        "model_type": "leo_bitnet_moe",
        "d_model": str(H),
        "d_ff": str(I),
        "n_layers": str(L),
        "n_experts": str(E),
        "top_k_experts": str(K),
        "vocab_size": str(V),
        "tile_m": str(TILE_M),
        "draft_rank": str(draft_rank),
        "rms_norm_eps": "1e-5",
    }
    file_bytes = _build_self_contained_safetensors(out_path, tensors, metadata)
    assert logical_params > 140_000_000, f"Expected >140M params, got {logical_params}"
    return {
        "path": str(out_path),
        "logical_params": logical_params,
        "file_mb": round(file_bytes / (1024.0 * 1024.0), 2),
        "layers": L,
        "experts_per_layer": E,
        "top_k": K,
        "vocab_size": V,
    }


def _run_leo(model_path: Path, extra_args: List[str], env: Dict[str, str]) -> Dict[str, Any]:
    cmd = [str(BIN_PATH), "--model", str(model_path)] + extra_args
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"leo failed ({proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    txt = proc.stdout

    def extract(pat: str, cast=str):
        m = re.search(pat, txt)
        if not m:
            raise ValueError(f"Missing pattern {pat} in output:\n{txt}")
        return cast(m.group(1))

    return {
        "cmd": " ".join(extra_args),
        "pinned_mb": extract(r"pinned_mb=([0-9.]+)", float),
        "os_peak_rss_mb": extract(r"os_peak_rss_mb=([0-9.]+)", float),
        "nvme_streamed_mb": extract(r"nvme_streamed_mb=([0-9.]+)", float),
        "elapsed_ms": extract(r"elapsed_ms=([0-9.]+)", float),
        "tok_per_sec": extract(r"tok_per_sec=([0-9.]+)", float),
        "bitplane_lm_skip_pct": extract(r"bitplane_lm_skip_pct=([0-9.]+)", float),
        "token_ids": extract(r"token_ids=\[([0-9,]+)\]", str),
        "token_sha256": extract(r"token_sha256=([0-9a-f]+)", str),
    }


def verify_all() -> Dict[str, Any]:
    env = _setup_compiler_env()
    build_info = build_leo_binary(env)

    ckpt_dir = LEO_C_DIR / "checkpoints"
    model_path = ckpt_dir / "moe_bitnet_159m.safetensors"
    bad_path = ckpt_dir / "invalid_missing_meta.safetensors"

    # Negative check: invalid .safetensors missing required __metadata__ must be rejected cleanly
    _build_self_contained_safetensors(
        bad_path,
        {"dummy": np.zeros((4,), dtype=np.float32)},
        {"note": "incomplete"},
    )
    bad_proc = subprocess.run(
        [str(BIN_PATH), "--model", str(bad_path), "--ram", "16M", "--steps", "1"],
        capture_output=True, text=True, env=env,
    )
    assert bad_proc.returncode != 0, "Expected leo to refuse incomplete __metadata__"
    bad_path.unlink(missing_ok=True)

    model_info = generate_140m_moe_safetensors(model_path)

    r_2m = _run_leo(model_path, ["--ram", "2M", "--steps", "6", "--prompt-token", "5"], env)
    r_16m = _run_leo(model_path, ["--ram", "16M", "--steps", "6", "--prompt-token", "5"], env)
    r_full = _run_leo(model_path, ["--ram", "full", "--steps", "6", "--prompt-token", "5"], env)
    r_spec = _run_leo(model_path, ["--ram", "16M", "--spec", "1", "--steps", "6", "--prompt-token", "5"], env)

    shas = {r["token_sha256"] for r in (r_2m, r_16m, r_full, r_spec)}
    toks = {r["token_ids"] for r in (r_2m, r_16m, r_full, r_spec)}
    assert len(shas) == 1 and len(toks) == 1, f"Non-identical outputs across presets: {shas} / {toks}"
    assert r_2m["nvme_streamed_mb"] > r_16m["nvme_streamed_mb"] > r_full["nvme_streamed_mb"], (
        f"Expected strictly decreasing NVMe MB read as RAM grows: "
        f"2M={r_2m['nvme_streamed_mb']}, 16M={r_16m['nvme_streamed_mb']}, full={r_full['nvme_streamed_mb']}"
    )
    assert r_2m["bitplane_lm_skip_pct"] > 90.0 and r_16m["bitplane_lm_skip_pct"] > 90.0

    # Remove bulky temp checkpoint after verification so disk stays lean
    model_path.unlink(missing_ok=True)

    proof = {
        "pillar": "Pillar_C_LEO_in_C_Out_of_Core",
        "build_info": build_info,
        "invalid_metadata_rejected": True,
        "checkpoint_tested": model_info,
        "byte_identical_all_presets": True,
        "shared_token_sha256": next(iter(shas)),
        "strictly_lower_disk_io_as_ram_grows": True,
        "lm_head_skip_pct_gt_90": True,
        "runs": {
            "ram_2M": r_2m,
            "ram_16M": r_16m,
            "ram_full": r_full,
            "ram_16M_spec_1": r_spec,
        },
        "all_verified": True,
    }
    PROOF_OUT.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return proof


def main() -> int:
    rep = verify_all()
    print(json.dumps(rep, indent=2))
    return 0 if rep["all_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

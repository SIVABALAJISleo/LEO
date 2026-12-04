#!/usr/bin/env python3
"""
leo-in-c/verify_parity.py
End-to-end verification and live benchmark suite for leo.c / leo.exe:
  1. Verifies executable byte size < 200 KB.
  2. Generates a >200 MB Sparse MoE + BitNet .safetensors checkpoint.
  3. Verifies AVX2 VPSHUFB vs --scalar deterministic bit-exact parity.
  4. Verifies 100% SHA-256 byte-identical token IDs across --ram 16M, 64M, 128M, full.
  5. Verifies LEO-BitPlane exact disk-skipping LM head vs brute-force FP16 sweep (--verify-lm).
  6. Verifies Intel UHD 48-EU OpenCL zero-copy (--igpu) parity vs CPU.
  7. Verifies lossless speculative decoding (--spec-k 4) byte-identical parity vs --spec-k 1.
  8. Verifies fail-closed bounds checks on corrupt config.json & truncated .safetensors.
  9. Probes local models/qwen2.5-0.5b-instruct-q4_k_m.gguf if present.
"""

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import os

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from gen_test_checkpoint import generate_checkpoint

EXE = ROOT / ("leo.exe" if sys.platform == "win32" else "leo")
CKPT = ROOT / "checkpoints" / "moe_bitnet_bench"


def parse_kv_output(stdout: str) -> dict:
    out = {}
    for m in re.finditer(r"(\w+)=([^\s]+)", stdout):
        out[m.group(1)] = m.group(2)
    m_tok = re.search(r"token_ids=\[([^\]]*)\]", stdout)
    if m_tok:
        out["token_ids"] = m_tok.group(1)
    return out


def run_leo(args: list, expect_fail: bool = False) -> tuple[int, str, str, dict]:
    p = subprocess.run([str(EXE)] + args, capture_output=True, text=True, check=False)
    if not expect_fail and p.returncode != 0:
        raise RuntimeError(f"Command {args} failed rc={p.returncode}\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}")
    return p.returncode, p.stdout, p.stderr, parse_kv_output(p.stdout)


def main() -> int:
    assert EXE.exists(), f"Binary not found: {EXE}"
    bin_bytes = EXE.stat().st_size
    print(f"[1] Binary size: {bin_bytes} bytes ({bin_bytes / 1024.0:.2f} KB)")
    assert bin_bytes < 200 * 1024, f"Binary exceeds 200 KB: {bin_bytes}"

    print("[2] Generating ~218 MB Sparse MoE + BitNet (BitPlane q4_g32) benchmark checkpoint...")
    info = generate_checkpoint(
        CKPT, hidden_size=1024, intermediate_size=2048,
        num_layers=16, vocab_size=16384, num_experts=8, top_k=2,
    )
    print("   Generated:", json.dumps(info))

    steps = "6"
    print("\n[3] AVX2 vs --scalar deterministic parity (and --verify-lm BitPlane vs Brute-Force)...")
    _, out_avx, _, kv_avx = run_leo(["--model", str(CKPT), "--ram", "16M", "--steps", steps, "--verify-lm"])
    _, out_scl, _, kv_scl = run_leo(["--model", str(CKPT), "--ram", "16M", "--steps", steps, "--scalar"])
    _, out_nbp, _, kv_nbp = run_leo(["--model", str(CKPT), "--ram", "16M", "--steps", steps, "--no-bitplane"])

    print(out_avx.strip())
    assert kv_avx["token_sha256"] == kv_scl["token_sha256"], "AVX2 vs Scalar SHA-256 mismatch!"
    assert kv_avx["token_sha256"] == kv_nbp["token_sha256"], "BitPlane vs No-BitPlane SHA-256 mismatch!"
    assert kv_avx["verify_lm"] == "EXACT_MATCH", f"BitPlane --verify-lm failed: {kv_avx}"
    skip_pct = float(kv_avx.get("bitplane_lm_skip_pct", "0"))
    assert skip_pct > 90.0, f"Expected BitPlane skip > 90%, got {skip_pct}%"
    print(f"   PASS: AVX2 == Scalar == No-BitPlane SHA-256 ({kv_avx['token_sha256'][:16]}...), BitPlane EXACT_MATCH (skip={skip_pct:.2f}%)")
    print(f"   No-BitPlane brute-force 16M: ms/tok={kv_nbp.get('ms_per_tok')}, nvme_read={kv_nbp.get('nvme_streamed_mb')} MB")

    print("\n[4] Multi-RAM Parity Ladder (--ram 16M | 64M | 128M | full)...")
    ladder_results = []
    baseline_sha = kv_avx["token_sha256"]
    for preset in ["16M", "64M", "128M", "full"]:
        _, sout, _, kv = run_leo(["--model", str(CKPT), "--ram", preset, "--steps", steps])
        assert kv["token_sha256"] == baseline_sha, f"Parity failure on --ram {preset}: {kv['token_sha256']} != {baseline_sha}"
        ladder_results.append({
            "ram_preset": preset,
            "pinned_mb": kv.get("pinned_mb"),
            "os_peak_rss_mb": kv.get("os_peak_rss_mb"),
            "nvme_streamed_mb": kv.get("nvme_streamed_mb"),
            "ms_per_tok": kv.get("ms_per_tok"),
            "tok_per_sec": kv.get("tok_per_sec"),
            "lm_skip_pct": kv.get("bitplane_lm_skip_pct"),
            "sha256": kv["token_sha256"],
        })
        print(f"   --ram {preset:4s} | peak_rss={kv.get('os_peak_rss_mb'):>6s} MB | "
              f"nvme_read={kv.get('nvme_streamed_mb'):>7s} MB | ms/tok={kv.get('ms_per_tok'):>7s} | "
              f"tps={kv.get('tok_per_sec'):>6s} | sha={kv['token_sha256'][:12]}... IDENTICAL")

    print("\n[5] Intel UHD 48-EU OpenCL Zero-Copy Offload (--igpu)...")
    _, out_igpu, err_igpu, kv_igpu = run_leo(["--model", str(CKPT), "--ram", "64M", "--steps", "4", "--igpu"])
    _, _, _, kv_cpu4 = run_leo(["--model", str(CKPT), "--ram", "64M", "--steps", "4"])
    assert kv_igpu["token_sha256"] == kv_cpu4["token_sha256"], "iGPU vs CPU SHA-256 mismatch!"
    print("  ", out_igpu.splitlines()[1] if len(out_igpu.splitlines()) > 1 else out_igpu)
    print(f"   PASS: iGPU SHA-256 == CPU SHA-256 ({kv_igpu['token_sha256'][:16]}...)")

    print("\n[6] Lossless Speculative Multi-Token Verification (--spec-k 4)...")
    _, out_spec, _, kv_spec = run_leo(["--model", str(CKPT), "--ram", "16M", "--steps", steps, "--spec-k", "4"])
    assert kv_spec["token_sha256"] == baseline_sha, "Spec-k 4 SHA-256 mismatch vs spec-k 1!"
    print(f"   PASS: --spec-k 4 SHA-256 == --spec-k 1 ({kv_spec['token_sha256'][:16]}...) | "
          f"disk_sweeps={kv_spec['disk_sweeps']} vs {kv_avx['disk_sweeps']} | "
          f"spec_accepted={kv_spec['spec_accepted']} | ms/tok={kv_spec['ms_per_tok']}")

    print("\n[7] Fail-Closed Negative Bounds Tests (Corrupt config.json & Truncated SafeTensors)...")
    with tempfile.TemporaryDirectory() as td:
        td_p = pathlib.Path(td)
        # Case A: invalid negative/non-512-multiple hidden_size
        (td_p / "config.json").write_text('{"hidden_size": 7, "intermediate_size": 1024, "num_hidden_layers": 1, "vocab_size": 100, "num_local_experts": 2, "num_experts_per_tok": 1}')
        (td_p / "model.safetensors").write_bytes(b"\x02\x00\x00\x00\x00\x00\x00\x00{}")
        rc_a, _, _, _ = run_leo(["--model", str(td_p)], expect_fail=True)
        assert rc_a != 0, "Expected failure on invalid hidden_size"

        # Case B: truncated safetensors header length exceeding file size
        (td_p / "config.json").write_text((CKPT / "config.json").read_text())
        (td_p / "model.safetensors").write_bytes(b"\xff\xff\x00\x00\x00\x00\x00\x00{}")
        rc_b, _, _, _ = run_leo(["--model", str(td_p)], expect_fail=True)
        assert rc_b != 0, "Expected failure on truncated safetensors"
    print(f"   PASS: Fail-closed checks returned non-zero cleanly (rc_cfg={rc_a}, rc_trunc={rc_b})")

    gguf_path = ROOT.parent / "models" / "qwen2.5-0.5b-instruct-q4_k_m.gguf"
    if gguf_path.exists():
        print(f"\n[8] Real Local Model GGUF Header Catalogue Check ({gguf_path.name})...")
        _, gout, _, _ = run_leo(["--inspect", str(gguf_path)])
        print("  ", gout.strip().replace("\n", "\n   "))

    summary = {
        "binary_bytes": bin_bytes,
        "binary_kb": round(bin_bytes / 1024.0, 2),
        "checkpoint_mb": round((CKPT / "model.safetensors").stat().st_size / (1024.0 * 1024.0), 2),
        "ladder": ladder_results,
        "no_bitplane_16m_ms_per_tok": float(kv_nbp["ms_per_tok"]),
        "no_bitplane_16m_nvme_mb": float(kv_nbp["nvme_streamed_mb"]),
        "bitplane_16m_skip_pct": skip_pct,
        "spec_k4_disk_sweeps": int(kv_spec["disk_sweeps"]),
        "spec_k1_disk_sweeps": int(kv_avx["disk_sweeps"]),
        "spec_k4_ms_per_tok": float(kv_spec["ms_per_tok"]),
        "spec_k4_accepted": kv_spec["spec_accepted"],
        "bitplane_verify_lm": kv_avx["verify_lm"],
        "igpu_parity_verified": True,
        "all_sha256_identical": True,
    }
    (ROOT / "verify_results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("\nALL VERIFICATION CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

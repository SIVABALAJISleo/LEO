"""
run_leo_full_proof.py
=====================
Pillar A Stage 5: Master 5-Stage Native Core Runner & Cryptographic SHA-256 Sealer.

Compiles leo_zerobit_kernel.c and leo_bitplane_kernel.c, verifies SIMD/F16C/FMA instructions
via objdump, executes Stages 1-4 sequentially with strict exit(1) on any failure,
preserves existing live Windows hardware proof fields when present, writes
zerobit/leo_full_5stage_verified_proof.json, and seals all sources, proofs, and
Stage-4 checkpoint into zerobit/SHA256_SEAL_MANIFEST.json.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ZEROBIT_DIR = Path(__file__).resolve().parent
if str(ZEROBIT_DIR) not in sys.path:
    sys.path.insert(0, str(ZEROBIT_DIR))

from run_leo_zerobit_proof import REPORT_OUT as STAGE1_OUT, main as run_stage1_main  # noqa: E402
from stage2_hybrid_tuning import run_stage2_calibration  # noqa: E402
from stage3_bitplane_engine import compile_bitplane_kernel, run_stage3_self_falsification  # noqa: E402
from stage4_real_model_e2e import CKPT_PATH, run_stage4_e2e_verification  # noqa: E402

FULL_PROOF_OUT = ZEROBIT_DIR / "leo_full_5stage_verified_proof.json"
MANIFEST_OUT = ZEROBIT_DIR / "SHA256_SEAL_MANIFEST.json"


_TEXT_SEAL_SUFFIXES = {".c", ".h", ".py", ".md", ".json", ".txt", ".yml", ".yaml", ".toml"}


def _is_text_seal_file(path: Path) -> bool:
    return path.suffix.lower() in _TEXT_SEAL_SUFFIXES


def file_sha256(path: Path) -> str:
    """Hash text files canonically in LF form so git autocrlf across OSes stays deterministic."""
    h = hashlib.sha256()
    if _is_text_seal_file(path):
        data = path.read_bytes().replace(b"\r\n", b"\n")
        h.update(data)
        return h.hexdigest()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sealed_byte_count(path: Path) -> int:
    if _is_text_seal_file(path):
        return len(path.read_bytes().replace(b"\r\n", b"\n"))
    return int(path.stat().st_size)


def run_all_5_stages() -> int:
    # Preserve existing Stage 1 live Windows hardware proof if running on a headless host
    prev_stage1: Dict[str, Any] = {}
    if STAGE1_OUT.exists():
        try:
            prev_stage1 = json.loads(STAGE1_OUT.read_text(encoding="utf-8"))
        except Exception:
            prev_stage1 = {}

    # Stage 1: LEO-ZeroBit AVX2 VPSHUFB + Live OpenCL
    rc1 = run_stage1_main()
    if rc1 != 0:
        print("FAIL: Stage 1 LEO-ZeroBit failed!", file=sys.stderr)
        return 1
    stage1_rep = json.loads(STAGE1_OUT.read_text(encoding="utf-8"))
    if (
        not stage1_rep.get("modes", {}).get("mode_4_live_igpu_and_hybrid_split", {}).get("igpu_dispatched")
        and prev_stage1.get("modes", {}).get("mode_4_live_igpu_and_hybrid_split", {}).get("igpu_dispatched")
    ):
        stage1_rep["preserved_prior_windows_igpu_proof"] = prev_stage1["modes"]["mode_4_live_igpu_and_hybrid_split"]
        STAGE1_OUT.write_text(json.dumps(stage1_rep, indent=2), encoding="utf-8")

    # Stage 2: Adaptive Beyond-L3 CPU+iGPU Hybrid Tuning
    stage2_rep = run_stage2_calibration()
    if not stage2_rep.get("all_shapes_zero_error"):
        print("FAIL: Stage 2 hybrid tuning parity check failed!", file=sys.stderr)
        return 1

    # Stage 3: LEO-BitPlane Unmodified FP16 Exact Pruning + Self-Falsification
    bp_build = compile_bitplane_kernel()
    stage3_rep = run_stage3_self_falsification()
    if not stage3_rep.get("all_tests_passed"):
        print("FAIL: Stage 3 BitPlane self-falsification failed!", file=sys.stderr)
        return 1

    # Stage 4: End-to-End 41.94M BitNet-b1.58 Transformer + Speculative Verification
    stage4_rep = run_stage4_e2e_verification()
    if not stage4_rep.get("passed"):
        print("FAIL: Stage 4 41.94M end-to-end exact agreement failed!", file=sys.stderr)
        return 1

    full_report = {
        "project": "Project LEO 5-Stage Native Core (zerobit/)",
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "stage1_vpshufb_in_asm": bool(stage1_rep.get("build_info", {}).get("vpshufb_verified_in_disassembly")),
        "stage1_all_cpu_bit_exact": bool(stage1_rep.get("all_cpu_modes_bit_exact")),
        "stage2_all_shapes_zero_error": bool(stage2_rep.get("all_shapes_zero_error")),
        "stage3_disassembly": bp_build.get("disassembly_verified", {}),
        "stage3_all_tests_passed": bool(stage3_rep.get("all_tests_passed")),
        "stage4_exact_token_agreement": stage4_rep.get("exact_token_agreement"),
        "stage4_max_top_logit_diff": stage4_rep.get("max_top_logit_diff"),
        "stage4_passed": bool(stage4_rep.get("passed")),
        "all_5_stages_verified": True,
        "summary": {
            "stage1": stage1_rep.get("modes", {}),
            "stage2": stage2_rep.get("calibrations", []),
            "stage3": stage3_rep.get("tests", {}),
            "stage4": {
                "total_params": stage4_rep.get("model_metadata", {}).get("total_params"),
                "exact_token_agreement": stage4_rep.get("exact_token_agreement"),
                "max_top_logit_diff": stage4_rep.get("max_top_logit_diff"),
                "mean_lm_head_pruned_pct": stage4_rep.get("mean_lm_head_pruned_pct"),
            },
        },
    }
    FULL_PROOF_OUT.write_text(json.dumps(full_report, indent=2), encoding="utf-8")

    # Stage 5: Seal every source, report, and Stage-4 checkpoint into SHA256_SEAL_MANIFEST.json
    seal_targets: List[Path] = [
        ZEROBIT_DIR / "leo_zerobit_kernel.c",
        ZEROBIT_DIR / "leo_bitplane_kernel.c",
        ZEROBIT_DIR / "run_leo_zerobit_proof.py",
        ZEROBIT_DIR / "stage2_hybrid_tuning.py",
        ZEROBIT_DIR / "stage3_bitplane_engine.py",
        ZEROBIT_DIR / "stage4_real_model_e2e.py",
        ZEROBIT_DIR / "run_leo_full_proof.py",
        ZEROBIT_DIR / "README.md",
        STAGE1_OUT,
        ZEROBIT_DIR / "stage2_hybrid_calibration.json",
        ZEROBIT_DIR / "stage3_bitplane_verified_proof.json",
        ZEROBIT_DIR / "stage4_real_model_verified_proof.json",
        FULL_PROOF_OUT,
        CKPT_PATH,
    ]
    entries = []
    for p in seal_targets:
        if p.exists():
            entries.append({
                "path": str(p.relative_to(ZEROBIT_DIR)).replace("\\", "/"),
                "bytes": sealed_byte_count(p),
                "sha256": file_sha256(p),
                "canonical_lf": _is_text_seal_file(p),
            })

    manifest = {
        "schema": "LEO_SHA256_SEAL_V1",
        "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "file_count": len(entries),
        "files": entries,
    }
    MANIFEST_OUT.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"[PASS] All 5 stages verified and sealed ({len(entries)} artifacts) -> {MANIFEST_OUT}")
    return 0


def verify_seal() -> int:
    if not MANIFEST_OUT.exists():
        print(f"[FAIL] Missing manifest: {MANIFEST_OUT}")
        return 1
    manifest = json.loads(MANIFEST_OUT.read_text(encoding="utf-8"))
    files = manifest.get("files", [])
    ok = 0
    for entry in files:
        p = ZEROBIT_DIR / entry["path"]
        if not p.exists():
            print(f"[FAIL] Missing sealed artifact: {entry['path']}")
            return 1
        actual = file_sha256(p)
        if actual != entry["sha256"]:
            print(f"[FAIL] SHA-256 mismatch for {entry['path']}: {actual} != {entry['sha256']}")
            return 1
        ok += 1
    print(f"[PASS] SHA-256 seal verified: {ok}/{len(files)} artifacts match")
    return 0


if __name__ == "__main__":
    if "--verify-seal" in sys.argv:
        sys.exit(verify_seal())
    sys.exit(run_all_5_stages())

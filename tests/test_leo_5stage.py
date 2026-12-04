"""
tests/test_leo_5stage.py
========================
Verification suite for Pillar A 5-Stage Native Core (Stages 1-5) and SHA-256 seal.
"""

import hashlib
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ZEROBIT_DIR = REPO_ROOT / "zerobit"


def test_5stage_proof_artifacts_and_sha256_seal():
    proof_path = ZEROBIT_DIR / "leo_full_5stage_verified_proof.json"
    manifest_path = ZEROBIT_DIR / "SHA256_SEAL_MANIFEST.json"
    if not proof_path.exists() or not manifest_path.exists():
        pytest.skip("Run python zerobit/run_leo_full_proof.py to generate sealed proof")

    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    assert proof["all_5_stages_verified"] is True
    assert proof["stage1_vpshufb_in_asm"] is True
    assert proof["stage1_all_cpu_bit_exact"] is True
    assert proof["stage2_all_shapes_zero_error"] is True
    assert proof["stage3_all_tests_passed"] is True
    dis = proof["stage3_disassembly"]
    assert dis["vpmaddubsw"] is True
    assert dis["vfmadd"] is True
    assert dis["vcvtph2ps"] is True
    assert proof["stage4_exact_token_agreement"] == "16/16"
    assert proof["stage4_max_top_logit_diff"] == 0.0
    assert proof["stage4_passed"] is True

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["file_count"] >= 10
    for entry in manifest["files"]:
        target = ZEROBIT_DIR / entry["path"]
        if not target.exists() and entry["path"] == "checkpoints/bitnet_b158_41m.safetensors":
            from zerobit.stage4_real_model_e2e import build_and_export_41m_checkpoint

            build_and_export_41m_checkpoint()
        assert target.exists(), f"Missing sealed artifact: {target}"
        h = hashlib.sha256()
        with open(target, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        assert h.hexdigest() == entry["sha256"], f"SHA-256 mismatch on {entry['path']}"

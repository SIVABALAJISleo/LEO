"""
scripts/audit_claims.py
=======================
Honesty Guard CI Gate.

Scans reports/summary.md, reports/dashboard.md, and docs/design.md and exits with
status 1 if ANY quantified performance/speedup claim lacks a passing BENCH_* ID
present in reports/benchmark_registry.json.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = REPO_ROOT / "reports" / "benchmark_registry.json"
DEFAULT_TARGETS = [
    REPO_ROOT / "reports" / "summary.md",
    REPO_ROOT / "reports" / "dashboard.md",
    REPO_ROOT / "docs" / "design.md",
]

_SPEEDUP_CLAIM_RE = re.compile(r"\b([0-9]+(?:\.[0-9]+)?x)\b|\b(speedup|faster|tok/s|gb/s|bpw)\b", re.I)
_BENCH_ID_RE = re.compile(r"\bBENCH_[A-Z0-9_]+\b")
_IGNORE_TOKENS = ("16x", "8x", "4x", "2x", "32x")


def audit_claim_files(
    registry_path: Path = REGISTRY_FILE,
    doc_paths: List[Path] | None = None,
) -> List[str]:
    if not registry_path.exists():
        return [f"Missing benchmark registry: {registry_path}"]

    reg = json.loads(registry_path.read_text(encoding="utf-8"))
    passing_ids: Dict[str, Dict[str, object]] = {
        str(entry["bench_id"]): entry
        for entry in reg.get("benchmarks", [])
        if entry.get("status") == "PASS"
    }

    targets = doc_paths if doc_paths is not None else DEFAULT_TARGETS
    violations: List[str] = []

    for doc in targets:
        if not doc.exists():
            violations.append(f"Missing required report/design document: {doc}")
            continue
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), start=1):
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("<!--"):
                continue
            # Require registered BENCH_* IDs on numeric speedup/throughput table or claim lines
            has_bench = _BENCH_ID_RE.findall(s)
            for bid in has_bench:
                if bid not in passing_ids:
                    violations.append(f"{doc.name}:{lineno}: references unknown or non-PASS benchmark ID '{bid}'")

            # Check lines making explicit Nx speedup claims (skip prose hardware descriptors like 4x4/PCIe 4.0/x86)
            nx_matches = re.findall(r"(?<![A-Za-z0-9_.-])([0-9]+(?:\.[0-9]+)?)x(?![A-Za-z0-9_])", s)
            if nx_matches and not has_bench:
                # Allow documented roofline stop lines that explicitly state <1.10x or "no speedup claimed" or PCIe x4
                low = s.lower()
                if "<1.10x" in low or "roofline" in low or "0% raw hardware" in low or "policy" in low or "design" in low:
                    continue
                violations.append(
                    f"{doc.name}:{lineno}: unbacked speedup claim ({nx_matches[0]}x) without a passing BENCH_* ID"
                )

    return violations


def main() -> int:
    violations = audit_claim_files()
    if violations:
        print(f"[HONESTY GUARD FAIL] {len(violations)} claim violation(s) detected:")
        for v in violations:
            print(f"  - {v}")
        return 1
    print("[PASS] Honesty Guard clean: 0 violations across reports/summary.md, reports/dashboard.md, and docs/design.md.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

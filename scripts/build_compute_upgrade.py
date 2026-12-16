"""
scripts/build_compute_upgrade.py
================================
Unified build script for Project LEO's native AVX2/FMA/VPSHUFB compute kernels.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.bandwidth_collapse.native_bridge import build_lut_kernels


def main() -> int:
    res = build_lut_kernels(force="--force" in sys.argv)
    print(json.dumps(res, indent=2))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())

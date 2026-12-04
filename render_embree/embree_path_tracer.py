"""Compatibility entrypoint wrapper for Embree-class Ray-Tracing & OIDN Benchmark (`render_embree/raytrace_pipeline.py`)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from render_embree.raytrace_pipeline import main, run_render_embree_suite

__all__ = ["main", "run_render_embree_suite"]

if __name__ == "__main__":
    sys.exit(main())

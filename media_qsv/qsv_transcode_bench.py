"""Compatibility entrypoint wrapper for Intel Quick Sync Media Transcode Benchmark (`media_qsv/qsv_pipeline.py`)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from media_qsv.qsv_pipeline import main, run_media_qsv_suite

__all__ = ["main", "run_media_qsv_suite"]

if __name__ == "__main__":
    sys.exit(main())

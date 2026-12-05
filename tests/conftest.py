"""
tests/conftest.py – LEO AI global test configuration
======================================================
This file is automatically loaded by pytest BEFORE any test module is
imported.  It guarantees that environment variables needed for offline-safe
test execution are set before any backend code touches HuggingFace, torch,
or sentence-transformers.

Do NOT add test fixtures here that are specific to a single test module.
"""

import os
import importlib
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _ensure_local_kernels_namespace() -> None:
    """Keep repo-local `kernels/` resolvable even if PyPI `kernels` (transformers>=5) is installed."""
    local_kernels = str(_REPO_ROOT / "kernels")
    try:
        kpkg = importlib.import_module("kernels")
        if hasattr(kpkg, "__path__") and local_kernels not in list(kpkg.__path__):
            kpkg.__path__.append(local_kernels)
    except ImportError:
        pass


_ensure_local_kernels_namespace()

# ── Offline / CI Guard ────────────────────────────────────────────────────
# These MUST be set before any backend module is imported to prevent
# SentenceTransformer / HuggingFace from making outbound network requests.
os.environ.setdefault("LEO_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")   # Suppress fork warning

# ── Test Database ─────────────────────────────────────────────────────────
# Use a separate in-memory DB for tests so production DB is never touched.
os.environ.setdefault("DATABASE_URL", "sqlite:///./hyper_test.db")

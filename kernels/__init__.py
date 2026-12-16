"""Project LEO native and software kernel implementations."""

import importlib.util
import sys
from pathlib import Path

# Re-export PyPI `kernels` package (used by transformers.integrations.hub_kernels)
# so this local package does not shadow `CUDAProperties` etc.
_repo_root = str(Path(__file__).resolve().parent.parent)
for _sp in sys.path:
    if _sp and _sp != _repo_root and not _sp.startswith(_repo_root):
        _cand = Path(_sp) / "kernels" / "__init__.py"
        if _cand.exists():
            _spec = importlib.util.spec_from_file_location("_pypi_kernels", str(_cand))
            if _spec and _spec.loader:
                _mod = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                for _k in dir(_mod):
                    if not _k.startswith("__"):
                        globals()[_k] = getattr(_mod, _k)
            break

from .tmac.tmac_engine import TMacBitNetEngine

__all__ = ["TMacBitNetEngine"]

"""Regression test proving local ``kernels/`` coexists with PyPI ``kernels``."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path


def test_local_kernels_coexists_with_site_packages_kernels(tmp_path: Path, monkeypatch):
    # Simulate an installed PyPI `kernels` package with `_internals._windows`
    # and a top-level `CUDAProperties` symbol (mirroring transformers hub_kernels).
    sp_dir = tmp_path / "site_packages"
    pkg_dir = sp_dir / "kernels"
    internals_dir = pkg_dir / "_internals"
    internals_dir.mkdir(parents=True)

    (internals_dir / "__init__.py").write_text("", encoding="utf-8")
    (internals_dir / "_windows.py").write_text(
        "def _add_additional_dll_paths():\n    return True\n",
        encoding="utf-8",
    )
    (pkg_dir / "__init__.py").write_text(
        "from kernels._internals._windows import _add_additional_dll_paths\n"
        "class CUDAProperties:\n"
        "    pass\n"
        "__all__ = ['CUDAProperties', '_add_additional_dll_paths']\n",
        encoding="utf-8",
    )

    repo_root = str(Path(__file__).resolve().parents[1])
    # Clear cached `kernels*` modules so import executes fresh against fake site-packages.
    saved_modules = {k: v for k, v in sys.modules.items() if k == "kernels" or k.startswith("kernels.")}
    for k in list(saved_modules):
        monkeypatch.delitem(sys.modules, k, raising=False)

    monkeypatch.setattr(sys, "path", [repo_root, str(sp_dir), *sys.path])
    try:
        kernels_mod = importlib.import_module("kernels")
        assert hasattr(kernels_mod, "CUDAProperties")
        assert hasattr(kernels_mod, "_add_additional_dll_paths")
        assert kernels_mod._add_additional_dll_paths() is True

        # Local subpackage must continue to resolve cleanly.
        from kernels.tmac.tmac_engine import TMacBitNetEngine
        assert TMacBitNetEngine is not None

        # Submodule import from PyPI tree must also resolve cleanly.
        win_mod = importlib.import_module("kernels._internals._windows")
        assert win_mod._add_additional_dll_paths() is True
    finally:
        for k in list(sys.modules):
            if k == "kernels" or k.startswith("kernels."):
                del sys.modules[k]
        sys.modules.update(saved_modules)

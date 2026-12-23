"""Project LEO native and software kernel implementations.

Coexists cleanly with the PyPI ``kernels`` package (imported by
``transformers.integrations.hub_kernels``) regardless of ``sys.path`` order:
extends ``__path__`` with the installed distribution directory and re-exports
its public API before exposing local subpackages such as ``kernels.tmac``.
"""

from pathlib import Path as _Path
import sys as _sys

_local_init = _Path(__file__).resolve()
_local_dir = str(_local_init.parent)

# Ensure PyPI `kernels` submodules (e.g. `kernels._internals._windows`) and
# top-level symbols (e.g. `CUDAProperties`) resolve through this package.
_reexported: list[str] = []
for _sp in list(_sys.path):
    if not _sp:
        continue
    try:
        _cand = (_Path(_sp).resolve() / "kernels" / "__init__.py")
    except OSError:
        continue
    if _cand == _local_init or not _cand.is_file():
        continue

    _pypi_dir = str(_cand.parent)
    if _pypi_dir not in __path__:
        __path__.append(_pypi_dir)

    _ns = {
        "__name__": __name__,
        "__package__": __package__,
        "__path__": __path__,
        "__file__": str(_cand),
        "__spec__": __spec__,
        "__builtins__": __builtins__,
    }
    exec(compile(_cand.read_bytes(), str(_cand), "exec"), _ns)
    for _k, _v in _ns.items():
        if not _k.startswith("__"):
            globals()[_k] = _v
    _pypi_all = _ns.get("__all__")
    if isinstance(_pypi_all, (list, tuple)):
        _reexported.extend(str(_name) for _name in _pypi_all)
    break

from .tmac.tmac_engine import TMacBitNetEngine

__all__ = list(dict.fromkeys([*_reexported, "TMacBitNetEngine"]))

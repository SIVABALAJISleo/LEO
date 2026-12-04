"""
perf_stack/numerics.py
======================
Cross-cutting numerical parity & tolerance safety net for all layers.
Zero silent precision degradation: raises NumericsError whenever tolerances fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import numpy as np


class NumericsError(AssertionError):
    """Raised when verify_numerics detects accuracy, NaN/Inf, or ranking mismatch."""


@dataclass(frozen=True)
class NumericsReport:
    name: str
    passed: bool
    max_abs_err: float
    max_rel_err: float
    rel_l2_err: float
    topk_match: bool
    exact_int_match: bool
    reason: str = ""


def verify_numerics(
    actual: Any,
    reference: Any,
    *,
    name: str = "op",
    rtol: float = 1e-5,
    atol: float = 1e-5,
    rel_l2_tol: Optional[float] = None,
    exact_int: bool = False,
    top_k: Optional[int] = None,
    raise_on_fail: bool = True,
) -> NumericsReport:
    """
    Validate computed output against high-precision reference.
    Enforces finiteness, exact integer equality when exact_int=True, Top-K ordering,
    elementwise atol/rtol, and optional relative L2 norm threshold.
    """
    a = np.asarray(actual)
    r = np.asarray(reference)
    if a.shape != r.shape:
        msg = f"[{name}] Shape mismatch: actual={a.shape} vs ref={r.shape}"
        if raise_on_fail:
            raise NumericsError(msg)
        return NumericsReport(name, False, float("inf"), float("inf"), float("inf"), False, False, msg)

    if np.issubdtype(a.dtype, np.floating) and not np.all(np.isfinite(a)):
        msg = f"[{name}] Non-finite values detected in actual output"
        if raise_on_fail:
            raise NumericsError(msg)
        return NumericsReport(name, False, float("inf"), float("inf"), float("inf"), False, False, msg)

    if exact_int:
        a_i = np.asarray(a, dtype=np.int64)
        r_i = np.asarray(r, dtype=np.int64)
        max_abs = float(np.max(np.abs(a_i - r_i))) if a_i.size else 0.0
        exact_ok = bool(np.array_equal(a_i, r_i))
        if not exact_ok and raise_on_fail:
            raise NumericsError(f"[{name}] Exact integer parity failed: max_abs_diff={max_abs}")
        return NumericsReport(name, exact_ok, max_abs, 0.0, 0.0, True, exact_ok, "" if exact_ok else f"max_abs={max_abs}")

    af = np.asarray(a, dtype=np.float64)
    rf = np.asarray(r, dtype=np.float64)
    diff = np.abs(af - rf)
    max_abs = float(np.max(diff)) if diff.size else 0.0
    denom_ref = max(float(np.max(np.abs(rf))) if rf.size else 0.0, 1e-12)
    max_rel = max_abs / denom_ref
    l2_ref = float(np.linalg.norm(rf))
    l2_diff = float(np.linalg.norm(af - rf))
    rel_l2 = l2_diff / max(l2_ref, 1e-12)

    topk_ok = True
    if top_k is not None and af.ndim == 1 and af.size >= top_k:
        a_top = np.argsort(-af, kind="stable")[:top_k]
        r_top = np.argsort(-rf, kind="stable")[:top_k]
        topk_ok = bool(np.array_equal(a_top, r_top))

    elem_ok = bool(np.allclose(af, rf, rtol=rtol, atol=atol))
    l2_ok = True if rel_l2_tol is None else (rel_l2 <= rel_l2_tol)
    passed = elem_ok and l2_ok and topk_ok

    reason = ""
    if not passed:
        reason = (
            f"[{name}] Numerics check failed: max_abs={max_abs:.3e}, max_rel={max_rel:.3e}, "
            f"rel_l2={rel_l2:.3e}, elem_ok={elem_ok} (rtol={rtol}, atol={atol}), topk_ok={topk_ok}"
        )
        if raise_on_fail:
            raise NumericsError(reason)

    return NumericsReport(
        name=name,
        passed=passed,
        max_abs_err=max_abs,
        max_rel_err=max_rel,
        rel_l2_err=rel_l2,
        topk_match=topk_ok,
        exact_int_match=(max_abs == 0.0),
        reason=reason,
    )

from __future__ import annotations

from typing import Any, Dict


def select_coordinate_basis(
    *,
    requires_fp64_exact: bool = False,
    is_power_of_two_smooth: bool = False,
    has_repeated_grammar_tiles: bool = False,
    is_cache_bound_gemm: bool = False,
    is_ternary_or_sparse: bool = False,
) -> Dict[str, Any]:
    """
    Unified Basis-Selection Router:
    INPUT -> APPLICATION CONTRACT -> STRUCTURE PROBE -> BASIS SELECTION -> VERIFICATION.
    """
    if requires_fp64_exact:
        return {"basis": "OzakiCRT", "module": "ozakicrt.ozakicrt_engine", "contract": "EXACT_OR_FP64_CRT"}
    if is_power_of_two_smooth:
        return {"basis": "QTT", "module": "qtt_basis.qtt_engine", "contract": "LOW_ENTANGLEMENT_TT"}
    if has_repeated_grammar_tiles:
        return {"basis": "GrammarLA", "module": "grammar_la.grammar_la_engine", "contract": "SLP_ZERO_DECOMPRESS"}
    if is_ternary_or_sparse:
        return {"basis": "ZeroBit/VecLUT", "module": "veclut.veclut_engine", "contract": "TERNARY_I1_160BPW"}
    if is_cache_bound_gemm:
        return {"basis": "SFC-CA", "module": "sfc_ca.sfc_ca_engine", "contract": "MORTON_CACHE_BLOCKED"}
    return {"basis": "HonestFallback", "module": "numpy.blas", "contract": "UNSTRUCTURED_DENSE_EXACT"}

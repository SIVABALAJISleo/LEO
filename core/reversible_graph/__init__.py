"""
core/reversible_graph/__init__.py
=================================
Pillar 1: Invertible Rematerialization, Cost-Model Cache Scheduling,
Symbolic Early-Exit Verification, and Block-Level Structured Sparsity.
"""

from .cost_model import (
    CacheTopology,
    RematerializationCostModel,
    RematerializationDecision,
)
from .invertible_blocks import (
    AffineCouplingFn,
    CouplingBlock,
    IntegerCouplingFn,
    InvertibleExecutionReport,
    InvertiblePipeline,
)
from .early_exit_gate import (
    EarlyExitResult,
    SparseTileExecutionResult,
    StructuredSparsityEnforcer,
    SymbolicEarlyExitGate,
)

__all__ = [
    "AffineCouplingFn",
    "CacheTopology",
    "CouplingBlock",
    "EarlyExitResult",
    "IntegerCouplingFn",
    "InvertibleExecutionReport",
    "InvertiblePipeline",
    "RematerializationCostModel",
    "RematerializationDecision",
    "SparseTileExecutionResult",
    "StructuredSparsityEnforcer",
    "SymbolicEarlyExitGate",
]

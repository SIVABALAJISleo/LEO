"""
core/delta_state_dag/__init__.py
================================
Pillar 3a: Fine-Grained Incremental Dirty-DAG Execution Engine
and Lock-Free Asynchronous SPSC Pipeline Ring Buffer.
"""

from .dirty_dag import (
    DAGNode,
    DirtyStateDAG,
    ExecutionDiffReport,
    StateBlock,
)
from .ring_buffer import (
    AsyncPipelineMetrics,
    AsyncPipelineRunner,
    LockFreeSPSCRingBuffer,
)

__all__ = [
    "AsyncPipelineMetrics",
    "AsyncPipelineRunner",
    "DAGNode",
    "DirtyStateDAG",
    "ExecutionDiffReport",
    "LockFreeSPSCRingBuffer",
    "StateBlock",
]

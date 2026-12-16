"""
core/delta_state_dag/dirty_dag.py
=================================
Incremental Dirty-DAG State Engine with hash/dirty-bit block versioning.
Propagates updates strictly along dirty downstream subgraphs in O(Delta) time
instead of O(N) full recomputation, with linear sparse-row delta folding.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import numpy as np


def _fast_digest(data: Any) -> str:
    h = hashlib.blake2b(digest_size=16)
    if isinstance(data, np.ndarray):
        arr = np.ascontiguousarray(data)
        h.update(str(arr.shape).encode("ascii"))
        h.update(str(arr.dtype).encode("ascii"))
        h.update(memoryview(arr))
    elif isinstance(data, (bytes, bytearray, memoryview)):
        h.update(data)
    else:
        h.update(repr(data).encode("utf-8", errors="ignore"))
    return h.hexdigest()


@dataclass
class StateBlock:
    block_id: str
    value: Any
    digest: str
    version: int = 0
    is_dirty: bool = True
    nbytes: int = 0


@dataclass
class DAGNode:
    node_id: str
    inputs: List[str]
    compute_fn: Callable[..., Any]
    is_linear: bool = False
    linear_matrix: Optional[np.ndarray] = None
    out_bytes: int = 0


@dataclass
class ExecutionDiffReport:
    total_nodes: int
    recomputed_nodes: List[str]
    reused_nodes: List[str]
    sparse_delta_nodes: List[str]
    bytes_recomputed: int
    bytes_reused: int
    work_skipped_pct: float
    elapsed_ms: float


class DirtyStateDAG:
    """
    Fine-grained dependency DAG tracking dirty bits and cryptographic digests
    per named StateBlock. Only traverses reachable downstream nodes on state updates.
    """

    def __init__(self) -> None:
        self._blocks: Dict[str, StateBlock] = {}
        self._prev_inputs: Dict[str, Any] = {}
        self._nodes: Dict[str, DAGNode] = {}
        self._consumers: Dict[str, List[str]] = {}
        self._dirty_frontier: Set[str] = set()

    @staticmethod
    def _estimate_bytes(val: Any) -> int:
        if isinstance(val, np.ndarray):
            return int(val.nbytes)
        if isinstance(val, (bytes, bytearray)):
            return len(val)
        return 64

    def set_input(self, block_id: str, value: Any) -> bool:
        """
        Update a root/input StateBlock. Marks dirty and propagates downstream
        dirty flags strictly when content actually changed. Returns True if dirty.
        """
        new_digest = _fast_digest(value)
        nbytes = self._estimate_bytes(value)
        existing = self._blocks.get(block_id)

        if existing is not None and existing.digest == new_digest:
            return False

        if existing is not None:
            self._prev_inputs[block_id] = existing.value
            ver = existing.version + 1
        else:
            ver = 1

        self._blocks[block_id] = StateBlock(
            block_id=block_id,
            value=value,
            digest=new_digest,
            version=ver,
            is_dirty=True,
            nbytes=nbytes,
        )
        self._propagate_dirty_downstream(block_id)
        return True

    def register_node(
        self,
        node_id: str,
        inputs: List[str],
        compute_fn: Callable[..., Any],
        is_linear: bool = False,
        linear_matrix: Optional[np.ndarray] = None,
    ) -> None:
        """Register a compute node whose output is stored as StateBlock `node_id`."""
        self._nodes[node_id] = DAGNode(
            node_id=node_id,
            inputs=list(inputs),
            compute_fn=compute_fn,
            is_linear=is_linear,
            linear_matrix=linear_matrix,
        )
        for dep in inputs:
            self._consumers.setdefault(dep, [])
            if node_id not in self._consumers[dep]:
                self._consumers[dep].append(node_id)
        self._dirty_frontier.add(node_id)

    def _propagate_dirty_downstream(self, changed_block: str) -> None:
        queue = deque(self._consumers.get(changed_block, []))
        visited: Set[str] = set()
        while queue:
            nid = queue.popleft()
            if nid in visited:
                continue
            visited.add(nid)
            self._dirty_frontier.add(nid)
            if nid in self._blocks:
                self._blocks[nid].is_dirty = True
            for nxt in self._consumers.get(nid, []):
                if nxt not in visited:
                    queue.append(nxt)

    def _topological_dirty_order(self, dirty_nodes: Set[str]) -> List[str]:
        in_deg: Dict[str, int] = {nid: 0 for nid in dirty_nodes}
        for nid in dirty_nodes:
            for dep in self._nodes[nid].inputs:
                if dep in dirty_nodes:
                    in_deg[nid] += 1

        ready = deque(sorted(nid for nid, deg in in_deg.items() if deg == 0))
        order: List[str] = []
        while ready:
            cur = ready.popleft()
            order.append(cur)
            for consumer in self._consumers.get(cur, []):
                if consumer in in_deg:
                    in_deg[consumer] -= 1
                    if in_deg[consumer] == 0:
                        ready.append(consumer)

        if len(order) != len(dirty_nodes):
            raise ValueError("Cycle detected in DirtyStateDAG")
        return order

    def execute_dirty(self) -> Tuple[Dict[str, Any], ExecutionDiffReport]:
        """
        Execute strictly the dirty subgraph in topological order.
        Clean nodes are reused in O(1) zero-copy fashion.
        Linear nodes (y = x @ W) with partial row updates compute ONLY changed rows!
        """
        t0 = time.perf_counter_ns()
        dirty_nodes = {nid for nid in self._dirty_frontier if nid in self._nodes}
        order = self._topological_dirty_order(dirty_nodes)

        recomputed: List[str] = []
        sparse_delta: List[str] = []
        bytes_recomputed = 0

        for nid in order:
            node = self._nodes[nid]
            input_vals = [self._blocks[dep].value for dep in node.inputs]

            # Exact incremental linear shortcut for single-input linear matrix transforms
            executed_sparse = False
            if (
                node.is_linear
                and node.linear_matrix is not None
                and len(node.inputs) == 1
                and nid in self._blocks
                and node.inputs[0] in self._prev_inputs
            ):
                inp_id = node.inputs[0]
                curr_x = input_vals[0]
                prev_x = self._prev_inputs[inp_id]
                prev_y = self._blocks[nid].value
                if (
                    isinstance(curr_x, np.ndarray)
                    and isinstance(prev_x, np.ndarray)
                    and isinstance(prev_y, np.ndarray)
                    and curr_x.shape == prev_x.shape
                    and curr_x.ndim == 2
                ):
                    diff_rows = np.flatnonzero(np.any(curr_x != prev_x, axis=1))
                    if 0 < diff_rows.size <= max(1, curr_x.shape[0] // 3):
                        new_y = prev_y.copy()
                        new_y[diff_rows] = curr_x[diff_rows] @ node.linear_matrix
                        out_val = new_y
                        executed_sparse = True
                        sparse_delta.append(nid)
                        bytes_recomputed += int(diff_rows.size * node.linear_matrix.shape[1] * new_y.itemsize)
                    elif diff_rows.size == 0:
                        out_val = prev_y
                        executed_sparse = True
                        sparse_delta.append(nid)

            if not executed_sparse:
                out_val = node.compute_fn(*input_vals)
                bytes_recomputed += self._estimate_bytes(out_val)

            new_dig = _fast_digest(out_val)
            prev_blk = self._blocks.get(nid)
            old_ver = prev_blk.version if prev_blk is not None else 0
            out_nbytes = self._estimate_bytes(out_val)

            self._blocks[nid] = StateBlock(
                block_id=nid,
                value=out_val,
                digest=new_dig,
                version=old_ver + 1,
                is_dirty=False,
                nbytes=out_nbytes,
            )
            recomputed.append(nid)

        self._dirty_frontier.clear()
        for inp_id in list(self._prev_inputs.keys()):
            if inp_id in self._blocks:
                self._prev_inputs[inp_id] = self._blocks[inp_id].value

        reused = [nid for nid in self._nodes if nid not in dirty_nodes]
        bytes_reused = sum(
            self._blocks[nid].nbytes for nid in reused if nid in self._blocks
        )
        total_bytes = bytes_recomputed + bytes_reused
        work_skipped = (float(bytes_reused) / float(total_bytes) * 100.0) if total_bytes > 0 else 0.0

        elapsed_ms = (time.perf_counter_ns() - t0) / 1e6
        outputs = {nid: self._blocks[nid].value for nid in self._nodes if nid in self._blocks}

        return outputs, ExecutionDiffReport(
            total_nodes=len(self._nodes),
            recomputed_nodes=recomputed,
            reused_nodes=reused,
            sparse_delta_nodes=sparse_delta,
            bytes_recomputed=bytes_recomputed,
            bytes_reused=bytes_reused,
            work_skipped_pct=work_skipped,
            elapsed_ms=elapsed_ms,
        )

    def get_state(self, block_id: str) -> Any:
        return self._blocks[block_id].value

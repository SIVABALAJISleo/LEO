"""
core/reversible_graph/cost_model.py
===================================
Hardware cache-line pressure and arithmetic-intensity cost model tuned for
Intel Alder Lake / Raptor Lake (i5-12450H / i5-13420H) shared-memory laptops.
"""

from __future__ import annotations

from dataclasses import dataclass
import psutil


@dataclass(frozen=True)
class CacheTopology:
    """Measured/target cache hierarchy capacities in bytes."""

    cache_line_bytes: int = 64
    l1d_per_core_bytes: int = 48 * 1024
    l2_per_pcore_bytes: int = 1280 * 1024
    l3_shared_bytes: int = 12 * 1024 * 1024
    peak_mem_bw_gb_s: float = 40.0
    peak_fp32_gflops: float = 250.0


@dataclass(frozen=True)
class RematerializationDecision:
    """Scheduling verdict choosing between L2/L3 activation caching vs algebraic recompute."""

    strategy: str  # "CACHE_IN_L2_L3" | "INVERTIBLE_REMATERIALIZE"
    reason: str
    peak_activation_bytes_cached: int
    peak_activation_bytes_reversible: int
    estimated_dram_bytes_saved: int
    estimated_cache_pressure_frac: float
    estimated_recompute_ms: float
    estimated_dram_spill_ms: float


class RematerializationCostModel:
    """
    Determines whether retaining intermediate activations fits inside L2/L3 cache
    or spills to DRAM and should be algebraically reconstructed via RevNet coupling.
    """

    def __init__(self, topology: CacheTopology | None = None) -> None:
        self.topology = topology or CacheTopology()

    def decide_policy(
        self,
        num_layers: int,
        activation_bytes_per_layer: int,
        flops_per_layer: int,
        force_mode: str | None = None,
    ) -> RematerializationDecision:
        layers = max(1, int(num_layers))
        act_bytes = max(0, int(activation_bytes_per_layer))
        flops = max(0, int(flops_per_layer))

        cached_bytes = layers * act_bytes
        reversible_bytes = 2 * act_bytes  # Only terminal (Y1, Y2) pair lives across layers
        dram_saved = max(0, cached_bytes - reversible_bytes)

        # Account for available free system RAM as well as L3 shared cache ceiling
        avail_ram = int(psutil.virtual_memory().available)
        l3_budget = int(self.topology.l3_shared_bytes * 0.65)
        cache_pressure = float(cached_bytes) / float(max(1, l3_budget))

        # Estimate DRAM round-trip spill cost (read + write) vs recompute cost
        bytes_per_sec = self.topology.peak_mem_bw_gb_s * 1e9
        flops_per_sec = self.topology.peak_fp32_gflops * 1e9
        dram_spill_ms = (float(dram_saved * 2) / max(1.0, bytes_per_sec)) * 1000.0
        recompute_ms = (float(max(0, layers - 1) * flops) / max(1.0, flops_per_sec)) * 1000.0

        if force_mode in ("CACHE_IN_L2_L3", "INVERTIBLE_REMATERIALIZE"):
            strategy = force_mode
            reason = f"Explicitly pinned to {force_mode} by caller"
        elif cached_bytes <= self.topology.l2_per_pcore_bytes:
            strategy = "CACHE_IN_L2_L3"
            reason = (
                f"Full activation stack ({cached_bytes / 1024.0:.1f} KB) fits inside single "
                f"P-core L2 cache ({self.topology.l2_per_pcore_bytes // 1024} KB); caching beats recompute."
            )
        elif cached_bytes > int(avail_ram * 0.25) or cached_bytes > l3_budget:
            strategy = "INVERTIBLE_REMATERIALIZE"
            reason = (
                f"Activation stack ({cached_bytes / (1024.0 * 1024.0):.2f} MB) exceeds L3 residency "
                f"budget ({l3_budget / (1024.0 * 1024.0):.2f} MB); algebraic RevNet inverse saves "
                f"{dram_saved / (1024.0 * 1024.0):.2f} MB."
            )
        elif dram_spill_ms > recompute_ms and layers >= 3:
            strategy = "INVERTIBLE_REMATERIALIZE"
            reason = (
                f"Memory spill time ({dram_spill_ms:.3f} ms) exceeds inverse recompute "
                f"({recompute_ms:.3f} ms)."
            )
        else:
            strategy = "CACHE_IN_L2_L3"
            reason = "Within L3 budget with lower caching cost than recompute."

        return RematerializationDecision(
            strategy=strategy,
            reason=reason,
            peak_activation_bytes_cached=cached_bytes,
            peak_activation_bytes_reversible=reversible_bytes,
            estimated_dram_bytes_saved=dram_saved if strategy == "INVERTIBLE_REMATERIALIZE" else 0,
            estimated_cache_pressure_frac=cache_pressure,
            estimated_recompute_ms=recompute_ms,
            estimated_dram_spill_ms=dram_spill_ms,
        )

"""kernelsynth/planner.py: Stage 2 candidate vectorization / unroll / OpenMP schedule generator."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List

from kernelsynth.profiler import HardwareTargetProfile


@dataclass(frozen=True)
class ScheduleCandidate:
    op_name: str
    schedule_id: str
    unroll: int
    use_openmp: bool
    simd_width: int = 8
    tile_size: int = 256
    prefetch: bool = False
    omp_schedule: str = "static"
    accum_chains: int = 1
    subgroup_pack: bool = False
    generation: int = 0
    parent_schedule_id: str = "root"


class SchedulePlanner:
    def generate_candidates(
        self,
        op_name: str,
        target: HardwareTargetProfile,
        max_candidates: int = 4,
    ) -> List[ScheduleCandidate]:
        width = 8 if target.avx2 else 1
        cands = [
            ScheduleCandidate(
                op_name, "g0_u2_t256_omp_st", unroll=2, use_openmp=True, simd_width=width,
                tile_size=256, prefetch=False, omp_schedule="static", accum_chains=1,
                subgroup_pack=False, generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u4_t512_omp_st", unroll=4, use_openmp=True, simd_width=width,
                tile_size=512, prefetch=True, omp_schedule="static", accum_chains=2,
                subgroup_pack=(target.opencl_eus > 0), generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u2_t128_single", unroll=2, use_openmp=False, simd_width=width,
                tile_size=128, prefetch=False, omp_schedule="static", accum_chains=1,
                subgroup_pack=False, generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u8_t512_omp_gd", unroll=8, use_openmp=True, simd_width=width,
                tile_size=512, prefetch=True, omp_schedule="guided", accum_chains=4,
                subgroup_pack=(target.opencl_eus > 0), generation=0, parent_schedule_id="root",
            ),
        ]
        return cands[: max(1, int(max_candidates))]

    def mutate_and_crossover(
        self,
        op_name: str,
        survivors: List[ScheduleCandidate],
        target: HardwareTargetProfile,
        gen: int,
        max_candidates: int = 4,
    ) -> List[ScheduleCandidate]:
        """Produce KernelSynth v3 evolutionary mutant and crossover children with unroll/tile/schedule mutations."""
        if not survivors:
            return []
        width = 8 if target.avx2 else 1
        top = survivors[0]
        second = survivors[1] if len(survivors) > 1 else top
        next_unroll_map = {1: 2, 2: 4, 4: 8, 8: 4}
        next_tile_map = {128: 256, 256: 512, 512: 128}
        next_accum_map = {1: 2, 2: 4, 4: 2}
        alt_sched = "guided" if top.omp_schedule == "static" else "static"
        next_tile = next_tile_map.get(top.tile_size, 256)

        proposals = [
            # Mutation 1: unroll factor step
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_u{next_unroll_map.get(top.unroll, 4)}_t{top.tile_size}_{top.omp_schedule[:2]}_ac{top.accum_chains}",
                unroll=next_unroll_map.get(top.unroll, 4),
                use_openmp=top.use_openmp,
                simd_width=width,
                tile_size=top.tile_size,
                prefetch=top.prefetch,
                omp_schedule=top.omp_schedule,
                accum_chains=top.accum_chains,
                subgroup_pack=top.subgroup_pack,
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Mutation 2: L1/L2 tile blocking + prefetch/schedule shift
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_t{next_tile}_pf{int(not top.prefetch)}_{alt_sched[:2]}_u{top.unroll}",
                unroll=top.unroll,
                use_openmp=True,
                simd_width=width,
                tile_size=next_tile,
                prefetch=not top.prefetch,
                omp_schedule=alt_sched,
                accum_chains=top.accum_chains,
                subgroup_pack=top.subgroup_pack,
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Mutation 3: multi-accumulator chains + subgroup packing hint
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_ac{next_accum_map.get(top.accum_chains, 2)}_t{next_tile}_u{top.unroll}",
                unroll=top.unroll,
                use_openmp=top.use_openmp,
                simd_width=width,
                tile_size=next_tile,
                prefetch=True,
                omp_schedule=top.omp_schedule,
                accum_chains=next_accum_map.get(top.accum_chains, 2),
                subgroup_pack=(not top.subgroup_pack),
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Crossover: combine winner's unroll/tile with runner-up's prefetch/omp_schedule
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_xover_u{top.unroll}_t{second.tile_size}_pf{int(second.prefetch)}_{second.omp_schedule[:2]}",
                unroll=top.unroll,
                use_openmp=(top.use_openmp or second.use_openmp),
                simd_width=width,
                tile_size=second.tile_size,
                prefetch=second.prefetch,
                omp_schedule=second.omp_schedule,
                accum_chains=max(top.accum_chains, second.accum_chains),
                subgroup_pack=(top.subgroup_pack or second.subgroup_pack),
                generation=gen,
                parent_schedule_id=f"{top.schedule_id}+{second.schedule_id}",
            ),
        ]

        seen = set()
        unique: List[ScheduleCandidate] = []
        for c in proposals:
            sig = (c.unroll, c.tile_size, c.use_openmp, c.prefetch, c.omp_schedule, c.accum_chains)
            if sig not in seen:
                seen.add(sig)
                unique.append(c)
        return unique[: max(1, int(max_candidates))]

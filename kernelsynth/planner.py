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
    prefetch: bool = False
    omp_schedule: str = "static"
    accum_chains: int = 1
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
                op_name, "g0_u2_omp_st", unroll=2, use_openmp=True, simd_width=width,
                prefetch=False, omp_schedule="static", accum_chains=1, generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u4_omp_st", unroll=4, use_openmp=True, simd_width=width,
                prefetch=True, omp_schedule="static", accum_chains=2, generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u2_single", unroll=2, use_openmp=False, simd_width=width,
                prefetch=False, omp_schedule="static", accum_chains=1, generation=0, parent_schedule_id="root",
            ),
            ScheduleCandidate(
                op_name, "g0_u8_omp_gd", unroll=8, use_openmp=True, simd_width=width,
                prefetch=True, omp_schedule="guided", accum_chains=4, generation=0, parent_schedule_id="root",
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
        """Produce AlphaEvolve-style mutant and crossover children from top generation survivors."""
        if not survivors:
            return []
        width = 8 if target.avx2 else 1
        top = survivors[0]
        second = survivors[1] if len(survivors) > 1 else top
        next_unroll_map = {1: 2, 2: 4, 4: 8, 8: 4}
        next_accum_map = {1: 2, 2: 4, 4: 2}
        alt_sched = "guided" if top.omp_schedule == "static" else "static"

        proposals = [
            # Mutation 1: unroll factor step
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_u{next_unroll_map.get(top.unroll, 4)}_{top.omp_schedule[:2]}_ac{top.accum_chains}",
                unroll=next_unroll_map.get(top.unroll, 4),
                use_openmp=top.use_openmp,
                simd_width=width,
                prefetch=top.prefetch,
                omp_schedule=top.omp_schedule,
                accum_chains=top.accum_chains,
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Mutation 2: toggle hardware prefetch hint + OpenMP schedule
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_pf{int(not top.prefetch)}_{alt_sched[:2]}_u{top.unroll}",
                unroll=top.unroll,
                use_openmp=True,
                simd_width=width,
                prefetch=not top.prefetch,
                omp_schedule=alt_sched,
                accum_chains=top.accum_chains,
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Mutation 3: multi-accumulator chains to break loop-carried FMA dependency
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_mut_ac{next_accum_map.get(top.accum_chains, 2)}_pf1_u{top.unroll}",
                unroll=top.unroll,
                use_openmp=top.use_openmp,
                simd_width=width,
                prefetch=True,
                omp_schedule=top.omp_schedule,
                accum_chains=next_accum_map.get(top.accum_chains, 2),
                generation=gen,
                parent_schedule_id=top.schedule_id,
            ),
            # Crossover: combine winner's unroll/accum with runner-up's prefetch/omp_schedule
            ScheduleCandidate(
                op_name=op_name,
                schedule_id=f"g{gen}_xover_u{top.unroll}_pf{int(second.prefetch)}_{second.omp_schedule[:2]}",
                unroll=top.unroll,
                use_openmp=(top.use_openmp or second.use_openmp),
                simd_width=width,
                prefetch=second.prefetch,
                omp_schedule=second.omp_schedule,
                accum_chains=max(top.accum_chains, second.accum_chains),
                generation=gen,
                parent_schedule_id=f"{top.schedule_id}+{second.schedule_id}",
            ),
        ]

        seen = set()
        unique: List[ScheduleCandidate] = []
        for c in proposals:
            sig = (c.unroll, c.use_openmp, c.prefetch, c.omp_schedule, c.accum_chains)
            if sig not in seen:
                seen.add(sig)
                unique.append(c)
        return unique[: max(1, int(max_candidates))]

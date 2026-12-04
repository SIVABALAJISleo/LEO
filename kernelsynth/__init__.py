"""
kernelsynth
===========
Layer 4: 4-Stage Autonomous Kernel Synthesis Pipeline
(Profiler -> Planner -> Codegen -> Verifier) with persistent cache and >=1.10x gate.
"""

from kernelsynth.cache import KernelCache
from kernelsynth.codegen import KernelCodegen, SynthesisCompileError, SynthesisTimeoutError
from kernelsynth.planner import ScheduleCandidate, SchedulePlanner
from kernelsynth.profiler import HardwareTargetProfile, profile_target
from kernelsynth.verifier import KernelSynthEngine, SynthesisResult

__all__ = [
    "HardwareTargetProfile",
    "KernelCache",
    "KernelCodegen",
    "KernelSynthEngine",
    "ScheduleCandidate",
    "SchedulePlanner",
    "SynthesisCompileError",
    "SynthesisResult",
    "SynthesisTimeoutError",
    "profile_target",
]

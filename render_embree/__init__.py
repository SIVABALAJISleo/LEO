"""
render_embree
=============
Zero-dGPU CPU AVX2 BVH Ray Tracer + Joint Cross-Bilateral A-Trous (OIDN-formulated) Denoiser
+ Temporal Frame-Delta Tile Reuse, plus optional external Embree4/OIDN library hooks.
"""

from render_embree.raytrace_pipeline import (
    RenderFrameMetrics,
    compile_render_kernel,
    run_render_embree_suite,
)

__all__ = [
    "RenderFrameMetrics",
    "compile_render_kernel",
    "run_render_embree_suite",
]

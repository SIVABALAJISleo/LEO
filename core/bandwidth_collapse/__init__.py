"""
core/bandwidth_collapse/__init__.py
===================================
Pillar 2: Bandwidth-Collapse Compression, Cache-Aligned Sub-Byte Quantization,
AVX2 VPSHUFB Lookup-Table (LUT) MatMul Kernels, and Entropy-Gated Delta Encoding.
"""

from .native_bridge import (
    BandwidthCollapseNative,
    get_bandwidth_native,
    build_lut_kernels,
)
from .quantizer import (
    QuantizedTernaryMatrix,
    QuantizedInt4Matrix,
    SubByteQuantizer,
    alloc_aligned_array,
)
from .delta_codec import (
    DeltaEncodingReport,
    EntropyGatedDeltaCodec,
)

__all__ = [
    "BandwidthCollapseNative",
    "DeltaEncodingReport",
    "EntropyGatedDeltaCodec",
    "QuantizedInt4Matrix",
    "QuantizedTernaryMatrix",
    "SubByteQuantizer",
    "alloc_aligned_array",
    "build_lut_kernels",
    "get_bandwidth_native",
]

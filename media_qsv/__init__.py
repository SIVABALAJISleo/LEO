"""
media_qsv
=========
Native Intel Quick Sync Video (oneVPL / FFmpeg QSV) hardware transcoding module
with exact frame-level PSNR/SSIM verification and CPU-vs-QSV latency/energy reporting.
"""

from media_qsv.qsv_pipeline import (
    MediaTranscodeResult,
    compute_psnr,
    compute_ssim,
    discover_ffmpeg,
    probe_qsv_capabilities,
    run_media_qsv_suite,
)

__all__ = [
    "MediaTranscodeResult",
    "compute_psnr",
    "compute_ssim",
    "discover_ffmpeg",
    "probe_qsv_capabilities",
    "run_media_qsv_suite",
]

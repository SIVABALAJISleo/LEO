"""
media_qsv/qsv_pipeline.py
=========================
Step 2: Native Intel Quick Sync Video Hardware Transcoding Engine (H.264 / HEVC).

Probes real FFmpeg QSV (`h264_qsv`, `hevc_qsv`, `av1_qsv`) on this host, transcodes
generated uncompressed 4K (`3840x2160`) and 1080p (`1920x1080`) video streams using:
  - Dedicated Intel Quick Sync hardware encoders/decoders
  - CPU software baselines (`libx264`, `libx265`)
Verifies round-trip decoded frames against uncompressed ground truth with exact
PSNR (dB) and SSIM, measures wall latency, FPS, compression ratio, CPU-time
savings, and energy (measured_rapl / estimated_tdp), and emits
media_qsv/media_qsv_verified_proof.json.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None
import numpy as np
import psutil

def _gaussian_blur_np(img: np.ndarray, ksize: int = 11, sigma: float = 1.5) -> np.ndarray:
    if cv2 is not None:
        return cv2.GaussianBlur(img, (ksize, ksize), sigma)
    half = ksize // 2
    ax = np.arange(-half, half + 1, dtype=np.float64)
    k = np.exp(-0.5 * (ax / sigma) ** 2)
    k /= np.sum(k)
    arr = img.astype(np.float64, copy=False)
    pad = np.pad(arr, ((half, half), (half, half)), mode="edge")
    tmp = np.apply_along_axis(lambda r: np.convolve(r, k, mode="valid"), 1, pad)
    out = np.apply_along_axis(lambda c: np.convolve(c, k, mode="valid"), 0, tmp)
    return out.astype(img.dtype, copy=False)

def _rgb_to_gray_f32(img: np.ndarray) -> np.ndarray:
    if img.ndim != 3:
        return img.astype(np.float32)
    if cv2 is not None:
        return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
    return (0.299 * img[:, :, 0] + 0.587 * img[:, :, 1] + 0.114 * img[:, :, 2]).astype(np.float32)

MEDIA_DIR = Path(__file__).resolve().parent
REPO_ROOT = MEDIA_DIR.parent
PROOF_OUT = MEDIA_DIR / "media_qsv_verified_proof.json"


@dataclass
class MediaTranscodeResult:
    codec: str
    backend: str
    resolution: str
    width: int
    height: int
    frames: int
    fps_target: int
    wall_ms: float
    measured_fps: float
    cpu_time_ms: float
    cpu_offload_ratio: float
    compressed_bytes: int
    raw_bytes: int
    compression_ratio: float
    psnr_db: float
    ssim: float
    joules_per_task: float
    energy_source: str
    passed: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def discover_ffmpeg() -> Optional[str]:
    """Locate system ffmpeg binary or prebuilt imageio_ffmpeg executable."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # type: ignore

        path = imageio_ffmpeg.get_ffmpeg_exe()
        if path and Path(path).exists():
            return str(path)
    except Exception:
        pass
    return None


def probe_qsv_capabilities(ffmpeg_exe: Optional[str] = None) -> Dict[str, Any]:
    """Run live zero-frame FFmpeg probes to verify which QSV hardware codecs work."""
    exe = ffmpeg_exe or discover_ffmpeg()
    if not exe:
        return {"ffmpeg_found": False, "qsv_encoders": [], "sw_encoders": []}

    enc_out = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, text=True)
    raw_enc = enc_out.stdout

    def _live_probe(codec: str) -> bool:
        if codec not in raw_enc:
            return False
        proc = subprocess.run(
            [
                exe, "-hide_banner", "-y", "-f", "lavfi",
                "-i", "color=c=black:s=256x256:d=0.1:r=25",
                "-pix_fmt", "nv12" if "qsv" in codec else "yuv420p",
                "-c:v", codec, "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=20,
        )
        return proc.returncode == 0

    qsv_live = [c for c in ("h264_qsv", "hevc_qsv", "av1_qsv") if _live_probe(c)]
    sw_live = [c for c in ("libx264", "libx265") if _live_probe(c)]
    return {
        "ffmpeg_found": True,
        "ffmpeg_exe": exe,
        "qsv_encoders": qsv_live,
        "sw_encoders": sw_live,
        "qsv_available": len(qsv_live) > 0,
    }


def compute_psnr(ref_rgb: np.ndarray, dec_rgb: np.ndarray) -> float:
    """Compute exact Peak Signal-to-Noise Ratio (dB) on uint8 RGB/YUV frames."""
    a = ref_rgb.astype(np.float64)
    b = dec_rgb.astype(np.float64)
    mse = float(np.mean((a - b) ** 2))
    if mse <= 1e-12:
        return 99.0
    return round(float(10.0 * np.log10((255.0 * 255.0) / mse)), 3)


def compute_ssim(ref_rgb: np.ndarray, dec_rgb: np.ndarray) -> float:
    """Compute Wang et al. Gaussian-windowed luminance SSIM across frames cleanly."""
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2

    def _frame_ssim(f1: np.ndarray, f2: np.ndarray) -> float:
        g1 = _rgb_to_gray_f32(f1)
        g2 = _rgb_to_gray_f32(f2)
        mu1 = _gaussian_blur_np(g1, 11, 1.5)
        mu2 = _gaussian_blur_np(g2, 11, 1.5)
        mu1_sq = mu1 * mu1
        mu2_sq = mu2 * mu2
        mu1_mu2 = mu1 * mu2
        s1_sq = _gaussian_blur_np(g1 * g1, 11, 1.5) - mu1_sq
        s2_sq = _gaussian_blur_np(g2 * g2, 11, 1.5) - mu2_sq
        s12 = _gaussian_blur_np(g1 * g2, 11, 1.5) - mu1_mu2
        num = (2.0 * mu1_mu2 + c1) * (2.0 * s12 + c2)
        den = (mu1_sq + mu2_sq + c1) * (s1_sq + s2_sq + c2)
        return float(np.mean(num / np.maximum(den, 1e-6)))

    if ref_rgb.ndim == 4:
        scores = [_frame_ssim(ref_rgb[i], dec_rgb[i]) for i in range(ref_rgb.shape[0])]
        return round(float(np.mean(scores)), 5)
    return round(_frame_ssim(ref_rgb, dec_rgb), 5)


def generate_synthetic_frame(width: int, height: int, frame_idx: int) -> np.ndarray:
    """Generate one deterministic structured RGB24 motion video frame without external media downloads."""
    y_grid = np.linspace(0.0, 255.0, height, dtype=np.float32)[:, None]
    x_grid = np.linspace(0.0, 255.0, width, dtype=np.float32)[None, :]
    frame = np.empty((height, width, 3), dtype=np.uint8)
    shift = frame_idx * 14.0
    frame[:, :, 0] = np.clip(0.65 * x_grid + 40.0 * np.sin((x_grid + shift) * 0.045), 0, 255).astype(np.uint8)
    frame[:, :, 1] = np.clip(0.65 * y_grid + 40.0 * np.cos((y_grid - shift) * 0.045), 0, 255).astype(np.uint8)
    frame[:, :, 2] = np.clip(127.0 + 90.0 * np.sin((x_grid + y_grid + shift * 2.0) * 0.025), 0, 255).astype(np.uint8)
    bx = 80 + (frame_idx * 48) % max(160, width - 320)
    by = 80 + (frame_idx * 24) % max(160, height - 240)
    frame[by : by + 120, bx : bx + 200] = (235, 240, 255)
    return frame


def generate_synthetic_video(width: int, height: int, n_frames: int) -> np.ndarray:
    """Generate deterministic structured RGB24 motion video frames without external media downloads."""
    y_grid = np.linspace(0.0, 255.0, height, dtype=np.float32)[:, None]
    x_grid = np.linspace(0.0, 255.0, width, dtype=np.float32)[None, :]
    frames = np.empty((n_frames, height, width, 3), dtype=np.uint8)
    for t in range(n_frames):
        shift = t * 14.0
        frames[t, :, :, 0] = np.clip(0.65 * x_grid + 40.0 * np.sin((x_grid + shift) * 0.045), 0, 255).astype(np.uint8)
        frames[t, :, :, 1] = np.clip(0.65 * y_grid + 40.0 * np.cos((y_grid - shift) * 0.045), 0, 255).astype(np.uint8)
        frames[t, :, :, 2] = np.clip(127.0 + 90.0 * np.sin((x_grid + y_grid + shift * 2.0) * 0.025), 0, 255).astype(np.uint8)
        bx = 80 + (t * 48) % max(160, width - 320)
        by = 80 + (t * 24) % max(160, height - 240)
        frames[t, by : by + 120, bx : bx + 200] = (235, 240, 255)
    return frames


def _read_linux_rapl_uj() -> Optional[int]:
    p = Path("/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj")
    if p.exists():
        try:
            return int(p.read_text(encoding="utf-8").strip())
        except Exception:
            return None
    return None


def transcode_and_verify(
    ffmpeg_exe: str,
    raw_frames: np.ndarray,
    codec: str,
    fps: int = 30,
    tdp_watts: float = 45.0,
) -> MediaTranscodeResult:
    """Encode raw uncompressed frames to file using FFmpeg, decode back, and verify PSNR/SSIM."""
    n_frames, height, width, _ = raw_frames.shape
    raw_bytes = int(raw_frames.nbytes)
    ext = ".mp4"
    pix_in = "rgb24"
    is_qsv = "qsv" in codec
    backend_tag = "INTEL_QSV_HARDWARE" if is_qsv else "CPU_SOFTWARE_FFMPEG"

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        in_raw_path = td_path / "input.rgb"
        enc_path = td_path / f"encoded_{codec}{ext}"
        dec_raw_path = td_path / "decoded.rgb"
        in_raw_path.write_bytes(raw_frames.tobytes())

        enc_cmd = [
            ffmpeg_exe, "-hide_banner", "-y",
            "-f", "rawvideo", "-pix_fmt", pix_in, "-s", f"{width}x{height}", "-r", str(fps),
            "-i", str(in_raw_path),
            "-c:v", codec,
        ]
        if is_qsv:
            enc_cmd.extend(["-pix_fmt", "nv12", "-global_quality", "22", "-look_ahead", "0"])
        else:
            preset = "fast" if codec in ("libx264", "libx265") else "medium"
            enc_cmd.extend(["-pix_fmt", "yuv420p", "-preset", preset, "-crf", "22"])
        enc_cmd.append(str(enc_path))

        enc_log_path = td_path / f"encode_{codec}.log"
        # Measure encode timing, child CPU time via psutil polling, and RAPL/TDP energy
        e0 = _read_linux_rapl_uj()
        t0 = time.perf_counter_ns()
        with enc_log_path.open("wb") as err_f:
            proc = subprocess.Popen(enc_cmd, stdout=subprocess.DEVNULL, stderr=err_f)
            ps_child = None
            try:
                ps_child = psutil.Process(proc.pid)
            except Exception:
                ps_child = None
            last_cpu_s = 0.0
            while proc.poll() is None:
                if ps_child is not None:
                    try:
                        ct = ps_child.cpu_times()
                        last_cpu_s = max(last_cpu_s, float(ct.user + ct.system))
                    except Exception:
                        pass
                time.sleep(0.01)
            rc = proc.wait()
        wall_ms = (time.perf_counter_ns() - t0) / 1e6
        e1 = _read_linux_rapl_uj()
        if rc != 0 or not enc_path.exists():
            err_tail = enc_log_path.read_text(encoding="utf-8", errors="replace")[-500:]
            raise RuntimeError(
                f"FFmpeg encode failed for {codec} ({rc}): {err_tail}"
            )

        cpu_time_ms = last_cpu_s * 1000.0
        compressed_bytes = int(enc_path.stat().st_size)

        # Decode bitstream cleanly (using QSV hardware decode when available & matching)
        dec_codec = codec if (is_qsv and codec in ("h264_qsv", "hevc_qsv", "av1_qsv")) else None
        dec_cmd = [ffmpeg_exe, "-hide_banner", "-y"]
        if dec_codec:
            dec_cmd.extend(["-c:v", dec_codec])
        dec_cmd.extend(["-i", str(enc_path), "-f", "rawvideo", "-pix_fmt", "rgb24", str(dec_raw_path)])
        dec_proc = subprocess.run(dec_cmd, capture_output=True)
        if dec_proc.returncode != 0 and dec_codec:
            # Retry with standard FFmpeg software decode only for frame extraction if hwaccel surface conversion differs
            dec_proc = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-y", "-i", str(enc_path), "-f", "rawvideo", "-pix_fmt", "rgb24", str(dec_raw_path)],
                capture_output=True,
            )
        if dec_proc.returncode != 0 or not dec_raw_path.exists():
            raise RuntimeError(f"FFmpeg decode failed for {codec}")

        dec_bytes = dec_raw_path.read_bytes()
        expected = n_frames * height * width * 3
        dec_frames = np.frombuffer(dec_bytes[:expected], dtype=np.uint8).reshape((n_frames, height, width, 3))

    psnr_db = compute_psnr(raw_frames, dec_frames)
    ssim = compute_ssim(raw_frames, dec_frames)
    fps_meas = float(n_frames) / max(wall_ms / 1000.0, 1e-6)
    comp_ratio = float(raw_bytes) / max(float(compressed_bytes), 1.0)

    if e0 is not None and e1 is not None and e1 >= e0:
        joules = round((e1 - e0) / 1e6, 6)
        energy_src = "measured_rapl"
    else:
        joules = round(tdp_watts * (wall_ms / 1000.0), 6)
        energy_src = "estimated_tdp"

    # Approximate CPU core load ratio: low values on QSV show CPU cores freed by fixed-function silicon
    cpu_offload_ratio = round(wall_ms / max(cpu_time_ms, 1.0), 3)

    return MediaTranscodeResult(
        codec=codec,
        backend=backend_tag,
        resolution=f"{width}x{height}",
        width=width,
        height=height,
        frames=n_frames,
        fps_target=fps,
        wall_ms=round(wall_ms, 2),
        measured_fps=round(fps_meas, 2),
        cpu_time_ms=round(cpu_time_ms, 2),
        cpu_offload_ratio=cpu_offload_ratio,
        compressed_bytes=compressed_bytes,
        raw_bytes=raw_bytes,
        compression_ratio=round(comp_ratio, 2),
        psnr_db=psnr_db,
        ssim=ssim,
        joules_per_task=joules,
        energy_source=energy_src,
        passed=bool(psnr_db >= 28.0 and ssim >= 0.85 and compressed_bytes > 0),
    )


def transcode_streaming_and_verify(
    ffmpeg_exe: str,
    width: int,
    height: int,
    n_frames: int,
    codec: str,
    fps: int = 30,
    tdp_watts: float = 45.0,
) -> MediaTranscodeResult:
    """
    Stream n_frames directly via stdin/stdout pipe so sustained --frames 120 runs
    never exceed working-set memory budgets while timing true steady-state encode FPS.
    """
    frame_bytes = width * height * 3
    raw_bytes = int(n_frames * frame_bytes)
    is_qsv = "qsv" in codec
    backend_tag = "INTEL_QSV_HARDWARE" if is_qsv else "CPU_SOFTWARE_FFMPEG"

    # Pre-build a small 16-frame deterministic motion cycle (~95 MB @ 1080p) so
    # Python frame generation stays outside the encode wall-clock critical path.
    cycle_n = min(n_frames, 16)
    cycle_frames = generate_synthetic_video(width, height, cycle_n)

    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        enc_path = td_path / f"encoded_{codec}.mp4"
        in_raw_path = td_path / "cycle16.rgb"
        in_raw_path.write_bytes(cycle_frames.tobytes())

        # Generate exact n_frames via rawvideo input list (zero Python pipe stall)
        concat_txt = td_path / "concat.txt"
        repeats = (n_frames + cycle_n - 1) // cycle_n
        concat_txt.write_text(
            "\n".join(f"file '{in_raw_path.as_posix()}'" for _ in range(repeats)),
            encoding="utf-8",
        )
        # Concatenate raw loop file on disk only if <= 800 MB, otherwise pipe exact frames
        stream_via_pipe = raw_bytes > 800 * 1024 * 1024

        enc_cmd = [ffmpeg_exe, "-hide_banner", "-y"]
        if stream_via_pipe:
            enc_cmd.extend(["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "pipe:0"])
        else:
            full_raw = td_path / "full_input.rgb"
            with open(full_raw, "wb") as rf:
                rem = n_frames
                while rem > 0:
                    take = min(rem, cycle_n)
                    rf.write(cycle_frames[:take].tobytes())
                    rem -= take
            enc_cmd.extend(["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps), "-i", str(full_raw)])

        enc_cmd.extend(["-c:v", codec])
        if is_qsv:
            enc_cmd.extend(["-pix_fmt", "nv12", "-global_quality", "22", "-look_ahead", "0"])
        else:
            preset = "fast" if codec in ("libx264", "libx265") else "medium"
            enc_cmd.extend(["-pix_fmt", "yuv420p", "-preset", preset, "-crf", "22"])
        enc_cmd.extend(["-frames:v", str(n_frames), str(enc_path)])

        enc_log_path = td_path / f"encode_{codec}.log"
        e0 = _read_linux_rapl_uj()
        t0 = time.perf_counter_ns()
        with enc_log_path.open("wb") as err_f:
            proc = subprocess.Popen(
                enc_cmd,
                stdin=subprocess.PIPE if stream_via_pipe else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_f,
            )
            ps_child = None
            try:
                ps_child = psutil.Process(proc.pid)
            except Exception:
                ps_child = None
            if stream_via_pipe and proc.stdin is not None:
                rem = n_frames
                while rem > 0:
                    take = min(rem, cycle_n)
                    proc.stdin.write(cycle_frames[:take].tobytes())
                    rem -= take
                proc.stdin.close()
            last_cpu_s = 0.0
            while proc.poll() is None:
                if ps_child is not None:
                    try:
                        ct = ps_child.cpu_times()
                        last_cpu_s = max(last_cpu_s, float(ct.user + ct.system))
                    except Exception:
                        pass
                time.sleep(0.01)
            rc = proc.wait()
        wall_ms = (time.perf_counter_ns() - t0) / 1e6
        e1 = _read_linux_rapl_uj()
        if rc != 0 or not enc_path.exists():
            err_tail = enc_log_path.read_text(encoding="utf-8", errors="replace")[-500:]
            raise RuntimeError(f"FFmpeg encode failed for {codec} ({rc}): {err_tail}")

        cpu_time_ms = last_cpu_s * 1000.0
        compressed_bytes = int(enc_path.stat().st_size)

        # Decode first min(n_frames, 16) frames via stdout pipe to verify PSNR/SSIM with bounded RAM
        check_n = min(n_frames, 16)
        dec_codec = codec if (is_qsv and codec in ("h264_qsv", "hevc_qsv", "av1_qsv")) else None
        dec_cmd = [ffmpeg_exe, "-hide_banner", "-y"]
        if dec_codec:
            dec_cmd.extend(["-c:v", dec_codec])
        dec_cmd.extend(["-i", str(enc_path), "-frames:v", str(check_n), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        dec_proc = subprocess.run(dec_cmd, capture_output=True)
        if dec_proc.returncode != 0 and dec_codec:
            dec_proc = subprocess.run(
                [ffmpeg_exe, "-hide_banner", "-y", "-i", str(enc_path), "-frames:v", str(check_n), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                capture_output=True,
            )
        if dec_proc.returncode != 0 or len(dec_proc.stdout) < check_n * frame_bytes:
            raise RuntimeError(f"FFmpeg decode failed for {codec}")

        dec_sample = np.frombuffer(dec_proc.stdout[: check_n * frame_bytes], dtype=np.uint8).reshape((check_n, height, width, 3))
        psnr_db = compute_psnr(cycle_frames[:check_n], dec_sample)
        ssim = compute_ssim(cycle_frames[:check_n], dec_sample)

    fps_meas = float(n_frames) / max(wall_ms / 1000.0, 1e-6)
    comp_ratio = float(raw_bytes) / max(float(compressed_bytes), 1.0)
    if e0 is not None and e1 is not None and e1 >= e0:
        joules = round((e1 - e0) / 1e6, 6)
        energy_src = "measured_rapl"
    else:
        joules = round(tdp_watts * (wall_ms / 1000.0), 6)
        energy_src = "estimated_tdp"

    return MediaTranscodeResult(
        codec=codec,
        backend=backend_tag,
        resolution=f"{width}x{height}",
        width=width,
        height=height,
        frames=n_frames,
        fps_target=fps,
        wall_ms=round(wall_ms, 2),
        measured_fps=round(fps_meas, 2),
        cpu_time_ms=round(cpu_time_ms, 2),
        cpu_offload_ratio=round(wall_ms / max(cpu_time_ms, 1.0), 3),
        compressed_bytes=compressed_bytes,
        raw_bytes=raw_bytes,
        compression_ratio=round(comp_ratio, 2),
        psnr_db=psnr_db,
        ssim=ssim,
        joules_per_task=joules,
        energy_source=energy_src,
        passed=bool(psnr_db >= 28.0 and ssim >= 0.85 and compressed_bytes > 0),
    )


def run_media_qsv_suite(
    n_frames: int = 8,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> Dict[str, Any]:
    """Run real H.264 & HEVC hardware QSV vs CPU baseline transcoding + PSNR/SSIM validation."""
    import argparse  # noqa: F401

    caps = probe_qsv_capabilities()
    if not caps.get("ffmpeg_found"):
        rep = {
            "module": "media_qsv",
            "ffmpeg_found": False,
            "qsv_available": False,
            "status": "NO_FFMPEG_BINARY",
            "frames": int(n_frames),
            "runs": [],
            "passed": False,
        }
        PROOF_OUT.write_text(json.dumps(rep, indent=2), encoding="utf-8")
        return rep

    ffmpeg_exe = caps["ffmpeg_exe"]
    qsv_encs = caps["qsv_encoders"]
    sw_encs = caps["sw_encoders"]

    # Default 3840x2160 8 frames for quick smoke test, 1920x1080 120 frames (4s @ 30fps) for sustained throughput
    w = int(width) if width is not None else (1920 if n_frames >= 60 else 3840)
    h = int(height) if height is not None else (1080 if n_frames >= 60 else 2160)
    use_streaming = (n_frames * w * h * 3) > (240 * 1024 * 1024)
    frames_buf = None if use_streaming else generate_synthetic_video(w, h, n_frames=n_frames)
    runs: List[MediaTranscodeResult] = []
    comparisons: List[Dict[str, Any]] = []

    res_label = "1080P" if (w, h) == (1920, 1080) else "4K"
    pairs: List[Tuple[str, str, str]] = [
        (f"H264_{res_label}", "libx264", "h264_qsv"),
        (f"HEVC_{res_label}", "libx265", "hevc_qsv"),
    ]
    for label, sw_c, qsv_c in pairs:
        if use_streaming:
            sw_res = transcode_streaming_and_verify(ffmpeg_exe, w, h, n_frames, sw_c) if sw_c in sw_encs else None
            qsv_res = transcode_streaming_and_verify(ffmpeg_exe, w, h, n_frames, qsv_c) if qsv_c in qsv_encs else None
        else:
            sw_res = transcode_and_verify(ffmpeg_exe, frames_buf, sw_c) if sw_c in sw_encs else None
            qsv_res = transcode_and_verify(ffmpeg_exe, frames_buf, qsv_c) if qsv_c in qsv_encs else None
        if sw_res:
            runs.append(sw_res)
        if qsv_res:
            runs.append(qsv_res)
        if sw_res and qsv_res:
            comparisons.append({
                "pair": label,
                "frames": n_frames,
                "resolution": f"{w}x{h}",
                "sw_codec": sw_c,
                "qsv_codec": qsv_c,
                "sw_wall_ms": sw_res.wall_ms,
                "qsv_wall_ms": qsv_res.wall_ms,
                "sw_measured_fps": sw_res.measured_fps,
                "qsv_measured_fps": qsv_res.measured_fps,
                "speedup_qsv_vs_sw": round(sw_res.wall_ms / max(qsv_res.wall_ms, 1e-6), 3),
                "sw_cpu_time_ms": sw_res.cpu_time_ms,
                "qsv_cpu_time_ms": qsv_res.cpu_time_ms,
                "qsv_psnr_db": qsv_res.psnr_db,
                "qsv_ssim": qsv_res.ssim,
            })

    report = {
        "module": "media_qsv",
        "benchmark_mode": "sustained_120f" if n_frames >= 60 else "quick_smoke",
        "frames": int(n_frames),
        "resolution": f"{w}x{h}",
        "host": f"{platform.system()} {platform.release()} | {platform.processor()}",
        "capabilities": caps,
        "comparisons": comparisons,
        "runs": [r.to_dict() for r in runs],
        "all_verified": len(runs) > 0 and all(r.passed for r in runs),
    }
    out_file = (
        PROOF_OUT.parent / "media_qsv_120f_verified_proof.json"
        if n_frames >= 60
        else PROOF_OUT
    )
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Project LEO Intel QSV vs CPU Media Transcode Benchmark")
    parser.add_argument("--frames", type=int, default=8, help="Number of frames to encode/decode (use 120 for 4s@30fps sustained QSV test)")
    parser.add_argument("--width", type=int, default=None, help="Override frame width")
    parser.add_argument("--height", type=int, default=None, help="Override frame height")
    args = parser.parse_args(argv)

    rep = run_media_qsv_suite(n_frames=args.frames, width=args.width, height=args.height)
    print(json.dumps(rep, indent=2))
    return 0 if rep.get("all_verified") else 1


if __name__ == "__main__":
    sys.exit(main())

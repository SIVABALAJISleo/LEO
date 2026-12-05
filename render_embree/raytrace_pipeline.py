"""
render_embree/raytrace_pipeline.py
==================================
Step 3: Zero-dGPU CPU AVX2 SAH-BVH Ray Tracing + AOV-Guided A-Trous (OIDN-formulated)
Denoising + Temporal Frame-Delta Tile Reuse.

Benchmarks:
  1. High-quality converged ground-truth path trace (e.g. 64 spp)
  2. Low-sample noisy path trace (4 spp)
  3. 4 spp + Multi-Scale Albedo/Normal/Depth Joint Cross-Bilateral A-Trous Denoiser
  4. Temporal frame-delta camera step with 16x16 static tile reuse

Verifies PSNR & SSIM improvement over noisy 4 spp against 64 spp reference,
plus optional external Embree4/OIDN library discovery, emitting
render_embree/render_embree_verified_proof.json and output PNGs.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None
import numpy as np

def _write_rgb_png(path: Path, rgb_u8: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if cv2 is not None:
        cv2.imwrite(str(path), cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2BGR))
        return
    import struct
    import zlib

    h, w, _ = rgb_u8.shape
    raw = b"".join(b"\x00" + rgb_u8[y].tobytes() for y in range(h))

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
    path.write_bytes(png)

RENDER_DIR = Path(__file__).resolve().parent
REPO_ROOT = RENDER_DIR.parent
C_SRC = RENDER_DIR / "leo_embree_oidn_kernel.c"
LIB_EXT = ".dll" if platform.system() == "Windows" else ".so"
C_LIB = RENDER_DIR / f"leo_embree_oidn_kernel{LIB_EXT}"
OUT_DIR = RENDER_DIR / "out"
PROOF_OUT = RENDER_DIR / "render_embree_verified_proof.json"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class RenderFrameMetrics:
    mode: str
    width: int
    height: int
    spp: int
    tri_count: int
    wall_ms: float
    render_ms: float
    denoise_ms: float
    tiles_reused: int
    tiles_total: int
    psnr_vs_ref_db: float
    ssim_vs_ref: float
    joules_per_frame: float
    energy_source: str
    passed: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _tone_map_u8(hdr: np.ndarray) -> np.ndarray:
    """Reinhard + sRGB gamma tonemap converting linear HDR float32 to uint8 RGB."""
    lin = np.maximum(hdr, 0.0)
    mapped = lin / (1.0 + lin)
    srgb = np.power(np.clip(mapped, 0.0, 1.0), 1.0 / 2.2)
    return np.clip(srgb * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _compute_psnr(ref_u8: np.ndarray, test_u8: np.ndarray) -> float:
    a = ref_u8.astype(np.float64)
    b = test_u8.astype(np.float64)
    mse = float(np.mean((a - b) ** 2))
    if mse <= 1e-12:
        return 99.0
    return round(float(10.0 * np.log10((255.0 * 255.0) / mse)), 3)


def _gaussian_blur_f64(img: np.ndarray, ksize: int = 11, sigma: float = 1.5) -> np.ndarray:
    if cv2 is not None:
        return cv2.GaussianBlur(img, (ksize, ksize), sigma)
    half = ksize // 2
    ax = np.arange(-half, half + 1, dtype=np.float64)
    k = np.exp(-0.5 * (ax / sigma) ** 2)
    k /= np.sum(k)
    pad = np.pad(img.astype(np.float64, copy=False), ((half, half), (half, half)), mode="edge")
    tmp = np.apply_along_axis(lambda r: np.convolve(r, k, mode="valid"), 1, pad)
    return np.apply_along_axis(lambda c: np.convolve(c, k, mode="valid"), 0, tmp)


def _compute_ssim(ref_u8: np.ndarray, test_u8: np.ndarray) -> float:
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    if cv2 is not None:
        g1 = cv2.cvtColor(ref_u8, cv2.COLOR_RGB2GRAY).astype(np.float64)
        g2 = cv2.cvtColor(test_u8, cv2.COLOR_RGB2GRAY).astype(np.float64)
    else:
        g1 = (0.299 * ref_u8[:, :, 0] + 0.587 * ref_u8[:, :, 1] + 0.114 * ref_u8[:, :, 2]).astype(np.float64)
        g2 = (0.299 * test_u8[:, :, 0] + 0.587 * test_u8[:, :, 1] + 0.114 * test_u8[:, :, 2]).astype(np.float64)
    mu1 = _gaussian_blur_f64(g1, 11, 1.5)
    mu2 = _gaussian_blur_f64(g2, 11, 1.5)
    s1_sq = _gaussian_blur_f64(g1 * g1, 11, 1.5) - mu1 * mu1
    s2_sq = _gaussian_blur_f64(g2 * g2, 11, 1.5) - mu2 * mu2
    s12 = _gaussian_blur_f64(g1 * g2, 11, 1.5) - mu1 * mu2
    num = (2.0 * mu1 * mu2 + c1) * (2.0 * s12 + c2)
    den = (mu1 * mu1 + mu2 * mu2 + c1) * (s1_sq + s2_sq + c2)
    return round(float(np.mean(num / np.maximum(den, 1e-12))), 5)


def compile_render_kernel(force: bool = False) -> Dict[str, Any]:
    embedded_bin = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    if embedded_bin.exists() and str(embedded_bin) not in os.environ.get("PATH", ""):
        os.environ["PATH"] = str(embedded_bin) + os.pathsep + os.environ.get("PATH", "")

    used = None
    env = os.environ.copy()
    if embedded_bin.exists():
        b = str(embedded_bin)
        if b not in env.get("PATH", ""):
            env["PATH"] = b + os.pathsep + env.get("PATH", "")
    gcc_exe = shutil.which("gcc", path=env.get("PATH"))
    objdump_exe = shutil.which("objdump", path=env.get("PATH"))

    if not force and C_LIB.exists() and C_LIB.stat().st_mtime >= C_SRC.stat().st_mtime:
        used = "precompiled_reuse"
    else:
        if gcc_exe:
            for tag, flags in (
                ("gcc+avx2+fma+omp", ["-O3", "-mavx2", "-mfma", "-ffp-contract=off", "-fopenmp"]),
                ("gcc+avx2+fma", ["-O3", "-mavx2", "-mfma", "-ffp-contract=off"]),
            ):
                cmd = [gcc_exe, *flags, "-shared", "-fPIC", str(C_SRC), "-o", str(C_LIB), "-lm"]
                p = subprocess.run(cmd, env=env, capture_output=True, text=True)
                if p.returncode == 0 and C_LIB.exists():
                    used = tag
                    break
        if used is None:
            raise RuntimeError(f"Failed compiling {C_SRC}")

    ymm_in_asm = False
    if objdump_exe:
        dis = subprocess.run([objdump_exe, "-d", str(C_LIB)], env=env, capture_output=True, text=True)
        ymm_in_asm = ("ymm" in dis.stdout.lower())

    return {
        "compiler": used,
        "binary": str(C_LIB),
        "avx2_ymm_in_disassembly": ymm_in_asm,
    }


def _load_render_lib() -> ctypes.CDLL:
    if not C_LIB.exists() or C_LIB.stat().st_mtime < C_SRC.stat().st_mtime:
        compile_render_kernel(force=C_LIB.exists() and C_LIB.stat().st_mtime < C_SRC.stat().st_mtime)
    lib = ctypes.CDLL(str(C_LIB))
    lib.leo_render_scene_bvh.argtypes = [
        ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_float,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32), ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_render_scene_bvh.restype = ctypes.c_int32
    lib.leo_oidn_atrous_denoise.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_int32,
    ]
    lib.leo_oidn_atrous_denoise.restype = ctypes.c_int32
    lib.leo_render_scene_certified_prune.argtypes = [
        ctypes.c_int32, ctypes.c_int32, ctypes.c_int32, ctypes.c_float,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
    ]
    lib.leo_render_scene_certified_prune.restype = ctypes.c_int32
    lib.leo_cage_bvh_create.argtypes = [ctypes.c_int32]
    lib.leo_cage_bvh_create.restype = ctypes.c_void_p
    lib.leo_cage_bvh_full_rebuild_frame.argtypes = [ctypes.c_void_p, ctypes.c_float]
    lib.leo_cage_bvh_full_rebuild_frame.restype = ctypes.c_int32
    lib.leo_cage_bvh_refit_frame.argtypes = [ctypes.c_void_p, ctypes.c_float]
    lib.leo_cage_bvh_refit_frame.restype = ctypes.c_int32
    lib.leo_cage_bvh_trace_depths.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p]
    lib.leo_cage_bvh_trace_depths.restype = ctypes.c_int32
    lib.leo_cage_bvh_free.argtypes = [ctypes.c_void_p]
    lib.leo_cage_bvh_free.restype = None
    return lib


def _probe_external_embree_oidn() -> Dict[str, Any]:
    """Check whether standalone accessible embree/oidn DLLs or Blender WindowsApps exist."""
    env_emb = os.environ.get("EMBREE_DLL")
    env_oidn = os.environ.get("OIDN_DLL")
    blender_alias = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "blender-launcher.exe"
    return {
        "external_embree_dll_accessible": bool(env_emb and Path(env_emb).exists()),
        "external_oidn_dll_accessible": bool(env_oidn and Path(env_oidn).exists()),
        "blender_store_alias_present": blender_alias.exists(),
        "active_in_process_engine": "LEO_Native_AVX2_SAH_BVH_ATrous_AOV",
    }


def _read_rapl_uj() -> Optional[int]:
    p = Path("/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj")
    if p.exists():
        try:
            return int(p.read_text(encoding="utf-8").strip())
        except Exception:
            return None
    return None


def _energy_stats(wall_ms: float, e0: Optional[int], e1: Optional[int], tdp_watts: float = 45.0) -> Tuple[float, str]:
    if e0 is not None and e1 is not None and e1 >= e0:
        return round((e1 - e0) / 1e6, 6), "measured_rapl"
    return round(tdp_watts * (wall_ms / 1000.0), 6), "estimated_tdp"


def run_render_embree_suite(width: int = 384, height: int = 256) -> Dict[str, Any]:
    """
    Execute full zero-dGPU 3D path-tracing + AOV denoising + temporal delta comparison:
      1. 64 spp Reference ground truth
      2. 4 spp Noisy path trace
      3. 4 spp + Joint Cross-Bilateral A-Trous Denoiser
      4. Temporal delta camera shift (frame 1 reusing invariant background tiles + denoiser)
    """
    build_info = compile_render_kernel()
    lib = _load_render_lib()
    ext_probe = _probe_external_embree_oidn()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    npix = width * height
    rgb_ref = np.empty((height, width, 3), dtype=np.float32)
    alb_ref = np.empty_like(rgb_ref)
    nrm_ref = np.empty_like(rgb_ref)
    dep_ref = np.empty((height, width), dtype=np.float32)

    rgb_4 = np.empty_like(rgb_ref)
    alb_4 = np.empty_like(rgb_ref)
    nrm_4 = np.empty_like(rgb_ref)
    dep_4 = np.empty_like(dep_ref)
    den_4 = np.empty_like(rgb_ref)

    rgb_tmp = np.empty_like(rgb_ref)
    alb_tmp = np.empty_like(rgb_ref)
    nrm_tmp = np.empty_like(rgb_ref)
    dep_tmp = np.empty_like(dep_ref)
    den_tmp = np.empty_like(rgb_ref)

    reused = ctypes.c_int32(0)
    tot_tiles = ctypes.c_int32(0)
    tri_cnt = ctypes.c_int32(0)

    # Warmup small call
    lib.leo_render_scene_bvh(
        64, 64, 1, ctypes.c_float(0.0),
        rgb_tmp.ctypes.data, alb_tmp.ctypes.data, nrm_tmp.ctypes.data, dep_tmp.ctypes.data,
        None, None, 0, ctypes.byref(reused), ctypes.byref(tot_tiles), ctypes.byref(tri_cnt),
    )

    # 1. Converged 64 spp ground-truth reference
    e0 = _read_rapl_uj()
    t0 = time.perf_counter_ns()
    rc = lib.leo_render_scene_bvh(
        width, height, 64, ctypes.c_float(0.0),
        rgb_ref.ctypes.data, alb_ref.ctypes.data, nrm_ref.ctypes.data, dep_ref.ctypes.data,
        None, None, 0, ctypes.byref(reused), ctypes.byref(tot_tiles), ctypes.byref(tri_cnt),
    )
    if rc != 0:
        raise RuntimeError(f"64 spp render failed: {rc}")
    ref_ms = (time.perf_counter_ns() - t0) / 1e6
    e1 = _read_rapl_uj()
    ref_j, e_src = _energy_stats(ref_ms, e0, e1)
    ref_u8 = _tone_map_u8(rgb_ref)
    _write_rgb_png(OUT_DIR / "scene_ref_64spp.png", ref_u8)

    # 2. Fast 4 spp noisy path trace
    e0 = _read_rapl_uj()
    t0 = time.perf_counter_ns()
    rc = lib.leo_render_scene_bvh(
        width, height, 4, ctypes.c_float(0.0),
        rgb_4.ctypes.data, alb_4.ctypes.data, nrm_4.ctypes.data, dep_4.ctypes.data,
        None, None, 0, ctypes.byref(reused), ctypes.byref(tot_tiles), ctypes.byref(tri_cnt),
    )
    if rc != 0:
        raise RuntimeError(f"4 spp render failed: {rc}")
    n4_ms = (time.perf_counter_ns() - t0) / 1e6
    e1 = _read_rapl_uj()
    n4_j, _ = _energy_stats(n4_ms, e0, e1)
    n4_u8 = _tone_map_u8(rgb_4)
    _write_rgb_png(OUT_DIR / "scene_noisy_4spp.png", n4_u8)
    n4_psnr = _compute_psnr(ref_u8, n4_u8)
    n4_ssim = _compute_ssim(ref_u8, n4_u8)

    # 3. 4 spp + Joint AOV Cross-Bilateral A-Trous Denoiser
    e0 = _read_rapl_uj()
    t0 = time.perf_counter_ns()
    rc_d = lib.leo_oidn_atrous_denoise(
        rgb_4.ctypes.data, alb_4.ctypes.data, nrm_4.ctypes.data, dep_4.ctypes.data,
        den_4.ctypes.data, width, height, 4,
    )
    if rc_d != 0:
        raise RuntimeError(f"Denoise failed: {rc_d}")
    den_ms = (time.perf_counter_ns() - t0) / 1e6
    e1 = _read_rapl_uj()
    den4_wall = n4_ms + den_ms
    den4_j, _ = _energy_stats(den4_wall, e0, e1)
    den4_u8 = _tone_map_u8(den_4)
    _write_rgb_png(OUT_DIR / "scene_denoised_4spp.png", den4_u8)
    den4_psnr = _compute_psnr(ref_u8, den4_u8)
    den4_ssim = _compute_ssim(ref_u8, den4_u8)

    # 4. Temporal Frame-Delta Reuse (micro camera pan cam_shift_x=0.008)
    e0 = _read_rapl_uj()
    t0 = time.perf_counter_ns()
    rc_t = lib.leo_render_scene_bvh(
        width, height, 4, ctypes.c_float(0.008),
        rgb_tmp.ctypes.data, alb_tmp.ctypes.data, nrm_tmp.ctypes.data, dep_tmp.ctypes.data,
        den_4.ctypes.data, dep_4.ctypes.data, 1,
        ctypes.byref(reused), ctypes.byref(tot_tiles), ctypes.byref(tri_cnt),
    )
    t_ren_ms = (time.perf_counter_ns() - t0) / 1e6
    if rc_t != 0:
        raise RuntimeError(f"Temporal render failed: {rc_t}")
    t1 = time.perf_counter_ns()
    lib.leo_oidn_atrous_denoise(
        rgb_tmp.ctypes.data, alb_tmp.ctypes.data, nrm_tmp.ctypes.data, dep_tmp.ctypes.data,
        den_tmp.ctypes.data, width, height, 4,
    )
    t_den_ms = (time.perf_counter_ns() - t1) / 1e6
    t_wall_ms = t_ren_ms + t_den_ms
    e1 = _read_rapl_uj()
    t_j, _ = _energy_stats(t_wall_ms, e0, e1)
    den_tmp_u8 = _tone_map_u8(den_tmp)
    _write_rgb_png(OUT_DIR / "scene_temporal_delta_4spp.png", den_tmp_u8)
    t_psnr = _compute_psnr(ref_u8, den_tmp_u8)
    t_ssim = _compute_ssim(ref_u8, den_tmp_u8)

    metrics = [
        RenderFrameMetrics("ref_64spp", width, height, 64, int(tri_cnt.value), round(ref_ms, 2), round(ref_ms, 2), 0.0, 0, int(tot_tiles.value), 99.0, 1.0, ref_j, e_src, True),
        RenderFrameMetrics("noisy_4spp", width, height, 4, int(tri_cnt.value), round(n4_ms, 2), round(n4_ms, 2), 0.0, 0, int(tot_tiles.value), n4_psnr, n4_ssim, n4_j, e_src, True),
        RenderFrameMetrics("denoised_4spp", width, height, 4, int(tri_cnt.value), round(den4_wall, 2), round(n4_ms, 2), round(den_ms, 2), 0, int(tot_tiles.value), den4_psnr, den4_ssim, den4_j, e_src, bool(den4_psnr > n4_psnr + 2.0 and den4_ssim > n4_ssim)),
        RenderFrameMetrics("temporal_delta_4spp", width, height, 4, int(tri_cnt.value), round(t_wall_ms, 2), round(t_ren_ms, 2), round(t_den_ms, 2), int(reused.value), int(tot_tiles.value), t_psnr, t_ssim, t_j, e_src, bool(reused.value > 0 and t_ssim >= 0.85)),
    ]

    from perf_stack.numerics import verify_numerics
    from render_embree.nvme_scene_streamer import benchmark_nvme_scene_streaming

    # 5. Certified Conservative Interval Ray Pruning (16 spp)
    rgb_unp = np.empty((height, width, 3), dtype=np.float32)
    rgb_pru = np.empty_like(rgb_unp)
    r_tr_u, r_pr_u = ctypes.c_uint64(0), ctypes.c_uint64(0)
    r_tr_p, r_pr_p = ctypes.c_uint64(0), ctypes.c_uint64(0)
    t0 = time.perf_counter_ns()
    assert lib.leo_render_scene_certified_prune(width, height, 16, ctypes.c_float(0.0), rgb_unp.ctypes.data, ctypes.byref(r_tr_u), ctypes.byref(r_pr_u)) == 0
    unp_ms = (time.perf_counter_ns() - t0) / 1e6
    t0 = time.perf_counter_ns()
    assert lib.leo_render_scene_certified_prune(width, height, 16, ctypes.c_float(0.025), rgb_pru.ctypes.data, ctypes.byref(r_tr_p), ctypes.byref(r_pr_p)) == 0
    pru_ms = (time.perf_counter_ns() - t0) / 1e6
    pru_psnr = _compute_psnr(_tone_map_u8(rgb_unp), _tone_map_u8(rgb_pru))
    pru_ssim = _compute_ssim(_tone_map_u8(rgb_unp), _tone_map_u8(rgb_pru))
    tot_r = int(r_tr_p.value) + int(r_pr_p.value)
    pru_pct = round(100.0 * int(r_pr_p.value) / max(tot_r, 1), 2)
    prune_rep = {
        "unpruned_ms": round(unp_ms, 2),
        "pruned_ms": round(pru_ms, 2),
        "speedup": round(unp_ms / max(pru_ms, 1e-6), 3),
        "rays_traced": int(r_tr_p.value),
        "rays_pruned": int(r_pr_p.value),
        "rays_pruned_pct": pru_pct,
        "psnr_vs_unpruned_db": pru_psnr,
        "ssim_vs_unpruned": pru_ssim,
        "passed": bool(pru_pct > 5.0 and pru_psnr >= 38.0 and pru_ssim >= 0.97),
    }

    # 6. Deformable Tetrahedral Cage BVH Updater (32,768 tris inside 125-node cage, 5 animated frames)
    cage_handle = lib.leo_cage_bvh_create(128)
    assert cage_handle, "Failed creating CageBVHState"
    depth_rebuild = np.empty((192, 256), dtype=np.float32)
    depth_refit = np.empty_like(depth_rebuild)
    t_rebuild: List[float] = []
    t_refit: List[float] = []
    try:
        for f_idx in range(5):
            ph = float(f_idx + 1) * 0.45
            t0 = time.perf_counter_ns()
            lib.leo_cage_bvh_full_rebuild_frame(cage_handle, ctypes.c_float(ph))
            t_rebuild.append((time.perf_counter_ns() - t0) / 1e6)
            if f_idx == 4:
                lib.leo_cage_bvh_trace_depths(cage_handle, 256, 192, depth_rebuild.ctypes.data)

            t0 = time.perf_counter_ns()
            lib.leo_cage_bvh_refit_frame(cage_handle, ctypes.c_float(ph))
            t_refit.append((time.perf_counter_ns() - t0) / 1e6)
            if f_idx == 4:
                lib.leo_cage_bvh_trace_depths(cage_handle, 256, 192, depth_refit.ctypes.data)
    finally:
        lib.leo_cage_bvh_free(cage_handle)

    cage_num = verify_numerics(depth_refit, depth_rebuild, name="cage_bvh_refit_depth", rtol=1e-4, atol=1e-4, rel_l2_tol=1e-4)
    med_reb = float(np.median(t_rebuild))
    med_ref = float(np.median(t_refit))
    cage_rep = {
        "mesh_triangles": 2 * 128 * 128,
        "cage_control_vertices": 125,
        "cage_transform_kb": round(125 * 12 / 1024.0, 2),
        "full_rebuild_ms": round(med_reb, 2),
        "cage_refit_ms": round(med_ref, 2),
        "speedup_refit_vs_rebuild": round(med_reb / max(med_ref, 1e-6), 2),
        "trace_depth_rel_l2_err": float(cage_num.rel_l2_err),
        "passed": bool(cage_num.passed and med_ref < med_reb),
    }

    # 7. Out-of-Core NVMe Scene/Texture Streaming (32 MB catalogue under 4 MB RAM ring)
    nvme_rep = benchmark_nvme_scene_streaming(total_mb=32, ring_cap_mb=4)

    speedup_vs_64spp = round(ref_ms / max(den4_wall, 1e-6), 2)
    psnr_gain_db = round(den4_psnr - n4_psnr, 3)
    report = {
        "module": "render_embree",
        "build_info": build_info,
        "external_sdk_probe": ext_probe,
        "scene_triangles": int(tri_cnt.value),
        "speedup_4spp_denoised_vs_64spp_ref": speedup_vs_64spp,
        "denoiser_psnr_gain_db": psnr_gain_db,
        "temporal_tiles_reused_pct": round(100.0 * int(reused.value) / max(int(tot_tiles.value), 1), 2),
        "frames": [m.to_dict() for m in metrics],
        "certified_ray_pruning": prune_rep,
        "tetrahedral_cage_bvh": cage_rep,
        "nvme_scene_streaming": nvme_rep,
        "all_verified": bool(
            all(m.passed for m in metrics)
            and speedup_vs_64spp >= 1.10
            and prune_rep["passed"]
            and cage_rep["passed"]
            and nvme_rep["passed"]
        ),
    }
    PROOF_OUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    rep = run_render_embree_suite()
    print(json.dumps(rep, indent=2))
    return 0 if rep["all_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

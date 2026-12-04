"""
ptx_lifter/lifter.py
====================
Pillar D: Static NVIDIA PTX-to-Native Semantic Lifter.

Parses real NVIDIA PTX 8.4 (sm_89) source files (.version, .target, .visible .entry,
.param, control-flow loops, and fma.rn.f32/max.f32/mul.f32 opcodes) into a typed
PTXKernelIR, classifies the mathematical contract, and statically compiles:
  1. Native C99 AVX2 + FMA + OpenMP shared libraries (benchmarked vs NumPy/OpenBLAS,
     verified rel_l2_error < 1e-5)
  2. Portable OpenCL C 1.2 kernels targeting Intel UHD Graphics Gen12 Xe-LP (48 EUs)
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

LIFTER_DIR = Path(__file__).resolve().parent
REPO_ROOT = LIFTER_DIR.parent
SAMPLES_DIR = LIFTER_DIR / "samples"
OUT_DIR = LIFTER_DIR / "lifted_out"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from perf_stack.numerics import verify_numerics  # noqa: E402
from ptx_lifter.spirv_emitter import build_spirv_program_via_opencl_il, emit_spirv_from_ssa  # noqa: E402
from ptx_lifter.ssa_lowerer import (  # noqa: E402
    PTXSSAModule,
    emit_c99_from_ssa,
    emit_opencl_from_ssa,
    parse_ptx_ssa,
)


@dataclass(frozen=True)
class PTXParam:
    name: str
    ptype: str


@dataclass(frozen=True)
class PTXInstruction:
    opcode: str
    operands: List[str]
    predicate: Optional[str] = None
    label: Optional[str] = None


@dataclass
class PTXKernelIR:
    version: str
    target: str
    address_size: int
    entry_name: str
    params: List[PTXParam] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    has_backedge_loop: bool = False
    instructions: List[PTXInstruction] = field(default_factory=list)
    opcodes_seen: List[str] = field(default_factory=list)
    contract: str = "UNKNOWN"


def parse_ptx(text: str) -> PTXKernelIR:
    """Parse PTX 8.x text into a typed PTXKernelIR representation."""
    ver_m = re.search(r"\.version\s+([0-9.]+)", text)
    tgt_m = re.search(r"\.target\s+([a-zA-Z0-9_]+)", text)
    adr_m = re.search(r"\.address_size\s+([0-9]+)", text)
    ent_m = re.search(r"\.visible\s+\.entry\s+([a-zA-Z0-9_]+)\s*\((.*?)\)", text, re.S)
    if not ent_m:
        raise ValueError("Missing .visible .entry declaration in PTX source")

    entry_name = ent_m.group(1)
    param_block = ent_m.group(2)
    params = [
        PTXParam(name=m.group(2), ptype=m.group(1))
        for m in re.finditer(r"\.param\s+(\.[a-zA-Z0-9_]+)\s+([a-zA-Z0-9_]+)", param_block)
    ]

    body_start = text.find("{", ent_m.end())
    body_end = text.rfind("}")
    body = text[body_start + 1 : body_end] if body_start != -1 and body_end != -1 else ""

    labels: List[str] = []
    label_pos: Dict[str, int] = {}
    instructions: List[PTXInstruction] = []
    opcodes: List[str] = []
    has_backedge = False

    for line_idx, raw_line in enumerate(body.splitlines()):
        line = raw_line.split("//", 1)[0].strip()
        if not line or line.startswith("."):
            continue
        lbl_m = re.match(r"^(\$[A-Za-z0-9_]+):(.*)$", line)
        cur_label = None
        if lbl_m:
            cur_label = lbl_m.group(1)
            labels.append(cur_label)
            label_pos[cur_label] = len(instructions)
            line = lbl_m.group(2).strip()
            if not line:
                continue

        pred = None
        if line.startswith("@"):
            parts = line.split(None, 1)
            pred = parts[0]
            line = parts[1].strip() if len(parts) > 1 else ""

        stmt = line.rstrip(";").strip()
        if not stmt:
            continue
        toks = stmt.split(None, 1)
        opcode = toks[0]
        operands = [op.strip() for op in toks[1].split(",")] if len(toks) > 1 else []
        instructions.append(PTXInstruction(opcode=opcode, operands=operands, predicate=pred, label=cur_label))
        if opcode not in opcodes:
            opcodes.append(opcode)
        if opcode == "bra" and operands and operands[0] in label_pos:
            has_backedge = True

    ir = PTXKernelIR(
        version=ver_m.group(1) if ver_m else "unknown",
        target=tgt_m.group(1) if tgt_m else "unknown",
        address_size=int(adr_m.group(1)) if adr_m else 64,
        entry_name=entry_name,
        params=params,
        labels=labels,
        has_backedge_loop=has_backedge,
        instructions=instructions,
        opcodes_seen=opcodes,
    )
    ir.contract = classify_contract(ir)
    return ir


def classify_contract(ir: PTXKernelIR) -> str:
    """Classify semantic mathematical contract from PTX IR patterns."""
    ops = set(ir.opcodes_seen)
    ptypes = [p.ptype for p in ir.params]
    has_fma = any(op.startswith("fma.") for op in ops)
    has_max = any(op.startswith("max.") for op in ops)
    has_mul = any(op.startswith("mul.f32") for op in ops)

    if ir.has_backedge_loop and has_fma and len(ir.params) == 5 and ptypes[:3] == [".u64", ".u64", ".u64"]:
        return "GEMV_REDUCTION_F32"
    if has_max and has_mul and len(ir.params) == 4 and ptypes[:3] == [".u64", ".u64", ".u64"]:
        return "FUSED_RELU2_GATE_F32"
    if has_fma and not ir.has_backedge_loop and ".f32" in ptypes and len(ir.params) == 4:
        return "AXPY_ELEMENTWISE_F32"
    return "GENERAL_SSA_PTX"


def emit_c99_avx2_source(ir: PTXKernelIR) -> str:
    """Backward-compatible helper lowering PTXKernelIR or source into C99 AVX2/OpenMP."""
    ptx_path = SAMPLES_DIR / f"{ir.entry_name}.ptx"
    if ptx_path.exists():
        return emit_c99_from_ssa(parse_ptx_ssa(ptx_path.read_text(encoding="utf-8")))
    raise ValueError(f"Use parse_ptx_ssa + emit_c99_from_ssa for general PTX kernel {ir.entry_name}")


def emit_opencl_c12_source(ir: PTXKernelIR) -> str:
    """Backward-compatible helper lowering PTXKernelIR into OpenCL C 1.2."""
    ptx_path = SAMPLES_DIR / f"{ir.entry_name}.ptx"
    if ptx_path.exists():
        return emit_opencl_from_ssa(parse_ptx_ssa(ptx_path.read_text(encoding="utf-8")))
    raise ValueError(f"Use parse_ptx_ssa + emit_opencl_from_ssa for general PTX kernel {ir.entry_name}")


def _compile_shared(c_path: Path, lib_path: Path) -> str:
    embedded_bin = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
    env = os.environ.copy()
    if embedded_bin.exists():
        b = str(embedded_bin)
        if b not in env.get("PATH", ""):
            env["PATH"] = b + os.pathsep + env.get("PATH", "")

    gcc_exe = shutil.which("gcc", path=env.get("PATH"))
    if gcc_exe:
        for tag, flags in (
            ("gcc+avx2+fma+omp", ["-O3", "-mavx2", "-mfma", "-ffp-contract=off", "-fopenmp"]),
            ("gcc+avx2+fma", ["-O3", "-mavx2", "-mfma", "-ffp-contract=off"]),
        ):
            cmd = [gcc_exe, *flags, "-shared", "-fPIC", str(c_path), "-o", str(lib_path), "-lm"]
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if proc.returncode == 0 and lib_path.exists():
                return tag
    raise RuntimeError(f"Failed to compile lifted C source {c_path}")


def _make_benchmark_case(entry_name: str, rng: np.random.Generator) -> Dict[str, Any]:
    """Build reproducible input arrays, reference callable, and grid config for a PTX sample."""
    if entry_name == "axpy_f32":
        n = 1_048_576
        x = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        y0 = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        alpha = np.float32(2.25)
        return {
            "args": [("buf", x, False), ("buf", y0, True), ("f32", float(alpha), False), ("u32", n, False)],
            "out_idx": 1,
            "ref_fn": lambda bufs: y0 + alpha * bufs[0],
            "global_sz": (n,),
            "local_sz": (256,),
            "rtol": 1e-5,
            "atol": 1e-5,
            "in_place_reset": [(1, y0)],
        }
    if entry_name == "relu2_gate_f32":
        n = 1_048_576
        gate = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        up = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        out = np.zeros((n,), dtype=np.float32)
        return {
            "args": [("buf", gate, False), ("buf", up, False), ("buf", out, True), ("u32", n, False)],
            "out_idx": 2,
            "ref_fn": lambda bufs: (np.maximum(bufs[0], 0.0) ** 2) * bufs[1],
            "global_sz": (n,),
            "local_sz": (256,),
            "rtol": 1e-5,
            "atol": 1e-5,
            "in_place_reset": [],
        }
    if entry_name == "gemv_f32":
        m, k = 1024, 1024
        w = np.ascontiguousarray(rng.standard_normal((m, k)), dtype=np.float32)
        x = np.ascontiguousarray(rng.standard_normal((k,)), dtype=np.float32)
        y = np.zeros((m,), dtype=np.float32)
        return {
            "args": [("buf", w, False), ("buf", x, False), ("buf", y, True), ("u32", m, False), ("u32", k, False)],
            "out_idx": 2,
            "ref_fn": lambda bufs: bufs[0] @ bufs[1],
            "global_sz": (m,),
            "local_sz": (64,),
            "rtol": 1e-4,
            "atol": 1e-3,
            "in_place_reset": [],
        }
    if entry_name == "reduce_sum_f32":
        n, chunk = 1_048_576, 256
        blocks = n // chunk
        x = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        out = np.zeros((blocks,), dtype=np.float32)
        return {
            "args": [("buf", x, False), ("buf", out, True), ("u32", n, False), ("u32", chunk, False)],
            "out_idx": 1,
            "ref_fn": lambda bufs: bufs[0].reshape(blocks, chunk).sum(axis=1),
            "global_sz": (blocks,),
            "local_sz": (1,),
            "rtol": 1e-4,
            "atol": 1e-3,
            "in_place_reset": [],
        }
    if entry_name == "stencil_f32":
        n = 524288
        arr = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float32)
        out = np.zeros((n,), dtype=np.float32)

        def _ref_stencil_1d(bufs: List[np.ndarray]) -> np.ndarray:
            pad = np.pad(bufs[0], (1, 1), mode="edge")
            return np.float32(0.5) * bufs[0] + np.float32(0.25) * (pad[:-2] + pad[2:])

        return {
            "args": [("buf", arr, False), ("buf", out, True), ("u32", n, False)],
            "out_idx": 1,
            "ref_fn": _ref_stencil_1d,
            "global_sz": (n,),
            "local_sz": (256,),
            "rtol": 1e-4,
            "atol": 1e-4,
            "in_place_reset": [],
        }
    if entry_name == "stencil2d_f32":
        h, w = 512, 512
        img = np.ascontiguousarray(rng.standard_normal((h, w)), dtype=np.float32)
        out = np.zeros((h, w), dtype=np.float32)

        def _ref_stencil(bufs: List[np.ndarray]) -> np.ndarray:
            pad = np.pad(bufs[0], ((1, 1), (1, 1)), mode="edge")
            return np.float32(0.5) * bufs[0] + np.float32(0.125) * (
                pad[:-2, 1:-1] + pad[2:, 1:-1] + pad[1:-1, :-2] + pad[1:-1, 2:]
            )

        return {
            "args": [("buf", img, False), ("buf", out, True), ("u32", h, False), ("u32", w, False)],
            "out_idx": 1,
            "ref_fn": _ref_stencil,
            "global_sz": (w, h),
            "local_sz": (16, 16),
            "rtol": 1e-4,
            "atol": 1e-4,
            "in_place_reset": [],
        }
    if entry_name == "tiled_gemm_f32":
        m, k, n = 256, 256, 256
        a = np.ascontiguousarray(rng.standard_normal((m, k)), dtype=np.float32)
        b = np.ascontiguousarray(rng.standard_normal((k, n)), dtype=np.float32)
        c = np.zeros((m, n), dtype=np.float32)
        return {
            "args": [
                ("buf", a, False), ("buf", b, False), ("buf", c, True),
                ("u32", m, False), ("u32", k, False), ("u32", n, False),
            ],
            "out_idx": 2,
            "ref_fn": lambda bufs: bufs[0] @ bufs[1],
            "global_sz": (n, m),
            "local_sz": (16, 16),
            "rtol": 1e-4,
            "atol": 1e-3,
            "in_place_reset": [],
        }
    if entry_name == "ieee_precision_control_f32":
        import struct as _st

        n = 65536
        a = np.ascontiguousarray(np.full((n,), np.float32(1.0 + 2.0**-20), dtype=np.float32))
        b = np.ascontiguousarray(np.full((n,), np.float32(1.0 - 2.0**-20), dtype=np.float32))
        c = np.ascontiguousarray(np.full((n,), np.float32(-1.0), dtype=np.float32))
        a[1::3] = np.float32(1.0)
        b[1::3] = np.float32(3.0 * (2.0**-25))
        c[1::3] = np.float32(0.0)
        a[2::3] = np.float32(1.0e-40)
        b[2::3] = np.float32(0.0)
        c[2::3] = np.float32(0.0)
        o_nc = np.zeros((n,), dtype=np.float32)
        o_rz = np.zeros((n,), dtype=np.float32)
        o_ftz = np.zeros((n,), dtype=np.float32)

        def _ref_ieee(bufs: List[np.ndarray]) -> np.ndarray:
            # Strict non-contracted IEEE ref: round(a * b) + c (checked bit-exact in test too)
            mul_rnd = np.multiply(bufs[0], bufs[1], dtype=np.float32)
            return np.add(mul_rnd, bufs[2], dtype=np.float32)

        return {
            "args": [
                ("buf", a, False), ("buf", b, False), ("buf", c, False),
                ("buf", o_nc, True), ("buf", o_rz, True), ("buf", o_ftz, True),
                ("u32", n, False),
            ],
            "out_idx": 3,
            "extra_out_indices": [4, 5],
            "ref_fn": _ref_ieee,
            "global_sz": (n,),
            "local_sz": (256,),
            "rtol": 0.0,
            "atol": 0.0,
            "in_place_reset": [],
        }
    if entry_name == "ozaki_axpy_f64":
        n = 65536
        x = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float64)
        y0 = np.ascontiguousarray(rng.standard_normal((n,)), dtype=np.float64)
        alpha = np.float64(1.375)
        return {
            "args": [("buf", x, False), ("buf", y0, True), ("f64", float(alpha), False), ("u32", n, False)],
            "out_idx": 1,
            "ref_fn": lambda bufs: y0 + alpha * bufs[0],
            "global_sz": (n,),
            "local_sz": (256,),
            "rtol": 1e-12,
            "atol": 1e-12,
            "rel_l2_tol": 1e-12,
            "in_place_reset": [(1, y0)],
        }
    raise KeyError(f"No benchmark harness fixture defined for {entry_name}")


def _exec_opencl_program(
    cl_mod: Any,
    cl_ctx: Any,
    cl_queue: Any,
    prg: Any,
    entry_name: str,
    case: Dict[str, Any],
) -> Tuple[np.ndarray, float]:
    import struct as _st

    mf = cl_mod.mem_flags
    buf_objs: List[Tuple[int, Any, Tuple[int, ...], Any]] = []
    cl_args: List[Any] = []
    for idx, (kind, val, _mutable) in enumerate(case["args"]):
        if kind == "buf":
            arr_copy = val.copy()
            host_view = arr_copy.view(np.uint64) if arr_copy.dtype == np.float64 else arr_copy
            b = cl_mod.Buffer(cl_ctx, mf.READ_WRITE | mf.COPY_HOST_PTR, hostbuf=host_view)
            buf_objs.append((idx, b, val.shape, val.dtype))
            cl_args.append(b)
        elif kind == "f64":
            bits = _st.unpack("<Q", _st.pack("<d", float(val)))[0]
            cl_args.append(np.uint64(bits))
        elif kind == "f32":
            cl_args.append(np.float32(val))
        else:
            cl_args.append(np.uint32(val))

    gsz = case["global_sz"]
    lsz = case["local_sz"]
    bx = lsz[0]
    by = lsz[1] if len(lsz) > 1 else 1
    gx = ((gsz[0] + bx - 1) // bx) * bx
    gy = ((gsz[1] + by - 1) // by) * by if len(gsz) > 1 else 1
    launch_g = (gx, gy) if len(gsz) > 1 else (gx,)
    launch_l = (bx, by) if len(lsz) > 1 else (bx,)

    kernel = getattr(prg, entry_name)
    evt = kernel(cl_queue, launch_g, launch_l, *cl_args)
    evt.wait()
    out_idx = case["out_idx"]
    _, target_b, shp, dt = buf_objs[out_idx]
    out_arr = np.empty(shp, dtype=dt)
    dst_view = out_arr.view(np.uint64) if dt == np.float64 else out_arr
    cl_mod.enqueue_copy(cl_queue, dst_view, target_b).wait()
    return out_arr, round((evt.profile.end - evt.profile.start) / 1e6, 3)


def lift_and_verify_all() -> Dict[str, Any]:
    import hashlib

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ext = ".dll" if platform.system() == "Windows" else ".so"
    rng = np.random.default_rng(8489)

    cl_ctx = None
    cl_queue = None
    cl_mod = None
    try:
        import pyopencl as cl  # type: ignore

        for plat in cl.get_platforms():
            devs = plat.get_devices(device_type=cl.device_type.GPU)
            if devs:
                cl_ctx = cl.Context([devs[0]])
                cl_queue = cl.CommandQueue(cl_ctx, properties=cl.command_queue_properties.PROFILING_ENABLE)
                cl_mod = cl
                break
    except Exception:
        pass

    results: List[Dict[str, Any]] = []
    for ptx_file in sorted(SAMPLES_DIR.glob("*.ptx")):
        ptx_text = ptx_file.read_text(encoding="utf-8")
        mod: PTXSSAModule = parse_ptx_ssa(ptx_text)
        c_src = emit_c99_from_ssa(mod).strip() + "\n"
        cl_src = emit_opencl_from_ssa(mod).strip() + "\n"
        spv_bytes: Optional[bytes] = None if mod.uses_f64 else emit_spirv_from_ssa(mod)

        c_path = OUT_DIR / f"{mod.entry_name}_avx2.c"
        cl_path = OUT_DIR / f"{mod.entry_name}.cl"
        spv_path = OUT_DIR / f"{mod.entry_name}.spv"
        h8 = hashlib.sha256(("-ffp-contract=off:" + c_src).encode("utf-8")).hexdigest()[:8]
        lib_path = OUT_DIR / f"{mod.entry_name}_ssa_{h8}{ext}"

        if not c_path.exists() or c_path.read_text(encoding="utf-8") != c_src:
            c_path.write_text(c_src, encoding="utf-8")
        if not cl_path.exists() or cl_path.read_text(encoding="utf-8") != cl_src:
            cl_path.write_text(cl_src, encoding="utf-8")
        if spv_bytes is not None:
            spv_path.write_bytes(spv_bytes)

        compiler_used = "precompiled_reuse"
        if not lib_path.exists():
            compiler_used = _compile_shared(c_path, lib_path)

        lib = ctypes.CDLL(str(lib_path))
        fn = getattr(lib, f"{mod.entry_name}_cpu")

        case = _make_benchmark_case(mod.entry_name, rng)
        rel_tol_limit = float(case.get("rel_l2_tol", 1e-5))
        cpu_bufs: List[np.ndarray] = []
        argtypes: List[Any] = []
        call_vals: List[Any] = []
        for kind, val, _mut in case["args"]:
            if kind == "buf":
                arr = val.copy()
                cpu_bufs.append(arr)
                argtypes.append(ctypes.c_void_p)
                call_vals.append(arr.ctypes.data)
            elif kind == "f64":
                argtypes.append(ctypes.c_double)
                call_vals.append(float(val))
            elif kind == "f32":
                argtypes.append(ctypes.c_float)
                call_vals.append(float(val))
            else:
                argtypes.append(ctypes.c_uint32)
                call_vals.append(int(val))

        gsz = case["global_sz"]
        lsz = case["local_sz"]
        bx = lsz[0]
        by = lsz[1] if len(lsz) > 1 else 1
        grid_x = (gsz[0] + bx - 1) // bx
        grid_y = ((gsz[1] + by - 1) // by) if len(gsz) > 1 else 1
        fn.argtypes = argtypes + [ctypes.c_uint32] * 4
        fn.restype = None

        # Warmup + NumPy reference
        _ = case["ref_fn"](cpu_bufs)
        fn(*call_vals, grid_x, grid_y, bx, by)

        t_ref: List[float] = []
        y_ref = None
        for _ in range(5):
            for idx_b, orig in case["in_place_reset"]:
                np.copyto(cpu_bufs[idx_b], orig)
            t0 = time.perf_counter_ns()
            y_ref = case["ref_fn"](cpu_bufs)
            t_ref.append((time.perf_counter_ns() - t0) / 1e6)

        t_lifted: List[float] = []
        for _ in range(5):
            for idx_b, orig in case["in_place_reset"]:
                np.copyto(cpu_bufs[idx_b], orig)
            t0 = time.perf_counter_ns()
            fn(*call_vals, grid_x, grid_y, bx, by)
            t_lifted.append((time.perf_counter_ns() - t0) / 1e6)

        y_cpu = cpu_bufs[case["out_idx"]]
        num_rep = verify_numerics(
            y_cpu, y_ref, name=mod.entry_name, rtol=case["rtol"], atol=case["atol"], rel_l2_tol=rel_tol_limit
        )

        cl_rel_l2 = None
        cl_ms = None
        spv_rel_l2 = None
        spv_ms = None
        if cl_mod is not None and cl_ctx is not None and cl_queue is not None:
            cl_prg = cl_mod.Program(cl_ctx, cl_src).build()
            y_cl, cl_ms = _exec_opencl_program(cl_mod, cl_ctx, cl_queue, cl_prg, mod.entry_name, case)
            cl_rel_l2 = verify_numerics(
                y_cl, y_ref, name=f"{mod.entry_name}_opencl", rtol=case["rtol"], atol=case["atol"], rel_l2_tol=rel_tol_limit
            ).rel_l2_err

            if spv_bytes is not None:
                spv_prg = build_spirv_program_via_opencl_il(
                    cl_ctx, spv_bytes, strict_ieee=bool(mod.uses_rounding_modes or mod.uses_ftz)
                )
                y_spv, spv_ms = _exec_opencl_program(cl_mod, cl_ctx, cl_queue, spv_prg, mod.entry_name, case)
                spv_rel_l2 = verify_numerics(
                    y_spv, y_ref, name=f"{mod.entry_name}_spirv", rtol=case["rtol"], atol=case["atol"], rel_l2_tol=rel_tol_limit
                ).rel_l2_err

        baseline_ms = float(np.median(t_ref))
        lifted_ms = float(np.median(t_lifted))
        results.append({
            "ptx_file": ptx_file.name,
            "entry_name": mod.entry_name,
            "ptx_version": mod.version,
            "ptx_target": mod.target,
            "contract": mod.contract_summary,
            "compiler": compiler_used,
            "c_artifact": str(c_path),
            "cl_artifact": str(cl_path),
            "spv_artifact": str(spv_path) if spv_bytes is not None else None,
            "spv_bytes": len(spv_bytes) if spv_bytes is not None else 0,
            "baseline_numpy_ms": round(baseline_ms, 3),
            "lifted_avx2_ms": round(lifted_ms, 3),
            "speedup_vs_numpy": round(baseline_ms / max(1e-6, lifted_ms), 2),
            "rel_l2_error_cpu": float(num_rep.rel_l2_err),
            "opencl_kernel_ms": cl_ms,
            "rel_l2_error_opencl": float(cl_rel_l2) if cl_rel_l2 is not None else None,
            "spirv_kernel_ms": spv_ms,
            "rel_l2_error_spirv": float(spv_rel_l2) if spv_rel_l2 is not None else None,
            "passed": bool(
                num_rep.passed
                and (cl_rel_l2 is None or cl_rel_l2 < rel_tol_limit)
                and (spv_rel_l2 is None or spv_rel_l2 < rel_tol_limit)
            ),
        })

    proof = {
        "pillar": "Pillar_D_Static_PTX_SSA_SPIRV_Lifter",
        "lowering_mode": "general_ptx_ssa_to_opencl_c12_c99_and_binary_spirv10",
        "kernels_lifted": len(results),
        "all_verified": all(r["passed"] for r in results) and len(results) >= 8,
        "kernels": results,
    }
    (OUT_DIR / "ptx_lifter_verified_proof.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return proof


def main() -> int:
    rep = lift_and_verify_all()
    print(json.dumps(rep, indent=2))
    return 0 if rep["all_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

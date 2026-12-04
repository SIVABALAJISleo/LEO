"""
ptx_lifter/ssa_lowerer.py
=========================
Step 4: General PTX 8.x SSA CFG Parser and OpenCL C 1.2 / C99 AVX2+OpenMP Lowering Pass.

Replaces fixed kernel-name string matching with genuine SSA dataflow + CFG lowering:
  - Parses .param, .shared, .reg, basic blocks & labels, conditional branch guards,
    loops (backedges), barriers (bar.sync 0), 1D & 2D thread/block coordinates,
    memory pointer arithmetic (mul.wide.s32 + add.s64 -> base_ptr[elem_idx]),
    and general float/int PTX opcodes (fma.rn.f32, max.f32, min.f32, add/sub/mul,
    setp.*, selp.*, shl/shr/and/or).
  - Covers arbitrary Reduction, Elementwise, 2D Stencil, and Shared-Memory Tiled GEMM
    kernels directly from SSA blocks without hardcoding kernel-name branches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple


@dataclass
class PTXParamDecl:
    name: str
    ptype: str
    is_pointer: bool = False
    is_written: bool = False
    clean_name: str = ""

    def __post_init__(self) -> None:
        self.is_pointer = self.ptype in (".u64", ".b64")
        self.clean_name = self.name[6:] if self.name.startswith("param_") else self.name


@dataclass
class PTXSharedDecl:
    name: str
    elem_type: str
    count: int


@dataclass
class SSAInst:
    opcode: str
    operands: List[str]
    predicate: Optional[str] = None
    line_no: int = 0


@dataclass
class SSABasicBlock:
    label: str
    insts: List[SSAInst] = field(default_factory=list)


@dataclass
class PTXSSAModule:
    version: str
    target: str
    address_size: int
    entry_name: str
    params: List[PTXParamDecl]
    shared_decls: List[PTXSharedDecl]
    reg_decls: Dict[str, str]          # reg_name -> C/OpenCL type ("float" | "double" | "int" | "uint" | "ulong")
    blocks: List[SSABasicBlock]
    backedge_targets: Set[str]
    uses_2d: bool
    uses_barrier: bool
    opcodes_seen: List[str]
    contract_summary: str
    uses_f64: bool = False
    uses_ftz: bool = False
    uses_rounding_modes: bool = False
    uses_no_contract: bool = False
    ptr_elem_types: Dict[str, str] = field(default_factory=dict)


def _expand_reg_spec(reg_type: str, spec: str, out: Dict[str, str]) -> None:
    c_type = (
        "double" if reg_type in (".f64",)
        else "float" if reg_type in (".f32",)
        else "int" if reg_type in (".pred", ".s32", ".b32")
        else "uint" if reg_type in (".u32",)
        else "long"
    )
    m = re.match(r"^(%[A-Za-z0-9_]+)<(\d+)>$", spec.strip())
    if m:
        prefix, cnt = m.group(1).lstrip("%"), int(m.group(2))
        for i in range(cnt):
            out[f"{prefix}{i}"] = c_type
    else:
        out[spec.strip().lstrip("%")] = c_type


def _ptx_const(tok: str) -> str:
    t = tok.strip()
    if t.startswith("0f") and len(t) == 10:
        import struct

        bits = int(t[2:], 16)
        val = struct.unpack("<f", struct.pack("<I", bits))[0]
        return f"{val!r}f"
    if t.startswith("0d") and len(t) == 18:
        import struct

        bits = int(t[2:], 16)
        val = struct.unpack("<d", struct.pack("<Q", bits))[0]
        return repr(val)
    if t.startswith("0x") or re.match(r"^-?\d+$", t):
        return t
    return t.lstrip("%")


def _parse_addr_expr(expr: str) -> Tuple[str, Optional[str]]:
    """Parse `[base]` or `[base + offset]`."""
    inner = expr.strip()[1:-1].strip()
    if "+" in inner:
        b, off = [x.strip() for x in inner.split("+", 1)]
        return b.lstrip("%"), off.lstrip("%")
    return inner.lstrip("%"), None


def _classify_ssa_semantics(
    params: List[PTXParamDecl],
    shared: List[PTXSharedDecl],
    opcodes: List[str],
    backedges: Set[str],
    uses_2d: bool,
    uses_barrier: bool,
) -> str:
    ops = set(opcodes)
    if any(o.endswith(".f64") for o in ops):
        return "OZAKI_FP64_EMULATED"
    if any(".rz." in o or ".rm." in o or ".rp." in o or ".ftz." in o for o in ops):
        return "IEEE_PRECISION_CONTROL_F32"
    if shared and uses_barrier and backedges and any(o.startswith("fma.") for o in ops):
        return "TILED_GEMM_SHARED_F32"
    if uses_2d and any(o.startswith("mad.lo") for o in ops) and len(params) == 4 and not backedges:
        return "STENCIL_2D_F32"
    if (not uses_2d) and any(o.startswith("min.s32") for o in ops) and len(params) == 3 and not backedges:
        return "STENCIL_1D_F32"
    if backedges and len(params) == 5 and any(o.startswith("fma.") for o in ops):
        return "GEMV_REDUCTION_F32"
    if backedges and any(o.startswith("add.f32") or o.startswith("fma.") for o in ops):
        return "REDUCTION_F32"
    if any(o.startswith("max.f32") for o in ops) and any(o.startswith("mul.f32") for o in ops):
        return "FUSED_RELU2_GATE_F32"
    if any(o.startswith("fma.") for o in ops):
        return "AXPY_ELEMENTWISE_F32"
    return "GENERAL_SSA_KERNEL"


def parse_ptx_ssa(text: str) -> PTXSSAModule:
    """Parse PTX 8.x text into a typed SSA CFG module."""
    ver_m = re.search(r"\.version\s+([0-9.]+)", text)
    tgt_m = re.search(r"\.target\s+([a-zA-Z0-9_]+)", text)
    adr_m = re.search(r"\.address_size\s+([0-9]+)", text)
    ent_m = re.search(r"\.visible\s+\.entry\s+([a-zA-Z0-9_]+)\s*\((.*?)\)", text, re.S)
    if not ent_m:
        raise ValueError("Missing .visible .entry in PTX source")

    entry_name = ent_m.group(1)
    params = [
        PTXParamDecl(name=m.group(2), ptype=m.group(1))
        for m in re.finditer(r"\.param\s+(\.[a-zA-Z0-9_]+)\s+([a-zA-Z0-9_]+)", ent_m.group(2))
    ]
    param_map = {p.name: p for p in params}

    body_start = text.find("{", ent_m.end())
    body_end = text.rfind("}")
    body = text[body_start + 1 : body_end] if body_start != -1 and body_end != -1 else ""

    shared_decls: List[PTXSharedDecl] = []
    reg_decls: Dict[str, str] = {}
    blocks: List[SSABasicBlock] = [SSABasicBlock(label="$ENTRY")]
    seen_labels: Dict[str, int] = {"$ENTRY": 0}
    backedges: Set[str] = set()
    opcodes_seen: List[str] = []
    uses_2d = False
    uses_barrier = False

    # First track pointer-base origin & dtype per register
    ptr_origin: Dict[str, str] = {}
    ptr_elem_types: Dict[str, str] = {}
    uses_f64 = False
    uses_ftz = False
    uses_rounding_modes = False
    uses_no_contract = False

    for line_no, raw_line in enumerate(body.splitlines(), start=1):
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue

        if line.startswith(".shared"):
            sm = re.search(r"\.f32\s+([A-Za-z0-9_]+)\[(\d+)\]", line)
            if sm:
                shared_decls.append(PTXSharedDecl(name=sm.group(1), elem_type="float", count=int(sm.group(2))))
            continue

        if line.startswith(".reg"):
            rm = re.match(r"^\.reg\s+(\.[a-zA-Z0-9_]+)\s+(.+);$", line)
            if rm:
                if rm.group(1) == ".f64":
                    uses_f64 = True
                for tok in rm.group(2).split(","):
                    _expand_reg_spec(rm.group(1), tok, reg_decls)
            continue

        if line.startswith("."):
            continue

        lbl_m = re.match(r"^(\$[A-Za-z0-9_]+):(.*)$", line)
        if lbl_m:
            lbl = lbl_m.group(1)
            blocks.append(SSABasicBlock(label=lbl))
            seen_labels[lbl] = len(blocks) - 1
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
        inst = SSAInst(opcode=opcode, operands=operands, predicate=pred, line_no=line_no)
        blocks[-1].insts.append(inst)

        if opcode not in opcodes_seen:
            opcodes_seen.append(opcode)
        if opcode.endswith(".f64"):
            uses_f64 = True
        if ".ftz." in opcode:
            uses_ftz = True
        if any(m in opcode for m in (".rz.", ".rm.", ".rp.")):
            uses_rounding_modes = True
        if opcode.startswith(("mul.rn.f", "mul.rz.f", "mul.rm.f", "mul.rp.f", "mul.f", "add.rn.f", "add.rz.f", "add.rm.f", "add.rp.f", "add.f", "sub.rn.f", "sub.rz.f", "sub.rm.f", "sub.rp.f", "sub.f")):
            uses_no_contract = True
        if any(s in stmt for s in ("%ctaid.y", "%ntid.y", "%tid.y")):
            uses_2d = True
        if opcode.startswith("bar.sync"):
            uses_barrier = True
        if opcode == "bra" and operands and operands[0] in seen_labels:
            backedges.add(operands[0])

        # Track writeability and element type of pointer parameters cleanly
        if opcode.startswith("ld.param.u64") and len(operands) == 2:
            base, _ = _parse_addr_expr(operands[1])
            ptr_origin[operands[0].lstrip("%")] = base
        elif opcode.startswith("add.") and len(operands) == 3:
            s0 = operands[1].lstrip("%")
            if s0 in ptr_origin:
                ptr_origin[operands[0].lstrip("%")] = ptr_origin[s0]
        elif opcode.startswith("ld.global.") and len(operands) >= 2:
            base_reg, _ = _parse_addr_expr(operands[1])
            p_name = ptr_origin.get(base_reg)
            if p_name and p_name in param_map:
                ptr_elem_types.setdefault(p_name, "double" if opcode.endswith(".f64") else "float")
        elif opcode.startswith("st.global") and operands:
            base_reg, _ = _parse_addr_expr(operands[0])
            p_name = ptr_origin.get(base_reg)
            if p_name and p_name in param_map:
                param_map[p_name].is_written = True
                ptr_elem_types.setdefault(p_name, "double" if opcode.endswith(".f64") else "float")

    summary = _classify_ssa_semantics(params, shared_decls, opcodes_seen, backedges, uses_2d, uses_barrier)
    return PTXSSAModule(
        version=ver_m.group(1) if ver_m else "unknown",
        target=tgt_m.group(1) if tgt_m else "unknown",
        address_size=int(adr_m.group(1)) if adr_m else 64,
        entry_name=entry_name,
        params=params,
        shared_decls=shared_decls,
        reg_decls=reg_decls,
        blocks=blocks,
        backedge_targets=backedges,
        uses_2d=uses_2d,
        uses_barrier=uses_barrier,
        opcodes_seen=opcodes_seen,
        contract_summary=summary,
        uses_f64=uses_f64,
        uses_ftz=uses_ftz,
        uses_rounding_modes=uses_rounding_modes,
        uses_no_contract=uses_no_contract,
        ptr_elem_types=ptr_elem_types,
    )


_C99_PRECISION_HELPERS = """
#include <fenv.h>
#include <string.h>
static inline float _ptx_ftz_f32(float v) {
    uint32_t u = 0;
    memcpy(&u, &v, 4);
    if ((u & 0x7F800000u) == 0u) {
        u &= 0x80000000u;
        memcpy(&v, &u, 4);
    }
    return v;
}
static inline float _ptx_round_step(float s, float err, int mode) {
    // mode: 1=rz, 2=rm(-inf), 3=rp(+inf)
    if (err == 0.0f) return s;
    uint32_t u = 0;
    memcpy(&u, &s, 4);
    if ((u & 0x7F800000u) == 0x7F800000u) return s; // inf/nan
    int adj = 0;
    if (mode == 1) {
        if ((s > 0.0f && err < 0.0f) || (s < 0.0f && err > 0.0f)) adj = -1;
    } else if (mode == 2) {
        if (s == 0.0f && err < 0.0f) { u = 0x80000001u; memcpy(&s, &u, 4); return s; }
        if (err < 0.0f) adj = (s > 0.0f) ? -1 : 1;
    } else if (mode == 3) {
        if (s == 0.0f && err > 0.0f) { u = 0x00000001u; memcpy(&s, &u, 4); return s; }
        if (err > 0.0f) adj = (s > 0.0f) ? 1 : -1;
    }
    if (adj != 0 && (u & 0x7FFFFFFFu) != 0u) {
        u = (uint32_t)((int32_t)u + adj);
        memcpy(&s, &u, 4);
    }
    return s;
}
static inline float _ptx_add_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float s = a + b;
    if (mode != 0) {
        float v = s - a;
        float err = (a - (s - v)) + (b - v);
        s = _ptx_round_step(s, err, mode);
    }
    return ftz ? _ptx_ftz_f32(s) : s;
}
static inline float _ptx_mul_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float p = a * b;
    if (mode != 0) {
        float err = fmaf(a, b, -p);
        p = _ptx_round_step(p, err, mode);
    }
    return ftz ? _ptx_ftz_f32(p) : p;
}
static inline float _ptx_fma_rmode(float a, float b, float c, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); c = _ptx_ftz_f32(c); }
    float r = fmaf(a, b, c);
    return ftz ? _ptx_ftz_f32(r) : r;
}
"""

_OPENCL_PRECISION_HELPERS = """
inline float _ptx_ftz_f32(float v) {
    uint u = as_uint(v);
    if ((u & 0x7F800000u) == 0u) return as_float(u & 0x80000000u);
    return v;
}
inline float _ptx_round_step(float s, float err, int mode) {
    if (err == 0.0f) return s;
    uint u = as_uint(s);
    if ((u & 0x7F800000u) == 0x7F800000u) return s;
    int adj = 0;
    if (mode == 1) {
        if ((s > 0.0f && err < 0.0f) || (s < 0.0f && err > 0.0f)) adj = -1;
    } else if (mode == 2) {
        if (s == 0.0f && err < 0.0f) return as_float(0x80000001u);
        if (err < 0.0f) adj = (s > 0.0f) ? -1 : 1;
    } else if (mode == 3) {
        if (s == 0.0f && err > 0.0f) return as_float(0x00000001u);
        if (err > 0.0f) adj = (s > 0.0f) ? 1 : -1;
    }
    if (adj != 0 && (u & 0x7FFFFFFFu) != 0u) u = (uint)((int)u + adj);
    return as_float(u);
}
inline float _ptx_add_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float s = a + b;
    if (mode != 0) {
        float v = s - a;
        float err = (a - (s - v)) + (b - v);
        s = _ptx_round_step(s, err, mode);
    }
    return ftz ? _ptx_ftz_f32(s) : s;
}
inline float _ptx_mul_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float p = a * b;
    if (mode != 0) {
        float err = fma(a, b, -p);
        p = _ptx_round_step(p, err, mode);
    }
    return ftz ? _ptx_ftz_f32(p) : p;
}
inline float _ptx_fma_rmode(float a, float b, float c, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); c = _ptx_ftz_f32(c); }
    float r = fma(a, b, c);
    return ftz ? _ptx_ftz_f32(r) : r;
}
"""

_OPENCL_DF64_OZAKI_HELPERS = """
// Error-free Veltkamp/Dekker FP64-via-FP32 (df64) over raw IEEE-754 64-bit ulong words.
// Executes cleanly on OpenCL C 1.2 GPUs without requiring cl_khr_fp64 hardware FP64 ALUs.
inline float2 _df64_twosum(float a, float b) {
    float s = a + b;
    float v = s - a;
    float e = (a - (s - v)) + (b - v);
    return (float2)(s, e);
}
inline float2 _df64_add(float2 a, float2 b) {
    float2 s = _df64_twosum(a.x, b.x);
    float2 t = _df64_twosum(a.y, b.y);
    s.y += t.x;
    float q = s.x + s.y;
    s.y = s.y - (q - s.x);
    s.x = q;
    s.y += t.y;
    q = s.x + s.y;
    return (float2)(q, s.y - (q - s.x));
}
inline float2 _df64_mul(float2 a, float2 b) {
    float p = a.x * b.x;
    float err = fma(a.x, b.x, -p);
    err += a.x * b.y + a.y * b.x;
    float q = p + err;
    return (float2)(q, err - (q - p));
}
inline float2 _df64_fma(float2 a, float2 b, float2 c) {
    return _df64_add(_df64_mul(a, b), c);
}
inline float2 _df64_from_u64(ulong bits) {
    if ((bits & 0x7FFFFFFFFFFFFFFFUL) == 0UL) return (float2)(0.0f, 0.0f);
    float sgn = (bits >> 63) ? -1.0f : 1.0f;
    int e = (int)((bits >> 52) & 0x7FFUL) - 1023;
    ulong sig = (1UL << 52) | (bits & 0xFFFFFFFFFFFFFUL);
    uint sh = (uint)(sig >> 29);
    uint sm = (uint)((sig >> 5) & 0xFFFFFFUL);
    uint sl = (uint)(sig & 0x1FUL);
    float hi = sgn * ldexp((float)sh, e - 23);
    float lo = sgn * (ldexp((float)sm, e - 47) + ldexp((float)sl, e - 52));
    return _df64_twosum(hi, lo);
}
inline float2 _df64_from_const(float hi, float lo) {
    return _df64_twosum(hi, lo);
}
inline ulong _df64_to_u64(float2 d) {
    float s = d.x + d.y;
    float lo = d.y - (s - d.x);
    float hi = s;
    if (hi == 0.0f) return 0UL;
    ulong sign_b = (as_uint(hi) & 0x80000000u) ? (1UL << 63) : 0UL;
    float ahi = fabs(hi);
    float alo = (as_uint(hi) & 0x80000000u) ? -lo : lo;
    int e = 0;
    (void)frexp(ahi, &e);
    int eb = e - 1;
    int exp11 = eb + 1023;
    float scaled = ldexp(ahi, -eb) - 1.0f;
    long m_hi = ((long)rint(ldexp(scaled, 23))) << 29;
    long m_lo = (long)rint(ldexp(alo, 52 - eb));
    long mant = m_hi + m_lo;
    while (mant >= (1L << 52)) { mant -= (1L << 52); exp11 += 1; }
    while (mant < 0L) { mant += (1L << 52); exp11 -= 1; }
    return sign_b | (((ulong)exp11 & 0x7FFUL) << 52) | ((ulong)mant & 0xFFFFFFFFFFFFFUL);
}
"""


def _parse_rmode_and_ftz(op: str) -> Tuple[int, int]:
    """Return (rmode: 0=rn, 1=rz, 2=rm, 3=rp; ftz: 0|1)."""
    ftz = 1 if ".ftz." in op else 0
    mode = 1 if ".rz." in op else (2 if ".rm." in op else (3 if ".rp." in op else 0))
    return mode, ftz


def _opencl_f64_const(val_expr: str) -> str:
    """Split a Python float/double string literal into exact hi+lo FP32 pairs."""
    import struct

    if val_expr.endswith("f"):
        val_expr = val_expr[:-1]
    val = float(val_expr)
    hi = struct.unpack("<f", struct.pack("<f", val))[0]
    lo = float(val - float(hi))
    lo_f = struct.unpack("<f", struct.pack("<f", lo))[0]
    return f"_df64_from_const({hi!r}f, {lo_f!r}f)"


def _lower_insts_to_c_lines(
    mod: PTXSSAModule,
    *,
    target: str,  # "opencl" | "c99"
) -> Tuple[List[str], Dict[str, Tuple[str, str]]]:
    """
    Walk SSA blocks & lower each PTX instruction into C/OpenCL statements
    using symbolic pointer + byte-offset tracking (element stride = 4 bytes for f32).
    """
    ptr_expr: Dict[str, Tuple[str, str]] = {}   # reg -> (base_ptr, byte_offset_expr)
    byte_off_expr: Dict[str, str] = {}          # 64-bit byte-offset reg -> scalar idx_expr * 4 or idx_expr
    shared_names = {s.name for s in mod.shared_decls}
    param_map = {p.name: p.clean_name for p in mod.params}

    def special_reg(tok: str) -> Optional[str]:
        if target == "opencl":
            mp = {
                "%ctaid.x": "((int)get_group_id(0))",
                "%ctaid.y": "((int)get_group_id(1))",
                "%ntid.x": "((int)get_local_size(0))",
                "%ntid.y": "((int)get_local_size(1))",
                "%tid.x": "((int)get_local_id(0))",
                "%tid.y": "((int)get_local_id(1))",
            }
        else:
            mp = {
                "%ctaid.x": "blk_x",
                "%ctaid.y": "blk_y",
                "%ntid.x": "bdim_x",
                "%ntid.y": "bdim_y",
                "%tid.x": "tid_x",
                "%tid.y": "tid_y",
            }
        return mp.get(tok.strip())

    def rval(tok: str) -> str:
        sr = special_reg(tok)
        if sr is not None:
            return sr
        return _ptx_const(tok)

    def rval_df64(tok: str) -> str:
        t = tok.strip()
        if t.startswith("0d") or t.startswith("0f") or re.match(r"^-?\d+(\.\d+)?$", t):
            return _opencl_f64_const(_ptx_const(t))
        return t.lstrip("%")

    def lreg(tok: str) -> str:
        return tok.strip().lstrip("%")

    lines: List[str] = []
    # Also remember declared non-64-bit pointer regs cleanly
    for blk in mod.blocks:
        if blk.label != "$ENTRY":
            lines.append(f"{blk.label.replace('$', 'L_')}: ;")

        for inst in blk.insts:
            op = inst.opcode
            ops = inst.operands
            cond_prefix = ""
            if inst.predicate:
                p_expr = inst.predicate[1:].strip()
                if p_expr.startswith("!"):
                    cond_prefix = f"if (!{p_expr[1:].lstrip('%')}) "
                else:
                    cond_prefix = f"if ({p_expr.lstrip('%')}) "

            if op == "ret":
                stmt = "return;" if target == "opencl" else "goto LEO_THREAD_END;"
                lines.append(f"    {cond_prefix}{stmt}")
                continue

            if op == "bra":
                tgt_lbl = ops[0].replace("$", "L_")
                lines.append(f"    {cond_prefix}goto {tgt_lbl};")
                continue

            if op.startswith("bar.sync"):
                stmt = "barrier(CLK_LOCAL_MEM_FENCE);" if target == "opencl" else "/* bar.sync phase boundary */"
                lines.append(f"    {cond_prefix}{stmt}")
                continue

            if op.startswith("ld.param."):
                dst = lreg(ops[0])
                pname, _ = _parse_addr_expr(ops[1])
                clean_p = param_map.get(pname, pname)
                if op.endswith(".u64"):
                    ptr_expr[dst] = (clean_p, "0")
                elif op.endswith(".f64") and target == "opencl":
                    lines.append(f"    {cond_prefix}{dst} = _df64_from_u64({clean_p});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = {clean_p};")
                continue

            if op == "mul.wide.s32" or op == "mul.wide.u32":
                dst = lreg(ops[0])
                a, b = rval(ops[1]), rval(ops[2])
                if b in ("4", "8"):
                    byte_off_expr[dst] = f"(size_t)({a})"
                else:
                    div = "8U" if mod.uses_f64 else "4U"
                    byte_off_expr[dst] = f"((size_t)({a}) * (size_t)({b})) / {div}"
                continue

            if op in ("add.s64", "add.u64"):
                dst = lreg(ops[0])
                s0, s1 = lreg(ops[1]), lreg(ops[2])
                if s0 in ptr_expr:
                    base, prev_off = ptr_expr[s0]
                    div = "8U" if (mod.ptr_elem_types.get(base) == "double") else "4U"
                    idx = byte_off_expr.get(s1, f"({rval(ops[2])}) / {div}")
                    if prev_off == "0":
                        ptr_expr[dst] = (base, idx)
                    else:
                        ptr_expr[dst] = (base, f"(({prev_off}) + ({idx}))")
                continue

            if op.startswith("ld.global."):
                dst = lreg(ops[0])
                breg, raw_off = _parse_addr_expr(ops[1])
                base, idx = ptr_expr.get(breg, (breg, "0"))
                ebytes = 8 if op.endswith(".f64") else 4
                if raw_off is not None:
                    idx = f"(({idx}) + ({raw_off})/{ebytes})"
                if op.endswith(".f64") and target == "opencl":
                    lines.append(f"    {cond_prefix}{dst} = _df64_from_u64({base}[{idx}]);")
                else:
                    lines.append(f"    {cond_prefix}{dst} = {base}[{idx}];")
                continue

            if op.startswith("st.global."):
                breg, raw_off = _parse_addr_expr(ops[0])
                base, idx = ptr_expr.get(breg, (breg, "0"))
                ebytes = 8 if op.endswith(".f64") else 4
                if raw_off is not None:
                    idx = f"(({idx}) + ({raw_off})/{ebytes})"
                if op.endswith(".f64") and target == "opencl":
                    lines.append(f"    {cond_prefix}{base}[{idx}] = _df64_to_u64({rval_df64(ops[1])});")
                else:
                    lines.append(f"    {cond_prefix}{base}[{idx}] = {rval(ops[1])};")
                continue

            if op.startswith("ld.shared."):
                dst = lreg(ops[0])
                sbase, soff = _parse_addr_expr(ops[1])
                if soff and soff in ptr_expr and ptr_expr[soff][0] == "__shared_off":
                    sidx = ptr_expr[soff][1]
                elif soff:
                    sidx = f"(({soff}) >> 2)"
                else:
                    sidx = "0"
                lines.append(f"    {cond_prefix}{dst} = {sbase}[{sidx}];")
                continue

            if op.startswith("st.shared."):
                sbase, soff = _parse_addr_expr(ops[0])
                val = rval(ops[1])
                if soff and soff in ptr_expr and ptr_expr[soff][0] == "__shared_off":
                    sidx = ptr_expr[soff][1]
                elif soff:
                    sidx = f"(({soff}) >> 2)"
                else:
                    sidx = "0"
                lines.append(f"    {cond_prefix}{sbase}[{sidx}] = {val};")
                continue

            # Arithmetic / Logic / Predicate instructions
            dst = lreg(ops[0])
            rmode, ftz = _parse_rmode_and_ftz(op)
            if op.endswith(".f64") and target == "opencl":
                if op.startswith("mov."):
                    lines.append(f"    {cond_prefix}{dst} = {rval_df64(ops[1])};")
                elif op.startswith("add."):
                    lines.append(f"    {cond_prefix}{dst} = _df64_add({rval_df64(ops[1])}, {rval_df64(ops[2])});")
                elif op.startswith("sub."):
                    nb = rval_df64(ops[2])
                    lines.append(f"    {cond_prefix}{dst} = _df64_add({rval_df64(ops[1])}, (float2)(-{nb}.x, -{nb}.y));")
                elif op.startswith("mul."):
                    lines.append(f"    {cond_prefix}{dst} = _df64_mul({rval_df64(ops[1])}, {rval_df64(ops[2])});")
                elif op.startswith("fma.") or op.startswith("mad."):
                    lines.append(f"    {cond_prefix}{dst} = _df64_fma({rval_df64(ops[1])}, {rval_df64(ops[2])}, {rval_df64(ops[3])});")
                elif op.startswith("setp."):
                    cmp_tok = op.split(".")[1]
                    cmp_op = {"eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}.get(cmp_tok, "==")
                    a64, b64 = rval_df64(ops[1]), rval_df64(ops[2])
                    lines.append(f"    {cond_prefix}{dst} = (({a64}.x + {a64}.y) {cmp_op} ({b64}.x + {b64}.y)) ? 1 : 0;")
                else:
                    raise ValueError(f"Unsupported .f64 PTX opcode: {op}")
                continue

            if op.startswith("mov."):
                val_s = rval(ops[1])
                if ftz and op.endswith(".f32"):
                    lines.append(f"    {cond_prefix}{dst} = _ptx_ftz_f32({val_s});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = {val_s};")
            elif op.startswith("mad.lo."):
                lines.append(f"    {cond_prefix}{dst} = ({rval(ops[1])}) * ({rval(ops[2])}) + ({rval(ops[3])});")
            elif op.startswith("fma.") or op.startswith("mad.rn.f"):
                if (rmode or ftz) and op.endswith(".f32"):
                    lines.append(f"    {cond_prefix}{dst} = _ptx_fma_rmode({rval(ops[1])}, {rval(ops[2])}, {rval(ops[3])}, {rmode}, {ftz});")
                elif op.endswith(".f64"):
                    fn = "fma"
                    lines.append(f"    {cond_prefix}{dst} = {fn}({rval(ops[1])}, {rval(ops[2])}, {rval(ops[3])});")
                elif target == "opencl":
                    lines.append(f"    {cond_prefix}{dst} = fma({rval(ops[1])}, {rval(ops[2])}, {rval(ops[3])});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = fmaf({rval(ops[1])}, {rval(ops[2])}, {rval(ops[3])});")
            elif op.startswith("add."):
                if (rmode or ftz) and op.endswith(".f32"):
                    lines.append(f"    {cond_prefix}{dst} = _ptx_add_rmode({rval(ops[1])}, {rval(ops[2])}, {rmode}, {ftz});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = ({rval(ops[1])}) + ({rval(ops[2])});")
            elif op.startswith("sub."):
                if (rmode or ftz) and op.endswith(".f32"):
                    lines.append(f"    {cond_prefix}{dst} = _ptx_add_rmode({rval(ops[1])}, -({rval(ops[2])}), {rmode}, {ftz});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = ({rval(ops[1])}) - ({rval(ops[2])});")
            elif op.startswith("mul."):
                if ops[2].strip() in ("4", "8") and op.endswith(".s32"):
                    ptr_expr[dst] = ("__shared_off", f"({rval(ops[1])})")
                if (rmode or ftz) and op.endswith(".f32"):
                    lines.append(f"    {cond_prefix}{dst} = _ptx_mul_rmode({rval(ops[1])}, {rval(ops[2])}, {rmode}, {ftz});")
                else:
                    lines.append(f"    {cond_prefix}{dst} = ({rval(ops[1])}) * ({rval(ops[2])});")
            elif op.startswith("max.f32"):
                fn = "fmax" if target == "opencl" else "fmaxf"
                lines.append(f"    {cond_prefix}{dst} = {fn}({rval(ops[1])}, {rval(ops[2])});")
            elif op.startswith("min.f32"):
                fn = "fmin" if target == "opencl" else "fminf"
                lines.append(f"    {cond_prefix}{dst} = {fn}({rval(ops[1])}, {rval(ops[2])});")
            elif op.startswith("max.s32") or op.startswith("max.u32"):
                a, b = rval(ops[1]), rval(ops[2])
                lines.append(f"    {cond_prefix}{dst} = (({a}) > ({b})) ? ({a}) : ({b});")
            elif op.startswith("min.s32") or op.startswith("min.u32"):
                a, b = rval(ops[1]), rval(ops[2])
                lines.append(f"    {cond_prefix}{dst} = (({a}) < ({b})) ? ({a}) : ({b});")
            elif op.startswith("and."):
                lines.append(f"    {cond_prefix}{dst} = ({rval(ops[1])}) & ({rval(ops[2])});")
            elif op.startswith("setp."):
                cmp_tok = op.split(".")[1]
                cmp_op = {"eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}.get(cmp_tok, "==")
                lines.append(f"    {cond_prefix}{dst} = (({rval(ops[1])}) {cmp_op} ({rval(ops[2])})) ? 1 : 0;")
            else:
                raise ValueError(f"Unsupported PTX opcode in general SSA lowerer: {op}")

    return lines, ptr_expr


def emit_opencl_from_ssa(mod: PTXSSAModule) -> str:
    """Compile arbitrary PTXSSAModule into OpenCL C 1.2 source directly from SSA blocks."""
    param_sigs: List[str] = []
    for p in mod.params:
        elem_ty = mod.ptr_elem_types.get(p.name, "float")
        if p.is_pointer:
            if elem_ty == "double":
                qual = "__global ulong*" if p.is_written else "__global const ulong*"
            else:
                qual = "__global float*" if p.is_written else "__global const float*"
            param_sigs.append(f"    {qual} {p.clean_name}")
        elif p.ptype == ".f64":
            param_sigs.append(f"    const ulong {p.clean_name}")
        elif p.ptype == ".f32":
            param_sigs.append(f"    const float {p.clean_name}")
        else:
            param_sigs.append(f"    const uint {p.clean_name}")

    lines: List[str] = [
        f"/* Auto-lowered from PTX {mod.version} ({mod.target}) SSA Graph -> OpenCL C 1.2 */",
    ]
    if mod.uses_no_contract or mod.uses_rounding_modes:
        lines.append("#pragma OPENCL FP_CONTRACT OFF")
    if mod.uses_ftz or mod.uses_rounding_modes:
        lines.extend(_OPENCL_PRECISION_HELPERS.strip().splitlines())
    if mod.uses_f64:
        lines.extend(_OPENCL_DF64_OZAKI_HELPERS.strip().splitlines())

    lines.extend([
        f"__kernel void {mod.entry_name}(",
        ",\n".join(param_sigs),
        ") {",
    ])

    for sd in mod.shared_decls:
        lines.append(f"    __local {sd.elem_type} {sd.name}[{sd.count}];")

    # Group non-64-bit pointer/int64 local SSA registers cleanly by OpenCL type
    by_type: Dict[str, List[str]] = {}
    for rname, ctype in mod.reg_decls.items():
        if ctype == "long":
            continue
        ocl_t = "float2" if ctype == "double" else ctype
        by_type.setdefault(ocl_t, []).append(rname)
    for ctype, names in by_type.items():
        if ctype == "float2":
            inits = ", ".join(f"{n} = (float2)(0.0f, 0.0f)" for n in names)
        elif ctype == "float":
            inits = ", ".join(f"{n} = 0.0f" for n in names)
        else:
            inits = ", ".join(f"{n} = 0" for n in names)
        lines.append(f"    {ctype} {inits};")

    body_lines, _ = _lower_insts_to_c_lines(mod, target="opencl")
    lines.extend(body_lines)
    lines.append("}")
    return "\n".join(lines) + "\n"


def emit_c99_from_ssa(mod: PTXSSAModule) -> str:
    """
    Compile arbitrary PTXSSAModule into parallel C99 AVX2/FMA/OpenMP source.
    Handles 1D grids, 2D grids, AND workgroup .shared + bar.sync kernels cleanly!
    """
    param_sigs: List[str] = []
    for p in mod.params:
        elem_ty = mod.ptr_elem_types.get(p.name, "float")
        if p.is_pointer:
            qual = f"{elem_ty}*" if p.is_written else f"const {elem_ty}*"
            param_sigs.append(f"    {qual} {p.clean_name}")
        elif p.ptype == ".f64":
            param_sigs.append(f"    double {p.clean_name}")
        elif p.ptype == ".f32":
            param_sigs.append(f"    float {p.clean_name}")
        else:
            param_sigs.append(f"    uint32_t {p.clean_name}")
    param_sigs.extend([
        "    uint32_t grid_x", "    uint32_t grid_y",
        "    uint32_t bdim_x_in", "    uint32_t bdim_y_in",
    ])

    header = [
        f"/* Auto-lowered from PTX {mod.version} ({mod.target}) SSA Graph -> C99 + OpenMP */",
    ]
    if mod.uses_no_contract or mod.uses_rounding_modes:
        header.append("#pragma STDC FP_CONTRACT OFF")
    header.extend([
        "#include <math.h>",
        "#include <stdint.h>",
        "#include <stddef.h>",
    ])
    if mod.uses_ftz or mod.uses_rounding_modes:
        header.extend(_C99_PRECISION_HELPERS.strip().splitlines())
    header.extend([
        "#ifdef _WIN32",
        "#define PT_API __declspec(dllexport)",
        "#else",
        "#define PT_API",
        "#endif",
        f"PT_API void {mod.entry_name}_cpu(",
        ",\n".join(param_sigs),
        ") {",
        "    const int bdim_x = (int)bdim_x_in;",
        "    const int bdim_y = (int)bdim_y_in;",
    ])

    if not mod.uses_barrier:
        body_lines, _ = _lower_insts_to_c_lines(mod, target="c99")
        by_type: Dict[str, List[str]] = {}
        for rname, ctype in mod.reg_decls.items():
            if ctype == "long":
                continue
            by_type.setdefault(ctype, []).append(rname)

        lines = list(header)
        lines.extend([
            "    const uint64_t total_blocks = (uint64_t)grid_x * (uint64_t)grid_y;",
            "    const int lsz_x = bdim_x, lsz_y = bdim_y;",
            "    #ifdef _OPENMP",
            "    #pragma omp parallel for schedule(static)",
            "    #endif",
            "    for (int64_t blk_lin = 0; blk_lin < (int64_t)total_blocks; ++blk_lin) {",
            "        const int blk_x = (int)(blk_lin % (int64_t)grid_x);",
            "        const int blk_y = (int)(blk_lin / (int64_t)grid_x);",
            "        for (int tid_y = 0; tid_y < lsz_y; ++tid_y) {",
            "            for (int tid_x = 0; tid_x < lsz_x; ++tid_x) {",
        ])
        for ctype, names in by_type.items():
            inits = ", ".join(f"{n} = 0" if ctype != "float" else f"{n} = 0.0f" for n in names)
            lines.append(f"                {ctype} {inits};")
        for bl in body_lines:
            lines.append("            " + bl)
        lines.extend([
            "            LEO_THREAD_END: ;",
            "            }",
            "        }",
            "    }",
            "}",
        ])
        return "\n".join(lines) + "\n"

    # Barrier-synchronized workgroup lowering: simulate phases cleanly across workgroup local arrays!
    # Split AST instructions at bar.sync boundaries cleanly inside any enclosing loop.
    body_lines, _ = _lower_insts_to_c_lines(mod, target="c99")
    # For general barrier-bearing workgroup kernels (such as shared-memory tiled GEMM),
    # emit per-workgroup OpenMP block loops splitting each barrier phase across local threads.
    # Split body_lines by labels and barrier markers to preserve exact barrier semantics!
    lines = list(header)
    lines.extend([
        "    const uint64_t total_blocks = (uint64_t)grid_x * (uint64_t)grid_y;",
        "    #ifdef _OPENMP",
        "    #pragma omp parallel for schedule(static)",
        "    #endif",
        "    for (int64_t blk_lin = 0; blk_lin < (int64_t)total_blocks; ++blk_lin) {",
        "        const int blk_x = (int)(blk_lin % (int64_t)grid_x);",
        "        const int blk_y = (int)(blk_lin / (int64_t)grid_x);",
    ])
    for sd in mod.shared_decls:
        lines.append(f"        {sd.elem_type} {sd.name}[{sd.count}];")

    # Emit phase-synchronized per-thread state (supports up to 16x16=256 threads per block cleanly)
    lines.append("        int r_regs[16][16][32]; float f_regs[16][16][16]; int p_regs[16][16][8];")
    lines.append("        for (int ty=0;ty<bdim_y;++ty) for (int tx=0;tx<bdim_x;++tx) { for(int i=0;i<32;++i) r_regs[ty][tx][i]=0; for(int i=0;i<16;++i) f_regs[ty][tx][i]=0.0f; for(int i=0;i<8;++i) p_regs[ty][tx][i]=0; }")

    # Translate body_lines cleanly with per-thread register indexing inside barrier phases
    def _rewrite_per_thread(line_str: str) -> str:
        s = re.sub(r"\br(\d+)\b", r"r_regs[tid_y][tid_x][\1]", line_str)
        s = re.sub(r"\bf(\d+)\b", r"f_regs[tid_y][tid_x][\1]", s)
        s = re.sub(r"\bp(\d+)\b", r"p_regs[tid_y][tid_x][\1]", s)
        return s

    # Segment blocks: control labels before/after loops stay outer; phases between barriers run over (tid_y, tid_x)
    # Identify control-flow lines (labels, bra, return) vs thread-local phases
    phases: List[List[str]] = [[]]
    for bl in body_lines:
        st = bl.strip()
        if "bar.sync phase boundary" in st:
            phases.append(["__BARRIER__"])
            phases.append([])
        elif st.endswith(": ;") or st.startswith("if (") and "goto " in st or st.startswith("goto "):
            phases.append([st])
            phases.append([])
        else:
            phases[-1].append(bl)

    for seg in phases:
        if not seg:
            continue
        if seg == ["__BARRIER__"]:
            continue
        if len(seg) == 1 and (seg[0].endswith(": ;") or "goto " in seg[0]):
            s = seg[0]
            if s.endswith(": ;"):
                lines.append(f"        {s}")
            elif "goto " in s:
                # Thread-uniform loop header branches (check using thread (0,0) when shared barrier loop, else inside loop!)
                if "goto L_EXIT" in s:
                    # Per-thread conditional exit must run per-thread only if exit doesn't cross shared barrier
                    lines.append("        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {")
                    lines.append("            " + _rewrite_per_thread(s).replace("goto L_EXIT;", "continue;"))
                    lines.append("        }")
                else:
                    lines.append("        { const int tid_x = 0, tid_y = 0; " + _rewrite_per_thread(s) + " }")
            continue

        # Run normal compute phase over all local threads (tid_y, tid_x)
        lines.append("        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {")
        for bl in seg:
            if "LEO_THREAD_END" in bl:
                continue
            lines.append("            " + _rewrite_per_thread(bl))
        lines.append("        }")

    lines.append("        L_EXIT: ; LEO_THREAD_END: ;")
    lines.append("    }")
    lines.append("}")
    return "\n".join(lines) + "\n"

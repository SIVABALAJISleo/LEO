"""
ptx_lifter/spirv_emitter.py
===========================
Pure-Python SPIR-V 1.0 Binary Assembler for PTX 8.x SSA Modules (`PTXSSAModule`).

Emits genuine little-endian binary SPIR-V 1.0 modules (magic ``0x07230203``,
``OpMemoryModel Physical64 OpenCL``, ``OpEntryPoint Kernel``) with zero external
``llvm-spirv`` or ``spirv-as`` dependencies, and executes them live on Intel UHD
Graphics via ``clCreateProgramWithIL`` + ``clBuildProgram``.
"""

from __future__ import annotations

import ctypes
import platform
import struct
from typing import Dict, List, Optional, Tuple

import numpy as np

from ptx_lifter.ssa_lowerer import PTXSSAModule, SSAInst, _parse_rmode_and_ftz

SPV_MAGIC = 0x07230203
SPV_VERSION_1_0 = 0x00010000
SPV_GENERATOR_LEO = 0x004C454F

# SPIR-V Opcodes (Khronos SPIR-V 1.0 Specification)
OP_NOP = 0
OP_NAME = 5
OP_EXT_INST_IMPORT = 11
OP_EXT_INST = 12
OP_MEMORY_MODEL = 14
OP_ENTRY_POINT = 15
OP_CAPABILITY = 17
OP_TYPE_VOID = 19
OP_TYPE_BOOL = 20
OP_TYPE_INT = 21
OP_TYPE_FLOAT = 22
OP_TYPE_VECTOR = 23
OP_TYPE_ARRAY = 28
OP_TYPE_POINTER = 32
OP_TYPE_FUNCTION = 33
OP_CONSTANT_TRUE = 41
OP_CONSTANT_FALSE = 42
OP_CONSTANT = 43
OP_FUNCTION = 54
OP_FUNCTION_PARAMETER = 55
OP_FUNCTION_END = 56
OP_VARIABLE = 59
OP_LOAD = 61
OP_STORE = 62
OP_ACCESS_CHAIN = 65
OP_IN_BOUNDS_PTR_ACCESS_CHAIN = 70
OP_DECORATE = 71
OP_COMPOSITE_EXTRACT = 81
OP_U_CONVERT = 113
OP_S_CONVERT = 114
OP_BITCAST = 124
OP_F_NEGATE = 127
OP_I_ADD = 128
OP_F_ADD = 129
OP_I_SUB = 130
OP_F_SUB = 131
OP_I_MUL = 132
OP_F_MUL = 133
OP_S_DIV = 135
OP_F_DIV = 136
OP_LOGICAL_OR = 166
OP_LOGICAL_AND = 167
OP_LOGICAL_NOT = 168
OP_SELECT = 169
OP_I_EQUAL = 170
OP_I_NOT_EQUAL = 171
OP_U_GREATER_THAN = 172
OP_S_GREATER_THAN = 173
OP_U_GREATER_THAN_EQUAL = 174
OP_S_GREATER_THAN_EQUAL = 175
OP_U_LESS_THAN = 176
OP_S_LESS_THAN = 177
OP_U_LESS_THAN_EQUAL = 178
OP_S_LESS_THAN_EQUAL = 179
OP_F_ORD_EQUAL = 180
OP_F_ORD_NOT_EQUAL = 182
OP_F_ORD_LESS_THAN = 184
OP_F_ORD_GREATER_THAN = 186
OP_F_ORD_LESS_THAN_EQUAL = 188
OP_F_ORD_GREATER_THAN_EQUAL = 190
OP_SHIFT_RIGHT_LOGICAL = 194
OP_SHIFT_RIGHT_ARITHMETIC = 195
OP_SHIFT_LEFT_LOGICAL = 196
OP_BITWISE_OR = 197
OP_BITWISE_XOR = 198
OP_BITWISE_AND = 199
OP_CONTROL_BARRIER = 224
OP_LABEL = 248
OP_BRANCH = 249
OP_BRANCH_CONDITIONAL = 250
OP_RETURN = 253

OPENCL_STD_FMA = 26

DEC_BUILTIN = 11
DEC_CONSTANT = 22
DEC_NO_CONTRACTION = 42

# Constants
CAP_ADDRESSES = 4
CAP_KERNEL = 6
CAP_INT64 = 11

ADDR_PHYSICAL64 = 2
MEM_OPENCL = 3
EXEC_KERNEL = 6

SC_INPUT = 1
SC_WORKGROUP = 4
SC_CROSS_WORKGROUP = 5
SC_FUNCTION = 7

BUILTIN_WORKGROUP_SIZE = 25
BUILTIN_WORKGROUP_ID = 26
BUILTIN_LOCAL_INVOCATION_ID = 27
BUILTIN_GLOBAL_INVOCATION_ID = 28

SCOPE_WORKGROUP = 2
SEM_ACQ_REL_WG = 0x108  # AcquireRelease (0x8) | WorkgroupMemory (0x100)


def _encode_str_words(text: str) -> List[int]:
    raw = text.encode("utf-8") + b"\x00"
    rem = len(raw) % 4
    if rem:
        raw += b"\x00" * (4 - rem)
    return list(struct.unpack(f"<{len(raw) // 4}I", raw))


def _inst(opcode: int, *words: int) -> List[int]:
    return [((len(words) + 1) << 16) | (opcode & 0xFFFF), *(w & 0xFFFFFFFF for w in words)]


class _SpvModuleBuilder:
    """Structured section builder adhering strictly to Khronos SPIR-V logical layout."""

    def __init__(self) -> None:
        self._next_id = 1
        self.capabilities: List[int] = []
        self.ext_imports: List[int] = []
        self.memory_models: List[int] = []
        self.entry_points: List[int] = []
        self.names: List[int] = []
        self.decorations: List[int] = []
        self.types_consts: List[int] = []
        self.globals: List[int] = []
        self.functions: List[int] = []
        self._consts_i32: Dict[int, int] = {}
        self._consts_i64: Dict[int, int] = {}
        self._consts_f32: Dict[int, int] = {}
        self._arr_wg_types: Dict[int, Tuple[int, int]] = {}

    def fresh(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    def init_core_types(self) -> None:
        self.t_void = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_VOID, self.t_void))

        self.t_bool = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_BOOL, self.t_bool))

        self.t_i32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_INT, self.t_i32, 32, 0))

        self.t_i64 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_INT, self.t_i64, 64, 0))

        self.t_f32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_FLOAT, self.t_f32, 32))

        self.t_v3i64 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_VECTOR, self.t_v3i64, self.t_i64, 3))

        self.t_ptr_in_v3i64 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_in_v3i64, SC_INPUT, self.t_v3i64))

        self.t_ptr_cw_f32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_cw_f32, SC_CROSS_WORKGROUP, self.t_f32))

        self.t_ptr_wg_f32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_wg_f32, SC_WORKGROUP, self.t_f32))

        self.t_ptr_fn_bool = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_fn_bool, SC_FUNCTION, self.t_bool))

        self.t_ptr_fn_i32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_fn_i32, SC_FUNCTION, self.t_i32))

        self.t_ptr_fn_i64 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_fn_i64, SC_FUNCTION, self.t_i64))

        self.t_ptr_fn_f32 = self.fresh()
        self.types_consts.extend(_inst(OP_TYPE_POINTER, self.t_ptr_fn_f32, SC_FUNCTION, self.t_f32))

        self.c_true = self.fresh()
        self.types_consts.extend(_inst(OP_CONSTANT_TRUE, self.t_bool, self.c_true))
        self.c_false = self.fresh()
        self.types_consts.extend(_inst(OP_CONSTANT_FALSE, self.t_bool, self.c_false))

    def c_i32(self, val: int) -> int:
        v = val & 0xFFFFFFFF
        if v not in self._consts_i32:
            cid = self.fresh()
            self.types_consts.extend(_inst(OP_CONSTANT, self.t_i32, cid, v))
            self._consts_i32[v] = cid
        return self._consts_i32[v]

    def c_i64(self, val: int) -> int:
        v = val & 0xFFFFFFFFFFFFFFFF
        if v not in self._consts_i64:
            cid = self.fresh()
            lo = v & 0xFFFFFFFF
            hi = (v >> 32) & 0xFFFFFFFF
            self.types_consts.extend(_inst(OP_CONSTANT, self.t_i64, cid, lo, hi))
            self._consts_i64[v] = cid
        return self._consts_i64[v]

    def c_f32_bits(self, bits: int) -> int:
        b = bits & 0xFFFFFFFF
        if b not in self._consts_f32:
            cid = self.fresh()
            self.types_consts.extend(_inst(OP_CONSTANT, self.t_f32, cid, b))
            self._consts_f32[b] = cid
        return self._consts_f32[b]

    def c_f32(self, val: float) -> int:
        bits = struct.unpack("<I", struct.pack("<f", float(val)))[0]
        return self.c_f32_bits(bits)

    def wg_array_ptr_type(self, count: int) -> Tuple[int, int]:
        if count not in self._arr_wg_types:
            c_len = self.c_i32(count)
            arr_t = self.fresh()
            self.types_consts.extend(_inst(OP_TYPE_ARRAY, arr_t, self.t_f32, c_len))
            ptr_t = self.fresh()
            self.types_consts.extend(_inst(OP_TYPE_POINTER, ptr_t, SC_WORKGROUP, arr_t))
            self._arr_wg_types[count] = (arr_t, ptr_t)
        return self._arr_wg_types[count]

    def add_name(self, target: int, name: str) -> None:
        self.names.extend(_inst(OP_NAME, target, *_encode_str_words(name)))

    def finalize_bytes(self) -> bytes:
        header = [SPV_MAGIC, SPV_VERSION_1_0, SPV_GENERATOR_LEO, self._next_id, 0]
        words = (
            header
            + self.capabilities
            + self.ext_imports
            + self.memory_models
            + self.entry_points
            + self.names
            + self.decorations
            + self.types_consts
            + self.globals
            + self.functions
        )
        return struct.pack(f"<{len(words)}I", *words)


def _strip(op: str) -> str:
    return op.strip().lstrip("%")


def _parse_int_literal(tok: str) -> Optional[int]:
    t = tok.strip()
    if t.startswith("0x") or t.startswith("0X"):
        return int(t, 16)
    try:
        return int(t)
    except ValueError:
        return None


def _parse_f32_literal(tok: str) -> Optional[int]:
    t = tok.strip()
    if t.startswith("0f") and len(t) == 10:
        return int(t[2:], 16)
    return None


def emit_spirv_from_ssa(mod: PTXSSAModule) -> bytes:
    """Assemble binary SPIR-V 1.0 OpenCL Kernel bytes directly from PTXSSAModule."""
    b = _SpvModuleBuilder()
    b.capabilities.extend(_inst(OP_CAPABILITY, CAP_ADDRESSES))
    b.capabilities.extend(_inst(OP_CAPABILITY, CAP_KERNEL))
    b.capabilities.extend(_inst(OP_CAPABILITY, CAP_INT64))
    ext_opencl = b.fresh()
    b.ext_imports.extend(_inst(OP_EXT_INST_IMPORT, ext_opencl, *_encode_str_words("OpenCL.std")))
    b.memory_models.extend(_inst(OP_MEMORY_MODEL, ADDR_PHYSICAL64, MEM_OPENCL))

    b.init_core_types()

    # Input BuiltIn variables
    builtins = {}
    for bname, bid in (
        ("wid", BUILTIN_WORKGROUP_ID),
        ("lid", BUILTIN_LOCAL_INVOCATION_ID),
        ("lsz", BUILTIN_WORKGROUP_SIZE),
        ("gid", BUILTIN_GLOBAL_INVOCATION_ID),
    ):
        vid = b.fresh()
        b.globals.extend(_inst(OP_VARIABLE, b.t_ptr_in_v3i64, vid, SC_INPUT))
        b.decorations.extend(_inst(OP_DECORATE, vid, DEC_BUILTIN, bid))
        b.decorations.extend(_inst(OP_DECORATE, vid, DEC_CONSTANT))
        b.add_name(vid, f"__builtin_{bname}")
        builtins[bname] = vid

    # Workgroup shared arrays (.shared)
    shared_vars: Dict[str, int] = {}
    for sh in mod.shared_decls:
        _, ptr_t = b.wg_array_ptr_type(sh.count)
        sv = b.fresh()
        b.globals.extend(_inst(OP_VARIABLE, ptr_t, sv, SC_WORKGROUP))
        b.add_name(sv, sh.name)
        shared_vars[sh.name] = sv

    # Function signature
    param_spv_types: List[int] = []
    param_meta: Dict[str, Tuple[int, str]] = {}
    for p in mod.params:
        pt = b.t_ptr_cw_f32 if p.is_pointer else (b.t_f32 if p.ptype == ".f32" else b.t_i32)
        param_spv_types.append(pt)

    fn_type = b.fresh()
    b.types_consts.extend(_inst(OP_TYPE_FUNCTION, fn_type, b.t_void, *param_spv_types))

    fn_id = b.fresh()
    b.add_name(fn_id, mod.entry_name)
    b.entry_points.extend(
        _inst(
            OP_ENTRY_POINT,
            EXEC_KERNEL,
            fn_id,
            *_encode_str_words(mod.entry_name),
            builtins["wid"],
            builtins["lid"],
            builtins["lsz"],
            builtins["gid"],
        )
    )

    body: List[int] = []
    body.extend(_inst(OP_FUNCTION, b.t_void, fn_id, 0, fn_type))
    for p, pt in zip(mod.params, param_spv_types):
        pid = b.fresh()
        b.add_name(pid, p.clean_name)
        body.extend(_inst(OP_FUNCTION_PARAMETER, pt, pid))
        param_meta[p.name] = (pid, "ptr" if p.is_pointer else ("float" if p.ptype == ".f32" else "i32"))
        param_meta[p.clean_name] = param_meta[p.name]

    entry_lbl = b.fresh()
    body.extend(_inst(OP_LABEL, entry_lbl))

    # Allocate Function-scope OpVariables for every declared virtual PTX register
    reg_vars: Dict[str, Tuple[int, str]] = {}
    c_i32_0 = b.c_i32(0)
    c_i64_0 = b.c_i64(0)
    c_f32_0 = b.c_f32(0.0)
    c_i64_2 = b.c_i64(2)
    c_i32_2 = b.c_i32(2)

    for reg, ctype in mod.reg_decls.items():
        if reg.startswith("p"):
            vid = b.fresh()
            body.extend(_inst(OP_VARIABLE, b.t_ptr_fn_bool, vid, SC_FUNCTION))
            reg_vars[reg] = (vid, "bool")
        elif ctype == "float":
            vid = b.fresh()
            body.extend(_inst(OP_VARIABLE, b.t_ptr_fn_f32, vid, SC_FUNCTION))
            reg_vars[reg] = (vid, "f32")
        elif ctype == "long":
            vid = b.fresh()
            body.extend(_inst(OP_VARIABLE, b.t_ptr_fn_i64, vid, SC_FUNCTION))
            reg_vars[reg] = (vid, "i64")
        else:
            vid = b.fresh()
            body.extend(_inst(OP_VARIABLE, b.t_ptr_fn_i32, vid, SC_FUNCTION))
            reg_vars[reg] = (vid, "i32")

    # Initialize variables in entry block
    for reg, (vid, kind) in reg_vars.items():
        init_c = b.c_false if kind == "bool" else (c_f32_0 if kind == "f32" else (c_i64_0 if kind == "i64" else c_i32_0))
        body.extend(_inst(OP_STORE, vid, init_c))

    # Map %rd* registers to base parameter id when bound to a global pointer
    rd_ptr_base: Dict[str, int] = {}

    def ensure_reg(name: str, kind: str) -> Tuple[int, str]:
        if name not in reg_vars:
            raise KeyError(f"Undeclared PTX register %{name} in SPIR-V emitter")
        return reg_vars[name]

    def load_f32(tok: str) -> int:
        fb = _parse_f32_literal(tok)
        if fb is not None:
            return b.c_f32_bits(fb)
        rn = _strip(tok)
        vid, _ = ensure_reg(rn, "f32")
        out = b.fresh()
        body.extend(_inst(OP_LOAD, b.t_f32, out, vid))
        return out

    def load_i32(tok: str) -> int:
        lit = _parse_int_literal(tok)
        if lit is not None:
            return b.c_i32(lit)
        rn = _strip(tok)
        if rn == "tid.x":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["lid"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 0))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        if rn == "tid.y":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["lid"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 1))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        if rn == "ntid.x":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["lsz"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 0))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        if rn == "ntid.y":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["lsz"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 1))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        if rn == "ctaid.x":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["wid"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 0))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        if rn == "ctaid.y":
            v = b.fresh(); body.extend(_inst(OP_LOAD, b.t_v3i64, v, builtins["wid"]))
            e = b.fresh(); body.extend(_inst(OP_COMPOSITE_EXTRACT, b.t_i64, e, v, 1))
            c = b.fresh(); body.extend(_inst(OP_U_CONVERT, b.t_i32, c, e))
            return c
        vid, _ = ensure_reg(rn, "i32")
        out = b.fresh()
        body.extend(_inst(OP_LOAD, b.t_i32, out, vid))
        return out

    def load_i64(tok: str) -> int:
        lit = _parse_int_literal(tok)
        if lit is not None:
            return b.c_i64(lit)
        rn = _strip(tok)
        vid, kind = ensure_reg(rn, "i64")
        out = b.fresh()
        if kind == "i32":
            body.extend(_inst(OP_LOAD, b.t_i32, out, vid))
            ext = b.fresh()
            body.extend(_inst(OP_S_CONVERT, b.t_i64, ext, out))
            return ext
        body.extend(_inst(OP_LOAD, b.t_i64, out, vid))
        return out

    def load_pred(tok: str) -> int:
        rn = _strip(tok)
        vid, _ = ensure_reg(rn, "bool")
        out = b.fresh()
        body.extend(_inst(OP_LOAD, b.t_bool, out, vid))
        return out

    def spv_ftz_f32(val_id: int) -> int:
        bits = b.fresh(); body.extend(_inst(OP_BITCAST, b.t_i32, bits, val_id))
        exp_m = b.fresh(); body.extend(_inst(OP_BITWISE_AND, b.t_i32, exp_m, bits, b.c_i32(0x7F800000)))
        is_sub = b.fresh(); body.extend(_inst(OP_I_EQUAL, b.t_bool, is_sub, exp_m, c_i32_0))
        sgn_b = b.fresh(); body.extend(_inst(OP_BITWISE_AND, b.t_i32, sgn_b, bits, b.c_i32(0x80000000)))
        zero_signed = b.fresh(); body.extend(_inst(OP_BITCAST, b.t_f32, zero_signed, sgn_b))
        out = b.fresh(); body.extend(_inst(OP_SELECT, b.t_f32, out, is_sub, zero_signed, val_id))
        return out

    def spv_round_step(s_id: int, err_id: int, rmode: int) -> int:
        if rmode == 0:
            return s_id
        # mode 1=rz: if (s > 0 && err < 0) || (s < 0 && err > 0), decrement magnitude by 1 ULP
        bits = b.fresh(); body.extend(_inst(OP_BITCAST, b.t_i32, bits, s_id))
        mag = b.fresh(); body.extend(_inst(OP_BITWISE_AND, b.t_i32, mag, bits, b.c_i32(0x7FFFFFFF)))
        nz_s = b.fresh(); body.extend(_inst(OP_I_NOT_EQUAL, b.t_bool, nz_s, mag, c_i32_0))
        pos_s = b.fresh(); body.extend(_inst(OP_F_ORD_GREATER_THAN, b.t_bool, pos_s, s_id, c_f32_0))
        neg_s = b.fresh(); body.extend(_inst(OP_F_ORD_LESS_THAN, b.t_bool, neg_s, s_id, c_f32_0))
        pos_e = b.fresh(); body.extend(_inst(OP_F_ORD_GREATER_THAN, b.t_bool, pos_e, err_id, c_f32_0))
        neg_e = b.fresh(); body.extend(_inst(OP_F_ORD_LESS_THAN, b.t_bool, neg_e, err_id, c_f32_0))

        # compute cond_dec (toward zero: mag -= 1) and cond_inc (away from zero: mag += 1)
        if rmode == 1:  # rz
            c1 = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, c1, pos_s, neg_e))
            c2 = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, c2, neg_s, pos_e))
            do_dec = b.fresh(); body.extend(_inst(OP_LOGICAL_OR, b.t_bool, do_dec, c1, c2))
            do_inc = b.c_false
        elif rmode == 2:  # rm (-inf)
            do_dec = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_dec, pos_s, neg_e))
            do_inc = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_inc, neg_s, neg_e))
        else:  # rp (+inf)
            do_inc = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_inc, pos_s, pos_e))
            do_dec = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_dec, neg_s, pos_e))

        do_dec_nz = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_dec_nz, do_dec, nz_s))
        do_inc_nz = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, do_inc_nz, do_inc, nz_s))
        dec_b = b.fresh(); body.extend(_inst(OP_I_SUB, b.t_i32, dec_b, bits, b.c_i32(1)))
        inc_b = b.fresh(); body.extend(_inst(OP_I_ADD, b.t_i32, inc_b, bits, b.c_i32(1)))
        b1 = b.fresh(); body.extend(_inst(OP_SELECT, b.t_i32, b1, do_dec_nz, dec_b, bits))
        b2 = b.fresh(); body.extend(_inst(OP_SELECT, b.t_i32, b2, do_inc_nz, inc_b, b1))
        out = b.fresh(); body.extend(_inst(OP_BITCAST, b.t_f32, out, b2))
        return out

    def emit_f32_op(op_name: str, a_tok: str, b_tok: str, c_tok: Optional[str] = None) -> int:
        rmode, ftz = _parse_rmode_and_ftz(op_name)
        a_id = load_f32(a_tok)
        b_id = load_f32(b_tok)
        if ftz:
            a_id = spv_ftz_f32(a_id)
            b_id = spv_ftz_f32(b_id)
        if c_tok is not None:  # fma / mad
            c_id = spv_ftz_f32(load_f32(c_tok)) if ftz else load_f32(c_tok)
            r = b.fresh(); body.extend(_inst(OP_EXT_INST, b.t_f32, r, ext_opencl, OPENCL_STD_FMA, a_id, b_id, c_id))
            return spv_ftz_f32(r) if ftz else r

        if op_name.startswith("sub."):
            nb = b.fresh(); body.extend(_inst(OP_F_NEGATE, b.t_f32, nb, b_id))
            b_id = nb

        if op_name.startswith("mul."):
            p = b.fresh(); body.extend(_inst(OP_F_MUL, b.t_f32, p, a_id, b_id))
            b.decorations.extend(_inst(OP_DECORATE, p, DEC_NO_CONTRACTION))
            if rmode != 0:
                neg_p = b.fresh(); body.extend(_inst(OP_F_NEGATE, b.t_f32, neg_p, p))
                err = b.fresh(); body.extend(_inst(OP_EXT_INST, b.t_f32, err, ext_opencl, OPENCL_STD_FMA, a_id, b_id, neg_p))
                p = spv_round_step(p, err, rmode)
            return spv_ftz_f32(p) if ftz else p

        # add / sub
        s = b.fresh(); body.extend(_inst(OP_F_ADD, b.t_f32, s, a_id, b_id))
        b.decorations.extend(_inst(OP_DECORATE, s, DEC_NO_CONTRACTION))
        if rmode != 0:
            v = b.fresh(); body.extend(_inst(OP_F_SUB, b.t_f32, v, s, a_id))
            b.decorations.extend(_inst(OP_DECORATE, v, DEC_NO_CONTRACTION))
            sv = b.fresh(); body.extend(_inst(OP_F_SUB, b.t_f32, sv, s, v))
            b.decorations.extend(_inst(OP_DECORATE, sv, DEC_NO_CONTRACTION))
            da = b.fresh(); body.extend(_inst(OP_F_SUB, b.t_f32, da, a_id, sv))
            b.decorations.extend(_inst(OP_DECORATE, da, DEC_NO_CONTRACTION))
            db = b.fresh(); body.extend(_inst(OP_F_SUB, b.t_f32, db, b_id, v))
            b.decorations.extend(_inst(OP_DECORATE, db, DEC_NO_CONTRACTION))
            err = b.fresh(); body.extend(_inst(OP_F_ADD, b.t_f32, err, da, db))
            s = spv_round_step(s, err, rmode)
        return spv_ftz_f32(s) if ftz else s

    def store_reg(tok: str, val_id: int) -> None:
        rn = _strip(tok)
        vid, _ = reg_vars[rn]
        body.extend(_inst(OP_STORE, vid, val_id))

    # Map every basic block label -> SPIR-V label ID
    block_labels: Dict[str, int] = {blk.label: b.fresh() for blk in mod.blocks}
    if mod.blocks:
        body.extend(_inst(OP_BRANCH, block_labels[mod.blocks[0].label]))
    else:
        body.extend(_inst(OP_RETURN))

    def emit_one_inst(inst: SSAInst, next_blk_lbl: Optional[int]) -> bool:
        """Emit a single unpredicated instruction. Returns True if block already terminated."""
        op = inst.opcode
        ops = inst.operands

        if op == "bra":
            tgt = block_labels[ops[0]]
            body.extend(_inst(OP_BRANCH, tgt))
            return True
        if op == "ret":
            body.extend(_inst(OP_RETURN))
            return True
        if op == "bar.sync":
            body.extend(
                _inst(
                    OP_CONTROL_BARRIER,
                    b.c_i32(SCOPE_WORKGROUP),
                    b.c_i32(SCOPE_WORKGROUP),
                    b.c_i32(SEM_ACQ_REL_WG),
                )
            )
            return False

        if op.startswith("ld.param."):
            dst = _strip(ops[0])
            pname = ops[1].strip("[]")
            pid, pkind = param_meta[pname]
            if pkind == "ptr":
                rd_ptr_base[dst] = pid
                store_reg(dst, c_i64_0)
            else:
                store_reg(dst, pid)
            return False

        if op.startswith("mov.f32"):
            rmode, ftz = _parse_rmode_and_ftz(op)
            v = load_f32(ops[1])
            store_reg(ops[0], spv_ftz_f32(v) if ftz else v)
            return False
        if op in ("mov.u32", "mov.s32", "mov.b32"):
            store_reg(ops[0], load_i32(ops[1]))
            return False

        if op == "add.s32":
            r = b.fresh(); body.extend(_inst(OP_I_ADD, b.t_i32, r, load_i32(ops[1]), load_i32(ops[2])))
            store_reg(ops[0], r); return False
        if op == "sub.s32":
            r = b.fresh(); body.extend(_inst(OP_I_SUB, b.t_i32, r, load_i32(ops[1]), load_i32(ops[2])))
            store_reg(ops[0], r); return False
        if op == "mul.lo.s32":
            r = b.fresh(); body.extend(_inst(OP_I_MUL, b.t_i32, r, load_i32(ops[1]), load_i32(ops[2])))
            store_reg(ops[0], r); return False
        if op == "mad.lo.s32":
            p_id = b.fresh(); body.extend(_inst(OP_I_MUL, b.t_i32, p_id, load_i32(ops[1]), load_i32(ops[2])))
            r = b.fresh(); body.extend(_inst(OP_I_ADD, b.t_i32, r, p_id, load_i32(ops[3])))
            store_reg(ops[0], r); return False
        if op in ("max.s32", "max.u32", "min.s32", "min.u32"):
            a_id, b_id = load_i32(ops[1]), load_i32(ops[2])
            cmp_op = (
                OP_S_GREATER_THAN if op == "max.s32"
                else OP_U_GREATER_THAN if op == "max.u32"
                else OP_S_LESS_THAN if op == "min.s32"
                else OP_U_LESS_THAN
            )
            cond = b.fresh(); body.extend(_inst(cmp_op, b.t_bool, cond, a_id, b_id))
            sel = b.fresh(); body.extend(_inst(OP_SELECT, b.t_i32, sel, cond, a_id, b_id))
            store_reg(ops[0], sel); return False

        if op in ("mul.wide.s32", "mul.wide.u32"):
            a_i32 = load_i32(ops[1])
            b_i32 = load_i32(ops[2])
            a64 = b.fresh()
            b64 = b.fresh()
            conv = OP_S_CONVERT if op == "mul.wide.s32" else OP_U_CONVERT
            body.extend(_inst(conv, b.t_i64, a64, a_i32))
            body.extend(_inst(conv, b.t_i64, b64, b_i32))
            prod = b.fresh(); body.extend(_inst(OP_I_MUL, b.t_i64, prod, a64, b64))
            dst = _strip(ops[0])
            rd_ptr_base.pop(dst, None)
            store_reg(dst, prod); return False

        if op in ("add.s64", "add.u64"):
            dst = _strip(ops[0])
            s1, s2 = _strip(ops[1]), _strip(ops[2])
            if s1 in rd_ptr_base:
                rd_ptr_base[dst] = rd_ptr_base[s1]
            elif s2 in rd_ptr_base:
                rd_ptr_base[dst] = rd_ptr_base[s2]
            else:
                rd_ptr_base.pop(dst, None)
            r = b.fresh(); body.extend(_inst(OP_I_ADD, b.t_i64, r, load_i64(ops[1]), load_i64(ops[2])))
            store_reg(dst, r); return False

        if op in ("ld.global.f32", "st.global.f32"):
            addr_tok = ops[1] if op == "ld.global.f32" else ops[0]
            rn = _strip(addr_tok.strip("[]"))
            base_pid = rd_ptr_base[rn]
            byte_off = load_i64(rn)
            elem_idx = b.fresh(); body.extend(_inst(OP_SHIFT_RIGHT_ARITHMETIC, b.t_i64, elem_idx, byte_off, c_i64_2))
            gptr = b.fresh(); body.extend(_inst(OP_IN_BOUNDS_PTR_ACCESS_CHAIN, b.t_ptr_cw_f32, gptr, base_pid, elem_idx))
            if op == "ld.global.f32":
                val = b.fresh(); body.extend(_inst(OP_LOAD, b.t_f32, val, gptr))
                store_reg(ops[0], val)
            else:
                body.extend(_inst(OP_STORE, gptr, load_f32(ops[1])))
            return False

        if op in ("ld.shared.f32", "st.shared.f32"):
            addr_tok = (ops[1] if op == "ld.shared.f32" else ops[0]).strip("[]")
            arr_s, off_s = [p.strip() for p in addr_tok.split("+", 1)]
            arr_var = shared_vars[arr_s]
            byte_off = load_i32(off_s)
            elem_idx = b.fresh(); body.extend(_inst(OP_SHIFT_RIGHT_ARITHMETIC, b.t_i32, elem_idx, byte_off, c_i32_2))
            sptr = b.fresh(); body.extend(_inst(OP_ACCESS_CHAIN, b.t_ptr_wg_f32, sptr, arr_var, elem_idx))
            if op == "ld.shared.f32":
                val = b.fresh(); body.extend(_inst(OP_LOAD, b.t_f32, val, sptr))
                store_reg(ops[0], val)
            else:
                body.extend(_inst(OP_STORE, sptr, load_f32(ops[1])))
            return False

        if op.startswith(("add.", "sub.", "mul.")) and op.endswith(".f32"):
            store_reg(ops[0], emit_f32_op(op, ops[1], ops[2]))
            return False
        if (op.startswith("fma.") or op.startswith("mad.rn.")) and op.endswith(".f32"):
            store_reg(ops[0], emit_f32_op(op, ops[1], ops[2], ops[3]))
            return False
        if op in ("max.f32", "min.f32"):
            a_id, b_id = load_f32(ops[1]), load_f32(ops[2])
            cmp_op = OP_F_ORD_GREATER_THAN if op == "max.f32" else OP_F_ORD_LESS_THAN
            cond = b.fresh(); body.extend(_inst(cmp_op, b.t_bool, cond, a_id, b_id))
            sel = b.fresh(); body.extend(_inst(OP_SELECT, b.t_f32, sel, cond, a_id, b_id))
            store_reg(ops[0], sel); return False

        if op.startswith("setp."):
            parts = op.split(".")
            cmp_tag, ty = parts[1], parts[2]
            if ty == "f32":
                a_id, b_id = load_f32(ops[1]), load_f32(ops[2])
                cmap = {
                    "ge": OP_F_ORD_GREATER_THAN_EQUAL, "gt": OP_F_ORD_GREATER_THAN,
                    "le": OP_F_ORD_LESS_THAN_EQUAL, "lt": OP_F_ORD_LESS_THAN,
                    "eq": OP_F_ORD_EQUAL, "ne": OP_F_ORD_NOT_EQUAL,
                }
                c_id = b.fresh(); body.extend(_inst(cmap[cmp_tag], b.t_bool, c_id, a_id, b_id))
            else:
                a_id, b_id = load_i32(ops[1]), load_i32(ops[2])
                if ty == "u32":
                    cmap = {
                        "ge": OP_U_GREATER_THAN_EQUAL, "gt": OP_U_GREATER_THAN,
                        "le": OP_U_LESS_THAN_EQUAL, "lt": OP_U_LESS_THAN,
                        "eq": OP_I_EQUAL, "ne": OP_I_NOT_EQUAL,
                    }
                else:
                    cmap = {
                        "ge": OP_S_GREATER_THAN_EQUAL, "gt": OP_S_GREATER_THAN,
                        "le": OP_S_LESS_THAN_EQUAL, "lt": OP_S_LESS_THAN,
                        "eq": OP_I_EQUAL, "ne": OP_I_NOT_EQUAL,
                    }
                c_id = b.fresh(); body.extend(_inst(cmap[cmp_tag], b.t_bool, c_id, a_id, b_id))
            store_reg(ops[0], c_id); return False

        if op == "and.pred":
            r = b.fresh(); body.extend(_inst(OP_LOGICAL_AND, b.t_bool, r, load_pred(ops[1]), load_pred(ops[2])))
            store_reg(ops[0], r); return False
        if op == "or.pred":
            r = b.fresh(); body.extend(_inst(OP_LOGICAL_OR, b.t_bool, r, load_pred(ops[1]), load_pred(ops[2])))
            store_reg(ops[0], r); return False

        raise NotImplementedError(f"Unsupported PTX opcode in SPIR-V emitter: {op} ({ops})")

    # Emit each basic block with predicated diamond support & conditional branch splits
    for b_idx, blk in enumerate(mod.blocks):
        body.extend(_inst(OP_LABEL, block_labels[blk.label]))
        next_blk_lbl = block_labels[mod.blocks[b_idx + 1].label] if b_idx + 1 < len(mod.blocks) else None
        terminated = False
        i = 0
        n = len(blk.insts)
        while i < n:
            if terminated:
                # Start an isolated dead block so SPIR-V CFG validation stays well-formed
                dead_lbl = b.fresh()
                body.extend(_inst(OP_LABEL, dead_lbl))
                terminated = False
            inst = blk.insts[i]
            if inst.predicate:
                pred = inst.predicate
                neg = pred.startswith("@!") or pred.startswith("!")
                preg = pred.lstrip("@!%")
                if inst.opcode == "bra":
                    p_val = load_pred(preg)
                    tgt = block_labels[inst.operands[0]]
                    fall_lbl = b.fresh()
                    t_lbl, f_lbl = (fall_lbl, tgt) if neg else (tgt, fall_lbl)
                    body.extend(_inst(OP_BRANCH_CONDITIONAL, p_val, t_lbl, f_lbl))
                    body.extend(_inst(OP_LABEL, fall_lbl))
                    i += 1
                    continue

                # Group consecutive instructions guarded by the exact same predicate
                j = i + 1
                while j < n and blk.insts[j].predicate == pred and blk.insts[j].opcode != "bra":
                    j += 1
                p_val = load_pred(preg)
                then_lbl = b.fresh()
                cont_lbl = b.fresh()
                if neg:
                    body.extend(_inst(OP_BRANCH_CONDITIONAL, p_val, cont_lbl, then_lbl))
                else:
                    body.extend(_inst(OP_BRANCH_CONDITIONAL, p_val, then_lbl, cont_lbl))
                body.extend(_inst(OP_LABEL, then_lbl))
                then_term = False
                for k in range(i, j):
                    then_term = emit_one_inst(blk.insts[k], next_blk_lbl)
                if not then_term:
                    body.extend(_inst(OP_BRANCH, cont_lbl))
                body.extend(_inst(OP_LABEL, cont_lbl))
                i = j
            else:
                terminated = emit_one_inst(inst, next_blk_lbl)
                i += 1

        if not terminated:
            if next_blk_lbl is not None:
                body.extend(_inst(OP_BRANCH, next_blk_lbl))
            else:
                body.extend(_inst(OP_RETURN))

    body.extend(_inst(OP_FUNCTION_END))
    b.functions.extend(body)
    return b.finalize_bytes()


def build_spirv_program_via_opencl_il(cl_ctx: object, spv_bytes: bytes, strict_ieee: bool = False) -> object:
    """Create & build an OpenCL cl_program directly from SPIR-V IL bytes via OpenCL.dll."""
    import pyopencl as cl  # type: ignore

    build_opts = "-cl-opt-disable" if strict_ieee else ""

    # Prefer pyopencl native helper if available, else bind OpenCL C API clCreateProgramWithIL
    if hasattr(cl, "create_program_with_il"):
        prg = cl.create_program_with_il(cl_ctx, spv_bytes)
        return prg.build(options=build_opts)

    sys_name = platform.system()
    lib_name = "OpenCL.dll" if sys_name == "Windows" else ("libOpenCL.so.1" if sys_name == "Linux" else "OpenCL")
    ocl = ctypes.CDLL(lib_name)
    ocl.clCreateProgramWithIL.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_int32),
    ]
    ocl.clCreateProgramWithIL.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(spv_bytes)
    err = ctypes.c_int32(0)
    prg_ptr = ocl.clCreateProgramWithIL(
        ctypes.c_void_p(int(cl_ctx.int_ptr)),
        buf,
        ctypes.c_size_t(len(spv_bytes)),
        ctypes.byref(err),
    )
    if err.value != 0 or not prg_ptr:
        raise RuntimeError(f"clCreateProgramWithIL failed with error code {err.value}")

    prg = cl.Program.from_int_ptr(prg_ptr, retain=False)
    return prg.build(options=build_opts)

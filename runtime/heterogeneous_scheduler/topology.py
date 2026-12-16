"""
runtime/heterogeneous_scheduler/topology.py
===========================================
Live hybrid Intel Alder/Raptor Lake core topology probe (P-Cores vs E-Cores),
OS thread affinity pinning, and Windows 11 EcoQoS unlocker.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import os
import sys
from typing import Dict, List, Optional
import psutil


@dataclass
class HybridTopology:
    p_core_threads: List[int] = field(default_factory=list)
    e_core_threads: List[int] = field(default_factory=list)
    p_core_mask: int = 0
    e_core_mask: int = 0
    all_cores_mask: int = 0
    physical_cores: int = 0
    logical_threads: int = 0
    is_hybrid: bool = False


class _GROUP_AFFINITY(ctypes.Structure):
    _fields_ = [
        ("Mask", ctypes.c_size_t),
        ("Group", ctypes.c_ushort),
        ("Reserved", ctypes.c_ushort * 3),
    ]


class _PROCESSOR_RELATIONSHIP(ctypes.Structure):
    _fields_ = [
        ("Flags", ctypes.c_ubyte),
        ("EfficiencyClass", ctypes.c_ubyte),
        ("Reserved", ctypes.c_ubyte * 20),
        ("GroupCount", ctypes.c_ushort),
        ("GroupMask", _GROUP_AFFINITY * 1),
    ]


class _SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX_HEADER(ctypes.Structure):
    _fields_ = [
        ("Relationship", ctypes.c_uint32),
        ("Size", ctypes.c_uint32),
    ]


class _PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_ulong),
        ("ControlMask", ctypes.c_ulong),
        ("StateMask", ctypes.c_ulong),
    ]


class HybridTopologyManager:
    """Queries physical P-core / E-core bitmasks and binds worker threads to silicon tiers."""

    def __init__(self) -> None:
        self.topology = self.detect_topology()

    @staticmethod
    def detect_topology() -> HybridTopology:
        logical = psutil.cpu_count(logical=True) or (os.cpu_count() or 4)
        physical = psutil.cpu_count(logical=False) or logical
        all_mask = (1 << min(logical, 64)) - 1

        if sys.platform != "win32":
            p_list = list(range(logical))
            return HybridTopology(
                p_core_threads=p_list,
                e_core_threads=[],
                p_core_mask=all_mask,
                e_core_mask=0,
                all_cores_mask=all_mask,
                physical_cores=physical,
                logical_threads=logical,
                is_hybrid=False,
            )

        try:
            k32 = ctypes.windll.kernel32
            RelationProcessorCore = 0
            ret_len = ctypes.c_uint32(0)
            k32.GetLogicalProcessorInformationEx(RelationProcessorCore, None, ctypes.byref(ret_len))
            if ret_len.value == 0:
                raise RuntimeError("Empty processor info length")

            buf = (ctypes.c_ubyte * ret_len.value)()
            ok = k32.GetLogicalProcessorInformationEx(
                RelationProcessorCore, ctypes.byref(buf), ctypes.byref(ret_len)
            )
            if not ok:
                raise RuntimeError("GetLogicalProcessorInformationEx failed")

            raw_bytes = bytes(buf)
            entries: List[tuple[int, int]] = []  # (eff_class, mask)
            off = 0
            while off + 8 <= len(raw_bytes):
                hdr = _SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX_HEADER.from_buffer_copy(
                    raw_bytes, off
                )
                if hdr.Size == 0 or off + hdr.Size > len(raw_bytes):
                    break
                if hdr.Relationship == RelationProcessorCore and off + ctypes.sizeof(_PROCESSOR_RELATIONSHIP) + 8 <= len(raw_bytes):
                    rel = _PROCESSOR_RELATIONSHIP.from_buffer_copy(raw_bytes, off + 8)
                    mask = int(rel.GroupMask[0].Mask)
                    eff = int(rel.EfficiencyClass)
                    entries.append((eff, mask))
                off += hdr.Size

            if entries:
                max_eff = max(eff for eff, _ in entries)
                min_eff = min(eff for eff, _ in entries)
                p_mask = 0
                e_mask = 0
                for eff, m in entries:
                    if max_eff > min_eff and eff == min_eff:
                        e_mask |= m
                    else:
                        p_mask |= m
                p_list = [i for i in range(64) if (p_mask >> i) & 1]
                e_list = [i for i in range(64) if (e_mask >> i) & 1]
                return HybridTopology(
                    p_core_threads=p_list,
                    e_core_threads=e_list,
                    p_core_mask=p_mask,
                    e_core_mask=e_mask,
                    all_cores_mask=p_mask | e_mask,
                    physical_cores=physical,
                    logical_threads=logical,
                    is_hybrid=bool(e_list),
                )
        except Exception:
            pass

        return HybridTopology(
            p_core_threads=list(range(logical)),
            e_core_threads=[],
            p_core_mask=all_mask,
            e_core_mask=0,
            all_cores_mask=all_mask,
            physical_cores=physical,
            logical_threads=logical,
            is_hybrid=False,
        )

    def get_mask(self, tier: str) -> int:
        if tier == "P_CORE" and self.topology.p_core_mask:
            return self.topology.p_core_mask
        if tier == "E_CORE" and self.topology.e_core_mask:
            return self.topology.e_core_mask
        return self.topology.all_cores_mask

    def pin_current_thread(self, tier: str = "P_CORE") -> bool:
        """Bind calling OS thread exclusively to P-cores or E-cores."""
        mask = self.get_mask(tier)
        if mask == 0:
            return False
        if sys.platform == "win32":
            try:
                k32 = ctypes.windll.kernel32
                k32.GetCurrentThread.restype = ctypes.c_void_p
                k32.SetThreadAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
                k32.SetThreadAffinityMask.restype = ctypes.c_size_t
                prev = k32.SetThreadAffinityMask(k32.GetCurrentThread(), ctypes.c_size_t(mask))
                return prev != 0
            except Exception:
                return False
        elif hasattr(os, "sched_setaffinity"):
            try:
                cpus = {i for i in range(64) if (mask >> i) & 1}
                os.sched_setaffinity(0, cpus)
                return True
            except Exception:
                return False
        return False

    @staticmethod
    def disable_ecoqos_throttling() -> Dict[str, bool]:
        """Disable Windows 11 background EcoQoS downclocking and enable 1ms kernel timer."""
        res = {"ecoqos_disabled": False, "timer_1ms": False}
        if sys.platform != "win32":
            res["ecoqos_disabled"] = True
            res["timer_1ms"] = True
            return res
        try:
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            proc = k32.GetCurrentProcess()
            state = _PROCESS_POWER_THROTTLING_STATE(Version=1, ControlMask=0x5, StateMask=0x0)
            k32.SetProcessInformation.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_ulong,
            ]
            k32.SetProcessInformation.restype = ctypes.c_int
            ok = k32.SetProcessInformation(proc, 4, ctypes.byref(state), ctypes.sizeof(state))
            res["ecoqos_disabled"] = bool(ok != 0)
            winmm = ctypes.windll.winmm
            winmm.timeBeginPeriod.argtypes = [ctypes.c_uint]
            winmm.timeBeginPeriod.restype = ctypes.c_uint
            res["timer_1ms"] = bool(winmm.timeBeginPeriod(1) == 0)
        except Exception:
            pass
        return res

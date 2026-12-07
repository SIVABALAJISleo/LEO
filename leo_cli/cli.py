from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run_py(script_rel: str, extra_args: list[str] | None = None) -> int:
    cmd = [sys.executable, str(ROOT / script_rel)]
    if extra_args:
        cmd.extend(extra_args)
    env = dict(os.environ)
    env.setdefault("LEO_OFFLINE", "1")
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(cmd, env=env, cwd=str(ROOT))
    return proc.returncode


def _load_libleo():
    lib_name = "libleo.dll" if platform.system() == "Windows" else "libleo.so"
    lib_path = ROOT / "build" / lib_name
    if not lib_path.exists():
        return None, str(lib_path)
    try:
        lib = ctypes.CDLL(str(lib_path))
        lib.leo_abi_version.restype = ctypes.c_int32
        lib.leo_isa_flags.restype = ctypes.c_uint32
        return lib, str(lib_path)
    except Exception:
        return None, str(lib_path)


def cmd_info(_args: argparse.Namespace) -> int:
    from vgpu.level_zero_probe import probe_level_zero_and_subgroups

    probe = probe_level_zero_and_subgroups()
    lib, lib_path = _load_libleo()
    abi_ver = int(lib.leo_abi_version()) if lib else None
    isa_flags = int(lib.leo_isa_flags()) if lib else 0
    info = {
        "project": "Project LEO (Raptor 3)",
        "platform": platform.platform(),
        "processor": platform.processor(),
        "libleo_path": lib_path,
        "libleo_abi_version": abi_ver,
        "libleo_isa_flags": {
            "avx2": bool(isa_flags & 1),
            "fma": bool(isa_flags & 2),
            "f16c": bool(isa_flags & 4),
            "popcnt": bool(isa_flags & 8),
        },
        "vgpu_probe": probe.to_dict(),
    }
    print(json.dumps(info, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    if args.engine == "zerobit":
        return _run_py("zerobit/stage4_real_model_e2e.py")
    exe = ROOT / "leo-in-c" / ("leo.exe" if platform.system() == "Windows" else "leo")
    if exe.exists():
        cmd = [str(exe), "--ram", args.ram, "--spec", str(args.spec)]
        return subprocess.run(cmd, cwd=str(ROOT)).returncode
    return _run_py("leo-in-c/verify_leo_in_c.py")


def cmd_lift(_args: argparse.Namespace) -> int:
    return _run_py("ptx_lifter/lifter.py")


def cmd_transcode(args: argparse.Namespace) -> int:
    return _run_py("media_qsv/qsv_pipeline.py", ["--frames", str(args.frames)])


def cmd_render(_args: argparse.Namespace) -> int:
    return _run_py("render_embree/raytrace_pipeline.py")


def cmd_prove(_args: argparse.Namespace) -> int:
    rc1 = _run_py("formal_proofs/verify_invariants.py")
    if rc1 != 0:
        return rc1
    return _run_py("zerobit/run_leo_full_proof.py")


def cmd_bench(args: argparse.Namespace) -> int:
    extra = ["--report-metric", args.report_metric] if args.report_metric else []
    return _run_py("bench/run_all_layers.py", extra)


def cmd_audit(_args: argparse.Namespace) -> int:
    rc1 = _run_py("scripts/audit_claims.py")
    if rc1 != 0:
        return rc1
    return _run_py("zerobit/run_leo_full_proof.py", ["--verify-seal"])


def cmd_verify_all(_args: argparse.Namespace) -> int:
    steps = [
        ("vgpu", "vgpu/semantic_vgpu.py", []),
        ("formal_proofs", "formal_proofs/verify_invariants.py", []),
        ("reservoir", "reservoir/reservoir_scheduler.py", []),
        ("leo-in-c", "leo-in-c/verify_leo_in_c.py", []),
        ("ptx_lifter", "ptx_lifter/lifter.py", []),
        ("render_embree", "render_embree/raytrace_pipeline.py", []),
        ("bench", "bench/run_all_layers.py", []),
        ("zerobit_seal", "zerobit/run_leo_full_proof.py", []),
        ("audit_claims", "scripts/audit_claims.py", []),
    ]
    for name, script, extra in steps:
        print(f"[verify-all] running {name} ({script})...", flush=True)
        rc = _run_py(script, extra)
        if rc != 0:
            print(f"[verify-all] FAILED at {name} (rc={rc})", file=sys.stderr)
            return rc
    print("[verify-all] ALL GATES PASSED (0 failures)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="leo", description="Project LEO Unified CLI (Raptor 3)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("info", help="Print live probed CPU/iGPU/QSV/Level-Zero/libleo.dll info").set_defaults(func=cmd_info)

    p_run = sub.add_parser("run", help="Run leo-in-c or zerobit BitNet-b1.58")
    p_run.add_argument("--engine", choices=["leo-in-c", "zerobit"], default="leo-in-c")
    p_run.add_argument("--ram", default="full")
    p_run.add_argument("--spec", type=int, default=1)
    p_run.set_defaults(func=cmd_run)

    sub.add_parser("lift", help="Run ptx_lifter PTX 8.4 -> AVX2/OpenCL/SPIR-V").set_defaults(func=cmd_lift)

    p_tr = sub.add_parser("transcode", help="Run media_qsv 4K hardware transcoder")
    p_tr.add_argument("--frames", type=int, default=120)
    p_tr.set_defaults(func=cmd_transcode)

    sub.add_parser("render", help="Run render_embree AVX2 SAH-BVH + A-Trous + cage").set_defaults(func=cmd_render)
    sub.add_parser("prove", help="Run Z3 SMT formal_proofs + zerobit 14/14 SHA-256 seal").set_defaults(func=cmd_prove)

    p_bench = sub.add_parser("bench", help="Run bench/run_all_layers.py")
    p_bench.add_argument("--report-metric", choices=["latency", "energy", "cost", "tokens_per_sec"], default=None)
    p_bench.set_defaults(func=cmd_bench)

    sub.add_parser("audit", help="Run audit_claims.py + verify 14/14 SHA-256 seal").set_defaults(func=cmd_audit)
    sub.add_parser("verify-all", help="Run full end-to-end verification gate").set_defaults(func=cmd_verify_all)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

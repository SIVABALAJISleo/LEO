"""kernelsynth/cache.py: Persistent ~/.cache/kernelsynth/{arch}/{op_hash} + manifest and generated/ review dir."""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
GENERATED_DIR = Path(__file__).resolve().parent / "generated"


class KernelCache:
    def __init__(self, cache_root: Optional[Path] = None):
        self.cache_root = cache_root or (Path.home() / ".cache" / "kernelsynth")
        self.lib_ext = ".dll" if platform.system() == "Windows" else ".so"

    def entry_dir(self, arch_tag: str, op_hash: str) -> Path:
        d = self.cache_root / arch_tag / op_hash
        d.mkdir(parents=True, exist_ok=True)
        return d

    def lookup(self, arch_tag: str, op_hash: str) -> Optional[Dict[str, Any]]:
        manifest = self.entry_dir(arch_tag, op_hash) / "manifest.json"
        if not manifest.exists():
            return None
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            bin_path = Path(data.get("binary_path", ""))
            if bin_path.exists():
                if data.get("evolutionary_lineage"):
                    self._sync_arch_manifest(arch_tag, data, manifest)
                return data
        except Exception:
            return None
        return None

    def _sync_arch_manifest(self, arch_tag: str, meta: Dict[str, Any], op_manifest_path: Path) -> None:
        arch_dir = self.cache_root / arch_tag
        arch_dir.mkdir(parents=True, exist_ok=True)
        arch_manifest = arch_dir / "manifest.json"
        try:
            arch_data = json.loads(arch_manifest.read_text(encoding="utf-8")) if arch_manifest.exists() else {}
        except Exception:
            arch_data = {}
        if not isinstance(arch_data, dict):
            arch_data = {}
        ops_idx = arch_data.setdefault("ops", {})
        op_name = meta.get("op_name", "")
        lineage_list = list(meta.get("evolutionary_lineage", []))
        lineage_edges = [
            f"{step.get('parent_schedule_id', 'root')}->{step.get('schedule_id', '')}"
            for step in lineage_list
            if step.get("schedule_id")
        ]
        if op_name:
            ops_idx[op_name] = {
                "op_hash": meta.get("op_hash"),
                "schedule_id": meta.get("schedule_id"),
                "tile_size": meta.get("tile_size", 256),
                "speedup": meta.get("speedup"),
                "p95_ms": meta.get("p95_ms", 0.0),
                "generations": meta.get("generations", 1),
                "lineage_edges": lineage_edges,
                "evolutionary_lineage": lineage_list,
                "manifest_path": str(op_manifest_path),
            }
        arch_data["schema"] = "kernelsynth_v3"
        arch_data["arch_tag"] = arch_tag
        arch_manifest.write_text(json.dumps(arch_data, indent=2), encoding="utf-8")

    def store(
        self,
        *,
        arch_tag: str,
        op_name: str,
        op_hash: str,
        schedule_id: str,
        c_source: str,
        built_lib_path: Path,
        speedup: float,
        generations: int = 1,
        p95_ms: float = 0.0,
        tile_size: int = 256,
        lineage: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        ed = self.entry_dir(arch_tag, op_hash)
        dst_c = ed / f"{op_name}.c"
        src_tag = hashlib.sha256(c_source.encode("utf-8")).hexdigest()[:8]
        dst_lib = ed / f"{op_name}_{schedule_id}_{src_tag}{self.lib_ext}"
        dst_c.write_text(c_source, encoding="utf-8")
        if built_lib_path.resolve() != dst_lib.resolve():
            try:
                if not dst_lib.exists():
                    shutil.copy2(built_lib_path, dst_lib)
            except PermissionError:
                pass  # Same hash+source DLL already mapped in-process on Windows

        # Also copy winning .c source cleanly to kernelsynth/generated/ for human audit
        GENERATED_DIR.mkdir(parents=True, exist_ok=True)
        review_c = GENERATED_DIR / f"{op_name}.c"
        review_c.write_text(c_source, encoding="utf-8")

        lineage_edges = [
            f"{step.get('parent_schedule_id', 'root')}->{step.get('schedule_id', '')}"
            for step in (lineage or [])
            if step.get("schedule_id")
        ]
        meta = {
            "schema": "kernelsynth_v3",
            "op_name": op_name,
            "op_hash": op_hash,
            "arch_tag": arch_tag,
            "schedule_id": schedule_id,
            "tile_size": int(tile_size),
            "speedup": round(float(speedup), 3),
            "p95_ms": round(float(p95_ms), 4),
            "generations": int(generations),
            "lineage_edges": lineage_edges,
            "evolutionary_lineage": lineage or [],
            "source_path": str(dst_c),
            "review_source_path": str(review_c),
            "binary_path": str(dst_lib),
        }
        op_manifest = ed / "manifest.json"
        op_manifest.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        self._sync_arch_manifest(arch_tag, meta, op_manifest)
        return meta

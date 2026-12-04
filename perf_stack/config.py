"""
perf_stack/config.py
====================
Strict schema loader for perf.yaml with zero-dependency offline YAML parser fallback.
Ensures every optimization is gated, reversible, and offline-first (allow_remote=False).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PERF_YAML = REPO_ROOT / "perf.yaml"


class ConfigValidationError(ValueError):
    """Raised when perf.yaml is malformed or violates hard constraints."""


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        if "." not in val and "e" not in low:
            return int(val)
        return float(val)
    except ValueError:
        return val


def _minimal_yaml_load(text: str) -> Dict[str, Any]:
    """Minimal indentation-based YAML subset parser for zero-dep fallback."""
    root: Dict[str, Any] = {}
    stack: List[tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        idx += 1
        stripped = raw.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        content = stripped.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()

        parent = stack[-1][1]
        if content.startswith("- "):
            item = _parse_scalar(content[2:])
            if isinstance(parent, list):
                parent.append(item)
            continue

        if ":" not in content:
            continue
        key, rest = content.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if rest == "":
            # Peek ahead to determine list vs dict
            container: Any = {}
            look = idx
            while look < len(lines):
                nxt = lines[look].split("#", 1)[0].strip()
                if nxt:
                    if nxt.startswith("- "):
                        container = []
                    break
                look += 1
            if isinstance(parent, dict):
                parent[key] = container
                stack.append((indent, container))
        else:
            if isinstance(parent, dict):
                parent[key] = _parse_scalar(rest)
    return root


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass(frozen=True)
class PerfConfig:
    path: Path
    raw: Dict[str, Any]

    @property
    def offline(self) -> Dict[str, Any]:
        return self.raw["offline"]

    @property
    def target_hardware(self) -> Dict[str, Any]:
        return self.raw["target_hardware"]

    @property
    def budgets(self) -> Dict[str, Any]:
        return self.raw["budgets"]

    @property
    def layers(self) -> Dict[str, Any]:
        return self.raw["layers"]

    @property
    def pillars(self) -> Dict[str, Any]:
        return self.raw["pillars"]

    def is_layer_enabled(self, layer_key: str) -> bool:
        return bool(self.layers.get(layer_key, {}).get("enabled", True))

    def is_pillar_enabled(self, pillar_key: str) -> bool:
        return bool(self.pillars.get(pillar_key, {}).get("enabled", True))

    def enforce_offline_env(self) -> None:
        if self.offline.get("leo_offline", True):
            os.environ["LEO_OFFLINE"] = "1"
        if self.offline.get("transformers_offline", True):
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
        if self.offline.get("hf_datasets_offline", True):
            os.environ["HF_DATASETS_OFFLINE"] = "1"


def _validate_schema(data: Dict[str, Any]) -> None:
    required_top = ("schema_version", "offline", "target_hardware", "budgets", "layers", "pillars")
    for key in required_top:
        if key not in data or not isinstance(data[key], dict) and key != "schema_version":
            raise ConfigValidationError(f"perf.yaml missing or invalid section '{key}'")

    if data["offline"].get("allow_remote", False) is not False:
        raise ConfigValidationError("perf.yaml hard constraint: offline.allow_remote must default to false")

    orch = data["layers"].get("layer6_orchestration", {})
    if orch.get("allow_remote", False) is not False:
        raise ConfigValidationError("perf.yaml hard constraint: layer6_orchestration.allow_remote must default to false")

    budgets = data["budgets"]
    if float(budgets.get("max_working_set_gb", 0)) <= 0 or float(budgets.get("max_working_set_gb", 99)) > 5.5:
        raise ConfigValidationError("perf.yaml hard constraint: max_working_set_gb must be in (0, 5.5]")
    if float(budgets.get("min_speedup_gate", 0)) < 1.10:
        raise ConfigValidationError("perf.yaml hard constraint: min_speedup_gate must be >= 1.10")
    if int(budgets.get("leo_in_c_max_binary_kb", 999)) > 200:
        raise ConfigValidationError("perf.yaml hard constraint: leo_in_c_max_binary_kb must be <= 200")


def load_config(path: Optional[Path] = None, overrides: Optional[Dict[str, Any]] = None) -> PerfConfig:
    cfg_path = Path(path) if path is not None else DEFAULT_PERF_YAML
    if not cfg_path.exists():
        raise FileNotFoundError(f"Missing perf.yaml configuration file at {cfg_path}")

    text = cfg_path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
    except Exception:
        loaded = _minimal_yaml_load(text)

    if not isinstance(loaded, dict):
        raise ConfigValidationError(f"Invalid YAML root in {cfg_path}")

    if overrides:
        loaded = _deep_merge(loaded, overrides)

    _validate_schema(loaded)
    cfg = PerfConfig(path=cfg_path, raw=loaded)
    cfg.enforce_offline_env()
    return cfg


_CACHED_CONFIG: Optional[PerfConfig] = None


def get_config(reload: bool = False) -> PerfConfig:
    global _CACHED_CONFIG
    if _CACHED_CONFIG is None or reload:
        _CACHED_CONFIG = load_config()
    return _CACHED_CONFIG

"""
bench/metrics.py
================
Layer 1: Canonical TaskMetrics dataclass, benchmark registry I/O,
--report-metric {latency,energy,cost,tokens_per_sec} CLI, and Claimed-vs-Measured
dashboard generator.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = REPO_ROOT / "reports"
REGISTRY_PATH = REPORTS_DIR / "benchmark_registry.json"
DASHBOARD_PATH = REPORTS_DIR / "dashboard.md"


@dataclass
class TaskMetrics:
    bench_id: str
    workload_id: str
    latency_ms: float
    p95_ms: float
    tokens_per_sec: float
    joules_per_task: float
    bytes_moved: int
    cost_per_task: float
    energy_source: str
    peak_ram_mb: float
    layer: str
    speedup_vs_baseline: float
    accuracy_status: str
    status: str = "PASS"
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def load_registry(path: Path = REGISTRY_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"benchmarks": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_registry(metrics_list: List[TaskMetrics], path: Path = REGISTRY_PATH, extra: Dict[str, Any] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: Dict[str, Any] = {
        "benchmarks": [m.to_dict() for m in metrics_list],
        "count": len(metrics_list),
        "all_passed": all(m.status == "PASS" for m in metrics_list),
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def generate_dashboard_md(
    metrics_list: List[TaskMetrics],
    metric_focus: str = "latency",
    out_path: Path = DASHBOARD_PATH,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Project LEO Measured Performance Dashboard",
        "",
        f"Active focus metric: `{metric_focus}` (all figures backed by `BENCH_*` IDs in `reports/benchmark_registry.json`).",
        "",
        "## Claimed vs. Measured & Boundary Ledger",
        "",
        "| Bench ID | Layer | Workload | Focus Value | Speedup | Peak RAM (MB) | Energy (J, Source) | Accuracy | Status |",
        "|---|---|---|---|---:|---:|---|---|---|",
    ]
    for m in metrics_list:
        if metric_focus == "latency":
            focus_val = f"{m.latency_ms:.3f} ms (p95 {m.p95_ms:.3f} ms)"
        elif metric_focus == "energy":
            focus_val = f"{m.joules_per_task:.5f} J ({m.energy_source})"
        elif metric_focus == "cost":
            focus_val = f"\\${m.cost_per_task:.8f}"
        else:
            focus_val = f"{m.tokens_per_sec:.2f} tok/s"
        lines.append(
            f"| `{m.bench_id}` | {m.layer} | {m.workload_id} | {focus_val} | "
            f"{m.speedup_vs_baseline:.2f}x | {m.peak_ram_mb:.1f} | "
            f"{m.joules_per_task:.5f} J ({m.energy_source}) | {m.accuracy_status} | {m.status} |"
        )
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report TaskMetrics from reports/benchmark_registry.json")
    parser.add_argument(
        "--report-metric",
        choices=["latency", "energy", "cost", "tokens_per_sec"],
        default="latency",
        help="Metric column to highlight and render in reports/dashboard.md",
    )
    parser.add_argument("--registry", default=str(REGISTRY_PATH))
    args = parser.parse_args(argv)

    reg = load_registry(Path(args.registry))
    entries = [TaskMetrics(**row) for row in reg.get("benchmarks", [])]
    if not entries:
        print("No benchmark entries registered yet. Run python bench/run_all_layers.py first.", file=sys.stderr)
        return 1

    dash = generate_dashboard_md(entries, metric_focus=args.report_metric)
    print(f"=== LEO TaskMetrics Report (metric={args.report_metric}) ===")
    for m in entries:
        val = (
            f"{m.latency_ms:.3f}ms" if args.report_metric == "latency"
            else f"{m.joules_per_task:.5f}J ({m.energy_source})" if args.report_metric == "energy"
            else f"${m.cost_per_task:.8f}" if args.report_metric == "cost"
            else f"{m.tokens_per_sec:.2f} tok/s"
        )
        print(f"  [{m.bench_id}] {m.layer:<16} {m.workload_id:<36} {val:<24} speedup={m.speedup_vs_baseline:.2f}x status={m.status}")
    print(f"Dashboard updated: {dash}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

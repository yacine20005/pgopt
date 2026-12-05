"""Matplotlib chart generation for pgopt Before/After benchmarks."""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np

from pgopt.models import BenchmarkResult

_BEFORE_COLOR = "#64748b"
_AFTER_COLOR = "#0f766e"
_ACCENT_COLOR = "#1d4ed8"


def _labels(results: list[BenchmarkResult]) -> list[str]:
    return [f"{r.scenario_id or 'Q'}: {r.title[:28]}" for r in results]


def generate_benchmark_charts(results: list[BenchmarkResult], output_dir: Path) -> list[Path]:
    """Render latency, buffer I/O, and speedup charts to PNG files in output_dir."""
    if not results:
        return []

    output_dir.mkdir(parents=True, exist_ok=True)
    labels = _labels(results)
    y = np.arange(len(results))
    height = 0.36
    fig_h = max(4.5, 0.55 * len(results) + 1.5)

    # 1. Median Execution Latency (ms, log scale)
    fig, ax = plt.subplots(figsize=(11, fig_h))
    before_ms = [max(r.before.median_ms, 0.01) for r in results]
    after_ms = [max(r.after.median_ms, 0.01) for r in results]

    ax.barh(y + height / 2, before_ms, height, label="Before", color=_BEFORE_COLOR)
    ax.barh(y - height / 2, after_ms, height, label="After", color=_AFTER_COLOR)
    ax.set_xscale("log")
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.set_xlabel("Median Execution Time (ms, log scale)")
    ax.set_title("Query Execution Latency: Before vs After Optimization")
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    ax.legend(loc="lower right")
    for i, (b, a, r) in enumerate(zip(before_ms, after_ms, results, strict=True)):
        ax.text(max(b, a) * 1.12, i, f"{b:.2f} -> {a:.2f} ms ({r.speedup:.1f}x)", va="center", fontsize=8)
    ax.set_xlim(right=max(before_ms + after_ms) * 8.0)
    fig.tight_layout()
    latency_path = output_dir / "benchmark_latency.png"
    fig.savefig(latency_path, dpi=150)
    plt.close(fig)

    # 2. Shared Buffer Blocks Read + Hit (log scale)
    fig, ax = plt.subplots(figsize=(11, fig_h))
    buf_before = [max(r.buffers_before, 1) for r in results]
    buf_after = [max(r.buffers_after, 1) for r in results]

    ax.barh(y + height / 2, buf_before, height, label="Before", color=_BEFORE_COLOR)
    ax.barh(y - height / 2, buf_after, height, label="After", color=_AFTER_COLOR)
    ax.set_xscale("log")
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.set_xlabel("Shared Buffers Accessed (blocks, log scale)")
    ax.set_title("Buffer I/O Footprint: Before vs After Optimization")
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    ax.legend(loc="lower right")
    for i, (b, a) in enumerate(zip(buf_before, buf_after, strict=True)):
        ax.text(max(b, a) * 1.12, i, f"{b:,} -> {a:,}", va="center", fontsize=8)
    ax.set_xlim(right=max(buf_before + buf_after) * 6.0)
    fig.tight_layout()
    buffers_path = output_dir / "benchmark_buffers.png"
    fig.savefig(buffers_path, dpi=150)
    plt.close(fig)

    # 3. Speedup Factor
    fig, ax = plt.subplots(figsize=(10, fig_h))
    speedups = [max(r.speedup, 0.1) for r in results]
    colors = [_AFTER_COLOR if s >= 1.5 else _BEFORE_COLOR for s in speedups]
    ax.barh(y, speedups, height=0.55, color=colors)
    ax.axvline(1.0, color=_ACCENT_COLOR, linestyle=":", linewidth=1.2, label="1.0x baseline")
    ax.set_xscale("log")
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.set_xlabel("Speedup Factor (x, log scale)")
    ax.set_title("Observed Execution Speedup by Scenario")
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    for i, s in enumerate(speedups):
        ax.text(s * 1.10, i, f"{s:.2f}x", va="center", fontsize=8)
    ax.set_xlim(right=max(speedups) * 3.0)
    fig.tight_layout()
    speedup_path = output_dir / "benchmark_speedup.png"
    fig.savefig(speedup_path, dpi=150)
    plt.close(fig)

    return [latency_path, buffers_path, speedup_path]

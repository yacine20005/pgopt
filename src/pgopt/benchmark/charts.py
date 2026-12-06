"""Matplotlib chart generation for pgopt Before/After benchmarks."""

from __future__ import annotations

import textwrap
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt

from pgopt.models import BenchmarkResult

_BEFORE_COLOR = "#64748b"
_AFTER_COLOR = "#0f766e"
_ACCENT_COLOR = "#1d4ed8"


def _labels(results: list[BenchmarkResult]) -> list[str]:
    return [
        f"{r.scenario_id or 'Q'}: {textwrap.shorten(r.title, width=38, placeholder='…')}"
        for r in results
    ]


def _save_grouped_bar_chart(
    output_path: Path,
    labels: list[str],
    before_vals: list[float],
    after_vals: list[float],
    value_labels: list[str],
    *,
    xlabel: str,
    title: str,
    xlim_mult: float,
) -> Path:
    y = list(range(len(labels)))
    height = 0.36
    fig_h = max(4.5, 0.55 * len(labels) + 1.5)
    fig, ax = plt.subplots(figsize=(12.5, fig_h))
    ax.barh([i + height / 2 for i in y], before_vals, height, label="Before", color=_BEFORE_COLOR)
    ax.barh([i - height / 2 for i in y], after_vals, height, label="After", color=_AFTER_COLOR)
    ax.set_xscale("log")
    ax.set_yticks(y, labels)
    ax.invert_yaxis()
    ax.set_xlabel(xlabel)
    ax.set_title(title)
    ax.grid(axis="x", linestyle="--", alpha=0.35)
    ax.legend(loc="lower right")
    for i, (b, a, text) in enumerate(zip(before_vals, after_vals, value_labels, strict=True)):
        ax.text(max(b, a) * 1.12, i, text, va="center", fontsize=8)
    ax.set_xlim(right=max(before_vals + after_vals) * xlim_mult)
    fig.tight_layout()
    fig.savefig(output_path, dpi=150)
    plt.close(fig)
    return output_path


def generate_benchmark_charts(results: list[BenchmarkResult], output_dir: Path) -> list[Path]:
    """Render latency, buffer I/O, and speedup charts to PNG files in output_dir."""
    if not results:
        return []

    output_dir.mkdir(parents=True, exist_ok=True)
    labels = _labels(results)
    y = list(range(len(results)))
    fig_h = max(4.5, 0.55 * len(results) + 1.5)

    before_ms = [max(r.before.median_ms, 0.01) for r in results]
    after_ms = [max(r.after.median_ms, 0.01) for r in results]
    latency_path = _save_grouped_bar_chart(
        output_dir / "benchmark_latency.png",
        labels,
        before_ms,
        after_ms,
        [f"{b:.2f} -> {a:.2f} ms ({r.speedup:.1f}x)" for b, a, r in zip(before_ms, after_ms, results, strict=True)],
        xlabel="Median Execution Time (ms, log scale)",
        title="Query Execution Latency: Before vs After Optimization",
        xlim_mult=18.0,
    )

    buf_before = [float(max(r.buffers_before, 1)) for r in results]
    buf_after = [float(max(r.buffers_after, 1)) for r in results]
    buffers_path = _save_grouped_bar_chart(
        output_dir / "benchmark_buffers.png",
        labels,
        buf_before,
        buf_after,
        [f"{int(b):,} -> {int(a):,}" for b, a in zip(buf_before, buf_after, strict=True)],
        xlabel="Shared Buffers Accessed (blocks, log scale)",
        title="Buffer I/O Footprint: Before vs After Optimization",
        xlim_mult=12.0,
    )

    # Speedup Factor
    fig, ax = plt.subplots(figsize=(11.5, fig_h))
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
    ax.set_xlim(right=max(speedups) * 5.0)
    fig.tight_layout()
    speedup_path = output_dir / "benchmark_speedup.png"
    fig.savefig(speedup_path, dpi=150)
    plt.close(fig)

    return [latency_path, buffers_path, speedup_path]

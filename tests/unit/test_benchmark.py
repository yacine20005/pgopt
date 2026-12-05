"""Unit tests for benchmark DDL renaming, exports, and Matplotlib chart generation."""

from __future__ import annotations

import json
from pathlib import Path

from pgopt.benchmark.charts import generate_benchmark_charts
from pgopt.benchmark.runner import (
    _make_temp_index_ddl,
    export_results_json,
    export_results_markdown,
)
from pgopt.models import BenchmarkResult, ExecutionPlan, PlanNode, RunMetrics


def _sample_result(scenario_id: str, before_ms: float, after_ms: float) -> BenchmarkResult:
    plan_b = ExecutionPlan(root=PlanNode(node_type="Seq Scan", relation_name="vehicles"))
    plan_a = ExecutionPlan(root=PlanNode(node_type="Index Scan", relation_name="vehicles"))
    return BenchmarkResult(
        scenario_id=scenario_id,
        title=f"Scenario {scenario_id}",
        category="index",
        original_sql="SELECT * FROM vehicles;",
        optimized_sql="SELECT * FROM vehicles;",
        applied_actions=("CREATE INDEX idx_test ON vehicles (mileage_km);",),
        before=RunMetrics(before_ms, before_ms * 1.1, before_ms * 0.9, 5000.0, 2000, 100, 50, "Seq Scan"),
        after=RunMetrics(after_ms, after_ms * 1.1, after_ms * 0.9, 50.0, 20, 0, 50, "Index Scan"),
        speedup=round(before_ms / after_ms, 2),
        cost_reduction_pct=99.0,
        buffers_before=2100,
        buffers_after=20,
        results_equivalent=True,
        equivalence_note="Exact match (50 rows).",
        before_plan=plan_b,
        after_plan=plan_a,
    )


def test_make_temp_index_ddl_prefixes_and_truncates() -> None:
    name, ddl = _make_temp_index_ddl(
        "CREATE INDEX idx_very_long_table_and_many_columns_for_pg_identifier_limit ON vehicles (id);",
        1,
    )
    assert name.startswith("pgopt_bench_1_")
    assert len(name) <= 63
    assert ddl.startswith(f"CREATE INDEX {name} ON vehicles")


def test_exports_and_chart_generation(tmp_path: Path) -> None:
    results = [
        _sample_result("S01", 25.0, 0.25),
        _sample_result("S02", 40.0, 0.50),
    ]
    json_path = export_results_json(results, tmp_path / "out.json")
    md_path = export_results_markdown(results, tmp_path / "out.md")
    charts = generate_benchmark_charts(results, tmp_path / "figures")

    parsed = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(parsed) == 2
    assert parsed[0]["speedup"] == 100.0
    assert "| S01 |" in md_path.read_text(encoding="utf-8")
    assert len(charts) == 3
    for chart in charts:
        assert chart.exists() and chart.stat().st_size > 1000

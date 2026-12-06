"""Unit tests for benchmark DDL renaming, exports, and Matplotlib chart generation."""

from __future__ import annotations

import json
from pathlib import Path

from pgopt.benchmark.charts import generate_benchmark_charts
from pgopt.benchmark.runner import (
    _filter_drop_ddls,
    _has_top_level_order,
    _make_temp_index_ddl,
    _percentile,
    _pg_ident,
    export_results_json,
    export_results_markdown,
)
from pgopt.models import BenchmarkResult, ExecutionPlan, Finding, PlanNode, RunMetrics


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

    q_name, q_ddl = _make_temp_index_ddl('CREATE INDEX "Idx_Order_User" ON "Order" ("user");', 2)
    assert q_name == "pgopt_bench_2_idx_order_user"
    assert q_ddl == 'CREATE INDEX pgopt_bench_2_idx_order_user ON "Order" ("user");'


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


def test_percentile_nearest_rank() -> None:
    assert _percentile([1.0, 2.0, 10.0], 0.95) == 10.0
    assert _percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.95) == 5.0
    assert _percentile([float(i) for i in range(1, 21)], 0.95) == 19.0


def test_filter_drop_ddls_matches_exact_active_index_name() -> None:
    findings = [
        Finding("REDUNDANT_INDEX", "medium", "Redundant", "dup", suggestion="DROP INDEX CONCURRENTLY IF EXISTS idx_sales_date;"),
        Finding("REDUNDANT_INDEX", "medium", "Redundant", "dup", suggestion="DROP INDEX CONCURRENTLY IF EXISTS idx_sales_date_extra;"),
        Finding("UNUSED_INDEX", "low", "Unused", "unused", suggestion='DROP INDEX CONCURRENTLY IF EXISTS "SalesSchema"."Idx_Active";'),
        Finding("UNUSED_INDEX", "low", "Unused", "unused", suggestion="DROP INDEX CONCURRENTLY IF EXISTS analytics.idx_unused;"),
        Finding("UNINDEXED_FOREIGN_KEY", "medium", "Missing FK", "fk", suggestion="CREATE INDEX CONCURRENTLY idx_fk ON sales (vehicle_id);"),
    ]
    ddls = _filter_drop_ddls(findings, {"idx_sales_date", "Idx_Active"})
    assert ddls == [
        "DROP INDEX CONCURRENTLY IF EXISTS idx_sales_date_extra;",
        "DROP INDEX CONCURRENTLY IF EXISTS analytics.idx_unused;",
    ]
    scoped = _filter_drop_ddls(findings, set(), allowed_indexes={"idx_sales_date_extra"})
    assert scoped == ["DROP INDEX CONCURRENTLY IF EXISTS idx_sales_date_extra;"]
    assert _pg_ident("public", "events").as_string(None) == '"events"'
    assert _pg_ident("analytics", "events").as_string(None) == '"analytics"."events"'
    assert _has_top_level_order("SELECT id FROM vehicles UNION SELECT id FROM sales ORDER BY id LIMIT 1;")
    assert _has_top_level_order("SELECT id FROM vehicles ORDER BY id DESC;")
    assert not _has_top_level_order("SELECT id FROM vehicles WHERE id = 1;")

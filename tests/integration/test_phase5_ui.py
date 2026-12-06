"""Live integration tests for Phase 5 Rich CLI commands and Textual TUI."""

from __future__ import annotations

import asyncio
import json

from textual.widgets import DataTable, RichLog, Static, TabbedContent, TextArea, Tree
from typer.testing import CliRunner

from pgopt.cli.main import app
from pgopt.models import BenchmarkResult, ExecutionPlan, Finding, PlanNode, RunMetrics
from pgopt.tui.app import PgOptApp, _format_sql_display, _short_audit_action


def test_cli_analyze_json_and_markdown() -> None:
    runner = CliRunner()
    res_json = runner.invoke(app, ["analyze", "--scenario", "S01", "--format", "json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["hypopg_used"] is True
    assert len(data["index_recommendations"]) >= 1

    res_md = runner.invoke(app, ["analyze", "--scenario", "S06", "--format", "markdown"])
    assert res_md.exit_code == 0, res_md.output
    assert "NON_SARGABLE_DATE_EXTRACT" in res_md.output

    res_err = runner.invoke(app, ["analyze", "SELECT 1; SELECT 2;"])
    assert res_err.exit_code == 1
    assert "Error:" in res_err.output
    assert "Traceback" not in res_err.output

    res_syntax_err = runner.invoke(app, ["analyze", "SELECT FROM"])
    assert res_syntax_err.exit_code == 1
    assert "Error:" in res_syntax_err.output
    assert "Traceback" not in res_syntax_err.output

    res_pk = runner.invoke(app, ["analyze", "SELECT id FROM vehicles WHERE id = 1;", "--format", "json"])
    assert res_pk.exit_code == 0, res_pk.output
    assert json.loads(res_pk.output)["hypopg_used"] is True


def test_cli_audit_and_benchmark() -> None:
    runner = CliRunner()
    res_audit = runner.invoke(app, ["audit-indexes", "--format", "json"])
    assert res_audit.exit_code == 0, res_audit.output
    findings = json.loads(res_audit.output)
    assert any(f["rule_id"] == "UNINDEXED_FOREIGN_KEY" for f in findings)

    res_bench = runner.invoke(
        app, ["benchmark", "--scenario", "S01", "--runs", "2", "--warmup", "0"]
    )
    assert res_bench.exit_code == 0, res_bench.output
    assert "S01" in res_bench.output
    assert "OK" in res_bench.output


def test_tui_analyze_benchmark_and_audit_workflows() -> None:
    async def _run() -> None:
        tui_app = PgOptApp(initial_scenario="S06")
        async with tui_app.run_test(size=(136, 40)) as pilot:
            await tui_app.workers.wait_for_complete()
            await pilot.pause()
            assert tui_app.theme == "oled-black"
            editor = tui_app.query_one("#sql-editor", TextArea)
            assert "EXTRACT(YEAR FROM sale_date)" in editor.text
            badge = str(tui_app.query_one("#status-badge", Static).content)
            assert "HypoPG" in badge
            assert "PG " in badge

            editor.focus()
            await pilot.pause()
            await pilot.press("ctrl+a")
            await pilot.pause()
            assert tui_app.query_one("#tabs", TabbedContent).active == "tab-plan"

            await pilot.press("ctrl+r")
            await tui_app.workers.wait_for_complete()
            await pilot.pause()
            tree = tui_app.query_one("#plan-tree", Tree)
            assert tree.root.label is not None
            kpi_exec = str(tui_app.query_one("#kpi-exec", Static).content)
            assert "ms" in kpi_exec
            inspector = str(tui_app.query_one("#node-inspector", Static).content)
            assert "Cost:" in inspector and "Rows:" in inspector

            await pilot.press("f2")
            await pilot.pause()
            assert tui_app.query_one("#tabs", TabbedContent).active == "tab-recos"
            recos_log = tui_app.query_one("#recos-log", RichLog)
            assert len(recos_log.lines) > 0
            await pilot.press("f1")
            await pilot.pause()
            assert tui_app.query_one("#tabs", TabbedContent).active == "tab-plan"

            await pilot.press("ctrl+b")
            await tui_app.workers.wait_for_complete()
            await pilot.pause()
            bench_table = tui_app.query_one("#bench-table", DataTable)
            assert bench_table.row_count == 5
            buffers_row = bench_table.get_row_at(3)
            assert buffers_row[0] == "Shared Buffers"
            assert "%" in str(buffers_row[3]) and "MD5" not in str(buffers_row[3])
            bench_speedup = str(tui_app.query_one("#bench-kpi-speedup", Static).content)
            assert "x" in bench_speedup

            await pilot.press("ctrl+l")
            await pilot.pause()
            assert "sale_date >= '2025-01-01'" in editor.text
            assert "custom" in (editor.border_subtitle or "")

            tui_app.query_one("#plan-tree", Tree).focus()
            await pilot.pause()
            await pilot.press("ctrl+a")
            await tui_app.workers.wait_for_complete()
            await pilot.pause()
            assert tui_app.query_one("#tabs", TabbedContent).active == "tab-audit"
            audit_table = tui_app.query_one("#audit-table", DataTable)
            assert audit_table.row_count > 0

    asyncio.run(_run())


def test_tui_negative_cost_delta_and_sql_formatting() -> None:
    formatted = _format_sql_display(
        "SELECT id FROM sales WHERE dealership_id = 7 AND EXTRACT(YEAR FROM sale_date) = 2025;"
    )
    assert "EXTRACT(YEAR FROM sale_date)" in formatted
    assert (
        _short_audit_action(
            Finding(
                "UNINDEXED_FOREIGN_KEY",
                "medium",
                "FK",
                "msg",
                suggestion="CREATE INDEX CONCURRENTLY idx_events_acc ON analytics.events (account_id);",
            )
        )
        == "INDEX (account_id)"
    )

    plan = ExecutionPlan(root=PlanNode(node_type="Seq Scan"))
    metrics = RunMetrics(31.5, 32.0, 31.0, 100.0, 100, 0, 10, "Seq Scan")
    res = BenchmarkResult(
        scenario_id="S11",
        title="Stale stats",
        category="statistics",
        original_sql="SELECT 1;",
        optimized_sql="SELECT 1;",
        applied_actions=("ANALYZE maintenance_records;",),
        before=metrics,
        after=RunMetrics(31.4, 32.0, 31.0, 123.1, 100, 0, 10, "Seq Scan"),
        speedup=1.00,
        cost_reduction_pct=-23.1,
        buffers_before=100,
        buffers_after=100,
        results_equivalent=True,
        equivalence_note="Exact",
        before_plan=plan,
        after_plan=plan,
    )

    async def _run() -> None:
        tui_app = PgOptApp(initial_scenario="S11")
        async with tui_app.run_test(size=(136, 40)) as pilot:
            await tui_app.workers.wait_for_complete()
            tui_app._apply_benchmark(res)
            await pilot.pause()
            cost_kpi = str(tui_app.query_one("#bench-kpi-cost", Static).content)
            assert "+23.1%" in cost_kpi
            assert "--" not in cost_kpi
            cost_row = tui_app.query_one("#bench-table", DataTable).get_row_at(2)
            assert cost_row[3] == "+23.1%"

    asyncio.run(_run())

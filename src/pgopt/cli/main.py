"""CLI entry point for pgopt (Typer + Rich)."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

import psycopg
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

from pgopt import __version__
from pgopt.analyzer import analyze_query
from pgopt.benchmark.charts import generate_benchmark_charts
from pgopt.benchmark.runner import (
    benchmark_all_scenarios,
    benchmark_query,
    benchmark_scenario,
    export_results_json,
    export_results_markdown,
)
from pgopt.catalog.inspector import audit_indexes
from pgopt.dataset.scenarios import get_scenario
from pgopt.dataset.seed import PRESETS, ScalePreset, seed_database
from pgopt.db import connect
from pgopt.models import AnalysisReport, BenchmarkResult, ExecutionPlan, Finding, PlanNode
from pgopt.plan.parser import build_parallel_divisors, node_time_share, wall_exclusive_time_ms

app = typer.Typer(
    name="pgopt",
    help="PostgreSQL execution plan analyzer and deterministic SQL query optimizer.",
    no_args_is_help=True,
)
console = Console()

_SEV_STYLE = {"high": "bold red", "medium": "yellow", "low": "cyan", "info": "dim"}


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"pgopt {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        help="Show pgopt version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """Deterministic PostgreSQL query optimizer and execution plan analyzer."""


def _resolve_sql(sql: str | None, file: Path | None, scenario: str | None) -> tuple[str, str | None]:
    """Resolve SQL text and optional scenario ID from CLI arguments."""
    provided = sum(x is not None for x in (sql, file, scenario))
    if provided != 1:
        console.print("[red]Provide exactly one of: SQL argument, --file, or --scenario.[/red]")
        raise typer.Exit(code=2)
    if scenario is not None:
        try:
            sc = get_scenario(scenario)
        except KeyError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
        return sc.sql, sc.id
    if file is not None:
        if not file.exists():
            console.print(f"[red]SQL file not found: {file}[/red]")
            raise typer.Exit(code=2)
        return file.read_text(encoding="utf-8"), None
    if sql is None:
        console.print("[red]Provide exactly one of: SQL argument, --file, or --scenario.[/red]")
        raise typer.Exit(code=2)
    return sql, None


def _render_plan_tree(plan: ExecutionPlan) -> Tree:
    total_ms = max(plan.execution_time_ms or plan.root.inclusive_time_ms, 0.001)
    divisors = build_parallel_divisors(plan.root)

    def _node_label(node: PlanNode) -> str:
        div = divisors.get(id(node), 1)
        self_ms = wall_exclusive_time_ms(node, div)
        share, tier = node_time_share(node, total_ms, plan.analyzed, div)
        color = {"high": "red", "medium": "yellow", "low": "green"}[tier]
        target = f" on [bold]{escape(node.relation_name)}[/bold]" if node.relation_name else ""
        idx = f" using [cyan]{escape(node.index_name)}[/cyan]" if node.index_name else ""
        if plan.analyzed:
            metrics = (
                f"self=[{color}]{self_ms:.2f}ms ({share:.0f}%)[/{color}], "
                f"rows={node.total_actual_rows:.0f}/{node.plan_rows:.0f}, "
                f"q_err={node.q_error:.1f}"
            )
        else:
            metrics = f"est_rows={node.plan_rows:.0f}"
        return (
            f"[bold]{escape(node.node_type)}[/bold]{idx}{target} "
            f"(cost={node.total_cost:.1f}, {metrics})"
        )

    def _add(branch: Tree, node: PlanNode) -> None:
        child_branch = branch.add(_node_label(node))
        for child in node.children:
            _add(child_branch, child)

    tree = Tree(_node_label(plan.root))
    for child in plan.root.children:
        _add(tree, child)
    return tree


def _render_analysis_terminal(report: AnalysisReport) -> None:
    plan = report.plan
    hyp_badge = "[green]ON[/green]" if report.hypopg_used else "[yellow]OFF[/yellow]"
    exec_str = f"{plan.execution_time_ms:.2f} ms" if plan.execution_time_ms is not None else "n/a"
    plan_str = f"{plan.planning_time_ms:.2f} ms" if plan.planning_time_ms is not None else "n/a"
    summary = (
        f"Execution: [bold]{exec_str}[/bold]  |  Planning: {plan_str}  |  "
        f"Total Cost: [bold]{plan.total_cost:.2f}[/bold]  |  "
        f"Buffers (hit/read): {plan.total_shared_hit_blocks:,} / {plan.total_shared_read_blocks:,}  |  "
        f"HypoPG: {hyp_badge}"
    )
    console.print(Panel(summary, title="Query Analysis Summary", border_style="cyan"))
    console.print(Panel(_render_plan_tree(plan), title="Execution Plan", border_style="blue"))

    if report.findings:
        ftable = Table(title="Diagnostic Findings", show_lines=True)
        ftable.add_column("Severity", width=8)
        ftable.add_column("Rule", style="bold")
        ftable.add_column("Details")
        ftable.add_column("Suggestion", style="cyan")
        for f in report.findings:
            style = _SEV_STYLE.get(f.severity, "white")
            ftable.add_row(
                f"[{style}]{f.severity.upper()}[/{style}]",
                escape(f.rule_id),
                escape(f.message),
                escape(f.suggestion or "-"),
            )
        console.print(ftable)

    if report.rewrites:
        for rw in report.rewrites:
            tag = "AUTO-APPLIED" if rw.auto_apply else "ADVISORY"
            body = f"[bold]{escape(rw.title)}[/bold] ({tag})\n{escape(rw.rationale)}"
            if rw.caveat:
                body += f"\n[dim]Caveat: {escape(rw.caveat)}[/dim]"
            console.print(
                Panel(body, title=f"Rewrite: {escape(rw.rule_id)}", border_style="yellow")
            )
        if report.optimized_sql:
            console.print(
                Panel(
                    Syntax(report.optimized_sql, "sql", theme="monokai", word_wrap=True),
                    title="Rewritten SQL",
                    border_style="green",
                )
            )

    if report.index_recommendations:
        itable = Table(title="Index Recommendations", show_lines=True)
        itable.add_column("Table", style="cyan")
        itable.add_column("Method", width=7)
        itable.add_column("HypoPG Cost Drop", justify="right")
        itable.add_column("Production DDL (CONCURRENTLY)")
        for rec in report.index_recommendations:
            drop_str = (
                f"[bold green]-{rec.cost_reduction_pct:.1f}%[/bold green]"
                if rec.hypopg_validated and rec.cost_reduction_pct is not None
                else "[dim]unverified[/dim]"
            )
            itable.add_row(
                escape(rec.table),
                rec.access_method.upper(),
                drop_str,
                escape(rec.concurrent_ddl),
            )
        console.print(itable)
    elif not report.findings and not report.rewrites:
        console.print("[green]No optimization issues detected.[/green]")


def _analysis_to_markdown(report: AnalysisReport) -> str:
    lines = ["# pgopt Query Analysis", ""]
    exec_ms = (
        f"{report.plan.execution_time_ms:.2f} ms"
        if report.plan.execution_time_ms is not None
        else "n/a"
    )
    lines.append(
        f"- **Execution**: {exec_ms} | **Cost**: {report.plan.total_cost:.2f} | "
        f"**HypoPG**: {'ON' if report.hypopg_used else 'OFF'}"
    )
    if report.findings:
        lines.extend(["", "## Findings"])
        for f in report.findings:
            lines.append(f"- **[{f.severity.upper()}] {f.rule_id}**: {f.message}")
    if report.rewrites:
        lines.extend(["", "## SQL Rewrites"])
        for rw in report.rewrites:
            lines.append(f"- **{rw.rule_id}**: {rw.rationale}")
        if report.optimized_sql:
            lines.extend(["", "```sql", report.optimized_sql, "```"])
    if report.index_recommendations:
        lines.extend(["", "## Index Recommendations"])
        for rec in report.index_recommendations:
            drop = f" (-{rec.cost_reduction_pct:.1f}% cost)" if rec.hypopg_validated else ""
            lines.append(f"- `{rec.concurrent_ddl}`{drop}")
    return "\n".join(lines)


def _analysis_to_json(report: AnalysisReport) -> str:
    payload: dict[str, Any] = {
        "sql": report.sql,
        "optimized_sql": report.optimized_sql,
        "hypopg_used": report.hypopg_used,
        "execution_time_ms": report.plan.execution_time_ms,
        "planning_time_ms": report.plan.planning_time_ms,
        "total_cost": report.plan.total_cost,
        "shared_hit_blocks": report.plan.total_shared_hit_blocks,
        "shared_read_blocks": report.plan.total_shared_read_blocks,
        "findings": [asdict(f) for f in report.findings],
        "rewrites": [asdict(r) for r in report.rewrites],
        "index_recommendations": [asdict(i) for i in report.index_recommendations],
    }
    return json.dumps(payload, indent=2)


@app.command()
def seed(
    scale: str = typer.Option(
        "medium",
        "--scale",
        "-s",
        help="Dataset scale preset: small (~62k), medium (~1.03M), or large (~3.1M).",
    ),
    dsn: str | None = typer.Option(
        None,
        "--dsn",
        help="PostgreSQL connection DSN (defaults to PGOPT_DSN or local Docker DB).",
    ),
) -> None:
    """Initialize the 3NF/BCNF automotive benchmark schema and load sample data."""
    normalized_scale = scale.strip().lower()
    if normalized_scale not in PRESETS:
        console.print(f"[red]Invalid scale '{scale}'. Choose from: {', '.join(PRESETS)}.[/red]")
        raise typer.Exit(code=2)

    preset_name: ScalePreset = normalized_scale  # type: ignore[assignment]
    try:
        with console.status(f"Seeding PostgreSQL automotive dataset (scale={preset_name})..."):
            stats = seed_database(scale=preset_name, dsn=dsn)
    except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
        console.print(f"[red]Error: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Automotive Benchmark Seed ({stats.scale})")
    table.add_column("Table", style="cyan")
    table.add_column("Rows", justify="right", style="green")
    for name, count in stats.row_counts.items():
        table.add_row(name, f"{count:,}")
    table.add_section()
    table.add_row("Total", f"{stats.total_rows:,}", style="bold")
    console.print(table)
    console.print(f"Completed in [bold]{stats.elapsed_seconds:.2f}s[/bold] (VACUUM ANALYZE done).")


@app.command()
def analyze(
    sql: Annotated[str | None, typer.Argument(help="SQL query string to analyze.")] = None,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Path to a .sql file.")] = None,
    scenario: Annotated[
        str | None, typer.Option("--scenario", "-s", help="Scenario ID (S01-S12).")
    ] = None,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
    no_hypopg: Annotated[
        bool, typer.Option("--no-hypopg", help="Disable HypoPG index validation.")
    ] = False,
    output_format: Annotated[
        str, typer.Option("--format", help="Output format: terminal, markdown, or json.")
    ] = "terminal",
) -> None:
    """Analyze a SQL query plan, inspect catalog stats, and recommend optimizations."""
    query_sql, _ = _resolve_sql(sql, file, scenario)
    fmt = output_format.strip().lower()
    if fmt not in ("terminal", "markdown", "json"):
        console.print(f"[red]Invalid format '{output_format}'.[/red]")
        raise typer.Exit(code=2)

    try:
        if fmt == "terminal":
            with console.status("Running EXPLAIN ANALYZE and validating candidates..."):
                report = analyze_query(query_sql, dsn=dsn, use_hypopg=not no_hypopg)
            _render_analysis_terminal(report)
        else:
            report = analyze_query(query_sql, dsn=dsn, use_hypopg=not no_hypopg)
            typer.echo(_analysis_to_json(report) if fmt == "json" else _analysis_to_markdown(report))
    except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
        console.print(f"[red]Error: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


@app.command()
def benchmark(
    sql: Annotated[str | None, typer.Argument(help="SQL query string to benchmark.")] = None,
    file: Annotated[Path | None, typer.Option("--file", "-f", help="Path to a .sql file.")] = None,
    scenario: Annotated[
        str | None, typer.Option("--scenario", "-s", help="Scenario ID (S01-S12).")
    ] = None,
    all_scenarios: Annotated[
        bool, typer.Option("--all-scenarios", help="Run all 12 built-in scenarios (S01-S12).")
    ] = False,
    runs: Annotated[
        int, typer.Option("--runs", "-n", min=1, help="Measured iterations per phase.")
    ] = 5,
    warmup: Annotated[
        int, typer.Option("--warmup", min=0, help="Warmup iterations before timing.")
    ] = 1,
    dsn: Annotated[str | None, typer.Option("--dsn", help="PostgreSQL connection DSN.")] = None,
    out_dir: Annotated[
        Path | None,
        typer.Option(
            "--out-dir", "-o", help="Directory to export JSON, Markdown, and PNG charts."
        ),
    ] = None,
) -> None:
    """Run real Before/After optimization benchmarks with semantic equivalence checks."""
    results: list[BenchmarkResult]
    try:
        if all_scenarios:
            with console.status(f"Benchmarking all 12 scenarios (runs={runs}, warmup={warmup})..."):
                results = benchmark_all_scenarios(dsn=dsn, runs=runs, warmup=warmup)
        else:
            query_sql, sid = _resolve_sql(sql, file, scenario)
            with console.status("Running Before/After benchmark..."):
                if sid is not None:
                    results = [
                        benchmark_scenario(get_scenario(sid), dsn=dsn, runs=runs, warmup=warmup)
                    ]
                else:
                    results = [benchmark_query(query_sql, dsn=dsn, runs=runs, warmup=warmup)]
    except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
        console.print(f"[red]Error: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc

    table = Table(title="Before / After Optimization Benchmark", show_lines=True)
    table.add_column("ID", style="cyan")
    table.add_column("Scenario")
    table.add_column("Before", justify="right")
    table.add_column("After", justify="right")
    table.add_column("Speedup", justify="right", style="bold green")
    table.add_column("Buffers (B -> A)", justify="right")
    table.add_column("Cost Drop", justify="right")
    table.add_column("Equiv", justify="center")

    for r in results:
        eq = "[green]OK[/green]" if r.results_equivalent else "[red]FAIL[/red]"
        table.add_row(
            r.scenario_id or "-",
            escape(r.title),
            f"{r.before.median_ms:.2f} ms",
            f"{r.after.median_ms:.2f} ms",
            f"{r.speedup:.2f}x",
            f"{r.buffers_before:,} -> {r.buffers_after:,}",
            f"{r.cost_reduction_pct:.1f}%",
            eq,
        )
    console.print(table)

    if out_dir is not None:
        json_p = export_results_json(results, out_dir / "benchmark_results.json")
        md_p = export_results_markdown(results, out_dir / "benchmark_results.md")
        charts = generate_benchmark_charts(results, out_dir)
        console.print(f"Exported: {json_p}, {md_p}, and {len(charts)} PNG charts in {out_dir}")


@app.command("audit-indexes")
def audit_indexes_cmd(
    schema: str = typer.Option("public", "--schema", help="PostgreSQL schema to audit."),
    dsn: str | None = typer.Option(None, "--dsn", help="PostgreSQL connection DSN."),
    output_format: str = typer.Option(
        "terminal", "--format", help="Output format: terminal or json."
    ),
) -> None:
    """Audit existing indexes for redundancy, zero-scan usage, and unindexed foreign keys."""
    fmt = output_format.strip().lower()
    if fmt not in ("terminal", "json"):
        console.print(f"[red]Invalid format '{output_format}'.[/red]")
        raise typer.Exit(code=2)

    try:
        with connect(dsn) as conn:
            findings: list[Finding] = audit_indexes(conn, schema=schema)
    except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
        console.print(f"[red]Error: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc

    if fmt == "json":
        typer.echo(json.dumps([asdict(f) for f in findings], indent=2))
        return

    table = Table(title=f"Index Audit ({schema})", show_lines=True)
    table.add_column("Severity", width=8)
    table.add_column("Rule", style="bold")
    table.add_column("Table", style="cyan")
    table.add_column("Details")
    table.add_column("Suggested DDL")
    for f in findings:
        style = _SEV_STYLE.get(f.severity, "white")
        table.add_row(
            f"[{style}]{f.severity.upper()}[/{style}]",
            escape(f.rule_id),
            escape(f.table or "-"),
            escape(f.message),
            escape(f.suggestion or "-"),
        )
    console.print(table)


@app.command()
def tui(
    dsn: str | None = typer.Option(None, "--dsn", help="PostgreSQL connection DSN."),
    scenario: str | None = typer.Option(
        None, "--scenario", "-s", help="Initial scenario ID to load (S01-S12)."
    ),
) -> None:
    """Launch the interactive Textual terminal UI."""
    from pgopt.tui.app import PgOptApp

    if scenario is not None:
        try:
            get_scenario(scenario)
        except KeyError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc

    PgOptApp(dsn=dsn, initial_scenario=scenario).run()

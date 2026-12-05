"""Interactive Textual terminal UI for pgopt."""

from __future__ import annotations

from typing import ClassVar

import psycopg
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
    Tree,
)
from textual.widgets.tree import TreeNode

from pgopt.analyzer import analyze_query
from pgopt.benchmark.runner import benchmark_query, benchmark_scenario
from pgopt.catalog.inspector import audit_indexes
from pgopt.dataset.scenarios import SCENARIOS, get_scenario
from pgopt.db import connect, has_hypopg
from pgopt.models import AnalysisReport, BenchmarkResult, ExecutionPlan, Finding, PlanNode


class PgOptApp(App[None]):
    """Interactive PostgreSQL execution plan analyzer and benchmark TUI."""

    TITLE = "pgopt — PostgreSQL Query Optimizer"
    CSS_PATH = "styles.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+r", "analyze", "Analyze", priority=True),
        Binding("ctrl+b", "benchmark", "Benchmark", priority=True),
        Binding("ctrl+a", "audit", "Audit Indexes", priority=True),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    def __init__(self, dsn: str | None = None, initial_scenario: str | None = None) -> None:
        super().__init__()
        self.dsn = dsn
        self.initial_scenario = initial_scenario or "S02"
        self.active_scenario_id: str | None = self.initial_scenario
        self._suppress_select_event = False

    def compose(self) -> ComposeResult:
        scenario = get_scenario(self.initial_scenario)
        options = [(f"{s.id} — {s.title}", s.id) for s in SCENARIOS]

        yield Header()
        with Horizontal(id="top-bar"):
            yield Select(options, value=scenario.id, id="scenario-select", allow_blank=False)
            yield Static("Connecting...", id="status-badge")

        with Horizontal(id="workspace"):
            with Vertical(id="left-pane"):
                yield Static("SQL Query Editor", id="editor-title")
                yield TextArea.code_editor(
                    scenario.sql, language="sql", soft_wrap=True, id="sql-editor"
                )
                with Horizontal(id="action-row"):
                    yield Button("Analyze", id="btn-analyze", variant="primary")
                    yield Button("Benchmark", id="btn-bench", variant="success")
                    yield Button("Audit", id="btn-audit")
                yield Static("Ready. Press Ctrl+R to analyze or Ctrl+B to benchmark.", id="activity-status")

            with Vertical(id="right-pane"), TabbedContent(id="tabs"):
                with TabPane("Plan", id="tab-plan"):
                    yield Static("Run Analyze (Ctrl+R) to inspect execution plan.", id="plan-metrics")
                    yield Tree("Execution Plan", id="plan-tree")
                with TabPane("Recommendations", id="tab-recos"):
                    yield RichLog(id="recos-log", wrap=True, markup=True)
                with TabPane("Before / After", id="tab-bench"):
                    yield DataTable(id="bench-table")
                    yield RichLog(id="bench-log", wrap=True, markup=True)
                with TabPane("Index Audit", id="tab-audit"):
                    yield DataTable(id="audit-table")
                    yield RichLog(id="audit-log", wrap=True, markup=True)
        yield Footer()

    def on_mount(self) -> None:
        bench_table = self.query_one("#bench-table", DataTable)
        bench_table.add_columns("Metric", "Before", "After", "Delta / Note")
        audit_table = self.query_one("#audit-table", DataTable)
        audit_table.add_columns("Severity", "Rule", "Table", "Suggested Action")
        self._check_connection()

    @work(thread=True)
    def _check_connection(self) -> None:
        try:
            with connect(self.dsn) as conn:
                hyp_on = has_hypopg(conn)
            badge = (
                "[green]Connected[/green]  |  HypoPG: [bold green]ON[/bold green]"
                if hyp_on
                else "[green]Connected[/green]  |  HypoPG: [yellow]OFF (fallback)[/yellow]"
            )
        except (psycopg.Error, OSError) as exc:
            badge = f"[red]Disconnected: {exc}[/red]"
        self.call_from_thread(self.query_one("#status-badge", Static).update, badge)

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._suppress_select_event or event.value == Select.BLANK:
            return
        sid = str(event.value)
        sc = get_scenario(sid)
        self.active_scenario_id = sc.id
        self.query_one("#sql-editor", TextArea).load_text(sc.sql)
        self.query_one("#activity-status", Static).update(
            f"Loaded {sc.id}: {sc.title}"
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-analyze":
            self.action_analyze()
        elif event.button.id == "btn-bench":
            self.action_benchmark()
        elif event.button.id == "btn-audit":
            self.action_audit()

    def action_analyze(self) -> None:
        sql = self.query_one("#sql-editor", TextArea).text.strip()
        if not sql:
            self.query_one("#activity-status", Static).update("[red]Editor is empty.[/red]")
            return
        self.query_one("#activity-status", Static).update("Analyzing query plan & HypoPG candidates...")
        self._run_analyze_worker(sql)

    def action_benchmark(self) -> None:
        sql = self.query_one("#sql-editor", TextArea).text.strip()
        if not sql:
            self.query_one("#activity-status", Static).update("[red]Editor is empty.[/red]")
            return
        self.query_one("#activity-status", Static).update("Running Before/After benchmark...")
        self._run_benchmark_worker(sql)

    def action_audit(self) -> None:
        self.query_one("#activity-status", Static).update("Auditing catalog indexes...")
        self._run_audit_worker()

    @work(thread=True, exclusive=True)
    def _run_analyze_worker(self, sql: str) -> None:
        try:
            report = analyze_query(sql, dsn=self.dsn, use_hypopg=True)
            self.call_from_thread(self._apply_analysis, report)
        except (psycopg.Error, ValueError, RuntimeError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[red]Analyze failed: {exc}[/red]",
            )

    @work(thread=True, exclusive=True)
    def _run_benchmark_worker(self, sql: str) -> None:
        try:
            matched = (
                get_scenario(self.active_scenario_id)
                if self.active_scenario_id
                and sql.strip() == get_scenario(self.active_scenario_id).sql.strip()
                else None
            )
            if matched is not None:
                result = benchmark_scenario(matched, dsn=self.dsn, runs=3, warmup=1)
            else:
                result = benchmark_query(sql, dsn=self.dsn, runs=3, warmup=1)
            self.call_from_thread(self._apply_benchmark, result)
        except (psycopg.Error, ValueError, RuntimeError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[red]Benchmark failed: {exc}[/red]",
            )

    @work(thread=True, exclusive=True)
    def _run_audit_worker(self) -> None:
        try:
            with connect(self.dsn) as conn:
                findings = audit_indexes(conn)
            self.call_from_thread(self._apply_audit, findings)
        except (psycopg.Error, ValueError, RuntimeError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[red]Audit failed: {exc}[/red]",
            )

    def _populate_plan_tree(self, plan: ExecutionPlan) -> None:
        tree = self.query_one("#plan-tree", Tree)
        tree.clear()
        total_ms = max(plan.execution_time_ms or plan.root.inclusive_time_ms, 0.001)

        def _fmt(node: PlanNode) -> str:
            share = (node.exclusive_time_ms / total_ms) * 100.0 if plan.analyzed else 0.0
            color = "red" if share >= 40.0 else ("yellow" if share >= 15.0 else "green")
            target = f" on [bold]{node.relation_name}[/bold]" if node.relation_name else ""
            idx = f" using [cyan]{node.index_name}[/cyan]" if node.index_name else ""
            return (
                f"[bold]{node.node_type}[/bold]{idx}{target}  "
                f"cost={node.total_cost:.1f}  "
                f"self=[{color}]{node.exclusive_time_ms:.2f}ms ({share:.0f}%)[/{color}]  "
                f"rows={node.total_actual_rows:.0f}/{node.plan_rows:.0f}  "
                f"q_err={node.q_error:.1f}"
            )

        def _add(parent: TreeNode[None], node: PlanNode) -> None:
            branch = parent.add(_fmt(node), expand=True)
            for child in node.children:
                _add(branch, child)

        tree.root.set_label(_fmt(plan.root))
        tree.root.expand()
        for child in plan.root.children:
            _add(tree.root, child)

    def _apply_analysis(self, report: AnalysisReport) -> None:
        plan = report.plan
        exec_ms = f"{plan.execution_time_ms:.2f} ms" if plan.execution_time_ms else "n/a"
        self.query_one("#plan-metrics", Static).update(
            f"Exec: [bold]{exec_ms}[/bold] | Cost: [bold]{plan.total_cost:.1f}[/bold] | "
            f"Buf: {plan.total_shared_hit_blocks:,}/{plan.total_shared_read_blocks:,} | "
            f"Findings: {len(report.findings)} | Recs: {len(report.index_recommendations)}"
        )
        self._populate_plan_tree(plan)

        log = self.query_one("#recos-log", RichLog)
        log.clear()

        if report.findings:
            ft = Table(title="Plan Findings", expand=True)
            ft.add_column("Severity", width=8)
            ft.add_column("Rule")
            ft.add_column("Message")
            for f in report.findings:
                ft.add_row(f.severity.upper(), f.rule_id, f.message)
            log.write(ft)

        for rw in report.rewrites:
            log.write(
                Panel(
                    f"[bold]{rw.title}[/bold]\n{rw.rationale}"
                    + (f"\n[dim]Caveat: {rw.caveat}[/dim]" if rw.caveat else ""),
                    title=f"Rewrite: {rw.rule_id}",
                    border_style="yellow",
                )
            )
        if report.optimized_sql:
            log.write(
                Panel(
                    Syntax(report.optimized_sql, "sql", theme="monokai", word_wrap=True),
                    title="Rewritten SQL",
                    border_style="green",
                )
            )

        if report.index_recommendations:
            it = Table(title="Index Recommendations", expand=True, show_lines=True)
            it.add_column("Table", style="cyan")
            it.add_column("Drop", justify="right", style="bold green")
            it.add_column("DDL (CONCURRENTLY)")
            for rec in report.index_recommendations:
                drop = f"-{rec.cost_reduction_pct:.1f}%" if rec.hypopg_validated else "unverified"
                it.add_row(rec.table, drop, rec.concurrent_ddl)
            log.write(it)

        self.query_one("#activity-status", Static).update(
            f"[green]Analysis complete[/green] ({len(report.findings)} findings, "
            f"{len(report.index_recommendations)} index recs)."
        )

    def _apply_benchmark(self, res: BenchmarkResult) -> None:
        table = self.query_one("#bench-table", DataTable)
        table.clear()
        eq_str = "OK (Exact match)" if res.results_equivalent else "MISMATCH"
        table.add_rows(
            [
                ("Median Time", f"{res.before.median_ms:.2f} ms", f"{res.after.median_ms:.2f} ms", f"{res.speedup:.2f}x"),
                ("P95 Time", f"{res.before.p95_ms:.2f} ms", f"{res.after.p95_ms:.2f} ms", "-"),
                ("Planner Cost", f"{res.before.total_cost:.2f}", f"{res.after.total_cost:.2f}", f"-{res.cost_reduction_pct:.1f}%"),
                ("Shared Buffers", f"{res.buffers_before:,}", f"{res.buffers_after:,}", eq_str),
                ("Plan Summary", res.before.plan_summary, res.after.plan_summary, f"{res.after.row_count:,} rows"),
            ]
        )

        log = self.query_one("#bench-log", RichLog)
        log.clear()
        actions = "\n".join(f"- {a}" for a in res.applied_actions) or "- None"
        log.write(
            Panel(
                f"[bold]Equivalence:[/bold] {res.equivalence_note}\n\n"
                f"[bold]Applied Actions:[/bold]\n{actions}",
                title=f"Benchmark Summary ({res.scenario_id or 'Ad-hoc'})",
                border_style="green" if res.results_equivalent else "red",
            )
        )
        if res.optimized_sql != res.original_sql:
            log.write(
                Panel(
                    Syntax(res.optimized_sql, "sql", theme="monokai", word_wrap=True),
                    title="Optimized SQL Executed",
                    border_style="cyan",
                )
            )

        self.query_one("#tabs", TabbedContent).active = "tab-bench"
        self.query_one("#activity-status", Static).update(
            f"[green]Benchmark complete:[/green] {res.speedup:.2f}x speedup "
            f"({res.before.median_ms:.2f}ms -> {res.after.median_ms:.2f}ms)."
        )

    def _apply_audit(self, findings: list[Finding]) -> None:
        table = self.query_one("#audit-table", DataTable)
        table.clear()
        for f in findings:
            table.add_row(f.severity.upper(), f.rule_id, f.table or "-", f.suggestion or "-")

        log = self.query_one("#audit-log", RichLog)
        log.clear()
        if findings:
            for f in findings:
                log.write(f"[bold]{f.rule_id}[/bold] ({f.table}): {f.message}")
        else:
            log.write("[green]No redundant, unused, or unindexed FK issues found.[/green]")

        self.query_one("#tabs", TabbedContent).active = "tab-audit"
        self.query_one("#activity-status", Static).update(
            f"[green]Audit complete:[/green] {len(findings)} finding(s)."
        )

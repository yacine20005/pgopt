"""Interactive Textual terminal UI for pgopt."""

from __future__ import annotations

import re
from typing import ClassVar

import psycopg
from rich.style import Style
from rich.syntax import Syntax
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
    Tree,
)
from textual.widgets.text_area import TextAreaTheme
from textual.widgets.tree import TreeNode

from pgopt.analyzer import analyze_query
from pgopt.benchmark.runner import benchmark_query, benchmark_scenario
from pgopt.catalog.inspector import audit_indexes
from pgopt.dataset.scenarios import SCENARIOS, get_scenario
from pgopt.db import connect, has_hypopg
from pgopt.models import AnalysisReport, BenchmarkResult, ExecutionPlan, Finding, PlanNode

PGOPT_EDITOR_THEME = TextAreaTheme(
    name="pgopt",
    base_style=Style(color="#e2e8f0", bgcolor="#0d1320"),
    gutter_style=Style(color="#475569", bgcolor="#0d1320"),
    cursor_style=Style(color="#0b0f17", bgcolor="#38bdf8"),
    cursor_line_style=Style(bgcolor="#131c2e"),
    cursor_line_gutter_style=Style(color="#38bdf8", bgcolor="#131c2e", bold=True),
    bracket_matching_style=Style(color="#38bdf8", bgcolor="#1e3a5f", bold=True),
    selection_style=Style(bgcolor="#1e3a5f"),
    syntax_styles={
        "keyword": Style(color="#c084fc", bold=True),
        "keyword.operator": Style(color="#c084fc", bold=True),
        "conditional": Style(color="#c084fc", bold=True),
        "operator": Style(color="#94a3b8"),
        "string": Style(color="#34d399"),
        "number": Style(color="#fbbf24"),
        "float": Style(color="#fbbf24"),
        "comment": Style(color="#64748b", italic=True),
        "function": Style(color="#38bdf8"),
        "function.call": Style(color="#38bdf8"),
        "type": Style(color="#38bdf8"),
        "type.builtin": Style(color="#38bdf8"),
        "boolean": Style(color="#fb923c"),
        "constant.builtin": Style(color="#fb923c"),
        "punctuation.bracket": Style(color="#94a3b8"),
        "punctuation.delimiter": Style(color="#94a3b8"),
    },
)

_CLAUSE_RE = re.compile(
    r"\s+(?=(?:FROM|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|FULL\s+JOIN|JOIN|"
    r"WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|UNION\s+ALL|UNION)\b)",
    re.IGNORECASE,
)


def _format_sql_display(sql: str) -> str:
    """Format compact single-line scenario SQL into clean multi-line clauses."""
    stripped = sql.strip()
    if "\n" in stripped:
        return stripped
    return _CLAUSE_RE.sub("\n", stripped)


def _compact_num(val: float) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 10_000:
        return f"{val / 1_000:.1f}k"
    if val >= 1_000:
        return f"{val / 1_000:.2f}k"
    return f"{val:.0f}"


def _truncate(text: str, max_len: int) -> str:
    return text if len(text) <= max_len else f"{text[: max_len - 1]}…"


def _kpi_markup(label: str, value: str, color: str = "#f8fafc") -> str:
    return f"[#64748b]{label}[/]\n[bold {color}]{value}[/]"


def _sev_badge(severity: str) -> str:
    sev = severity.upper()
    colors = {"HIGH": "#fb7185", "MEDIUM": "#fbbf24", "LOW": "#38bdf8"}
    color = colors.get(sev, "#94a3b8")
    return f"[bold {color}]{sev}[/]"


def _short_audit_action(finding: Finding) -> str:
    """Summarize audit DDL into a compact column-friendly action label."""
    s = (finding.suggestion or "").strip()
    if s.upper().startswith("DROP INDEX"):
        target = s.split()[-1].rstrip(";")
        return f"DROP {target}"
    match = re.search(r"ON\s+\w+\s*(\([^)]+\))", s, re.IGNORECASE)
    if match:
        return f"INDEX {match.group(1)}"
    return _truncate(s or "—", 32)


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
        self._last_plan_total_ms: float = 0.001

    def compose(self) -> ComposeResult:
        scenario = get_scenario(self.initial_scenario)
        options = [(f"{s.id} — {s.title}", s.id) for s in SCENARIOS]

        with Horizontal(id="topbar"):
            yield Static(
                "[bold #38bdf8]◆ pgopt[/]  [#334155]│[/]  [#94a3b8]PostgreSQL Query Optimizer[/]",
                id="brand",
            )
            yield Static("[#64748b]● Connecting…[/]", id="status-badge")

        with Horizontal(id="workspace"):
            with Vertical(id="left-pane"):
                with Vertical(id="scenario-box"):
                    yield Select(
                        options,
                        value=scenario.id,
                        id="scenario-select",
                        allow_blank=False,
                        compact=True,
                    )
                    yield Static(
                        f"[bold #38bdf8]{scenario.category}[/] [#475569]·[/] {scenario.description}",
                        id="scenario-desc",
                    )
                yield TextArea.code_editor(
                    _format_sql_display(scenario.sql),
                    language="sql",
                    soft_wrap=True,
                    id="sql-editor",
                )
                with Horizontal(id="action-row"):
                    yield Button("▶ Analyze", id="btn-analyze", classes="btn-primary", compact=True)
                    yield Button(
                        "⚡ Benchmark", id="btn-bench", classes="btn-success", compact=True
                    )
                    yield Button("◈ Audit", id="btn-audit", classes="btn-subtle", compact=True)
                yield Static(
                    "[#64748b]Ready · Ctrl+R analyze · Ctrl+B benchmark · Ctrl+A audit[/]",
                    id="activity-status",
                )

            with Vertical(id="right-pane"), TabbedContent(id="tabs"):
                with TabPane("Plan", id="tab-plan"):
                    with Horizontal(id="plan-kpis", classes="kpi-row"):
                        yield Static(_kpi_markup("EXECUTION", "—"), id="kpi-exec", classes="kpi-card")
                        yield Static(_kpi_markup("PLAN COST", "—"), id="kpi-cost", classes="kpi-card")
                        yield Static(_kpi_markup("BUFFERS", "—"), id="kpi-buf", classes="kpi-card")
                        yield Static(
                            _kpi_markup("DIAGNOSTICS", "—"),
                            id="kpi-diag",
                            classes="kpi-card kpi-last",
                        )
                    yield Tree("Execution Plan", id="plan-tree")
                    yield Static(
                        "[#64748b]Run Analyze (Ctrl+R) to inspect plan nodes, timings, and predicates.[/]",
                        id="node-inspector",
                    )

                with TabPane("Recommendations", id="tab-recos"):
                    yield RichLog(id="recos-log", wrap=True, markup=True, auto_scroll=False)

                with TabPane("Before / After", id="tab-bench"):
                    with Horizontal(id="bench-kpis", classes="kpi-row"):
                        yield Static(
                            _kpi_markup("SPEEDUP", "—"),
                            id="bench-kpi-speedup",
                            classes="kpi-card",
                        )
                        yield Static(
                            _kpi_markup("BUFFERS", "—"),
                            id="bench-kpi-buf",
                            classes="kpi-card",
                        )
                        yield Static(
                            _kpi_markup("COST DROP", "—"),
                            id="bench-kpi-cost",
                            classes="kpi-card",
                        )
                        yield Static(
                            _kpi_markup("EQUIVALENCE", "—"),
                            id="bench-kpi-equiv",
                            classes="kpi-card kpi-last",
                        )
                    yield DataTable(id="bench-table", zebra_stripes=True, cursor_type="row")
                    yield RichLog(id="bench-log", wrap=True, markup=True, auto_scroll=False)

                with TabPane("Index Audit", id="tab-audit"):
                    with Horizontal(id="audit-kpis", classes="kpi-row"):
                        yield Static(
                            _kpi_markup("REDUNDANT", "0"),
                            id="audit-kpi-redundant",
                            classes="kpi-card",
                        )
                        yield Static(
                            _kpi_markup("UNUSED", "0"),
                            id="audit-kpi-unused",
                            classes="kpi-card",
                        )
                        yield Static(
                            _kpi_markup("UNINDEXED FKS", "0"),
                            id="audit-kpi-fk",
                            classes="kpi-card kpi-last",
                        )
                    yield DataTable(id="audit-table", zebra_stripes=True, cursor_type="row")
                    yield RichLog(id="audit-log", wrap=True, markup=True, auto_scroll=False)
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#scenario-box").border_title = "Scenario"
        editor = self.query_one("#sql-editor", TextArea)
        editor.border_title = "SQL Query"
        editor.register_theme(PGOPT_EDITOR_THEME)
        editor.theme = "pgopt"

        self.query_one("#plan-tree").border_title = "Execution Plan"
        self.query_one("#node-inspector").border_title = "Node Inspector"
        self.query_one("#recos-log").border_title = "Recommendations & Index Advisor"
        self.query_one("#bench-table").border_title = "Before / After Metrics"
        self.query_one("#bench-log").border_title = "Comparison & Applied Actions"
        self.query_one("#audit-table").border_title = "Catalog Index Audit"
        self.query_one("#audit-log").border_title = "Recommended DDL"

        bench_table = self.query_one("#bench-table", DataTable)
        bench_table.add_columns("Metric", "Before", "After", "Delta")
        audit_table = self.query_one("#audit-table", DataTable)
        audit_table.add_columns("Severity", "Rule", "Table", "Suggested Action")
        self._check_connection()

    @work(thread=True)
    def _check_connection(self) -> None:
        try:
            with connect(self.dsn) as conn:
                hyp_on = has_hypopg(conn)
                pg_major = conn.info.server_version // 10000
                port = conn.info.port
            hyp_badge = "[#34d399]HypoPG ON[/]" if hyp_on else "[#fbbf24]HypoPG OFF[/]"
            badge = (
                f"[#34d399]● PG {pg_major}[/]  [#334155]·[/]  {hyp_badge}  "
                f"[#334155]·[/]  [#64748b]:{port}[/]"
            )
        except (psycopg.Error, OSError) as exc:
            badge = f"[#fb7185]● Disconnected: {_truncate(str(exc), 40)}[/]"
        self.call_from_thread(self.query_one("#status-badge", Static).update, badge)

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._suppress_select_event or event.value == Select.BLANK:
            return
        sc = get_scenario(str(event.value))
        self.active_scenario_id = sc.id
        self.query_one("#sql-editor", TextArea).load_text(_format_sql_display(sc.sql))
        self.query_one("#scenario-desc", Static).update(
            f"[bold #38bdf8]{sc.category}[/] [#475569]·[/] {sc.description}"
        )
        self.query_one("#activity-status", Static).update(
            f"[#38bdf8]Loaded {sc.id}[/] [#64748b]· {sc.title}[/]"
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
            self.query_one("#activity-status", Static).update("[#fb7185]Editor is empty.[/]")
            return
        self.query_one("#activity-status", Static).update(
            "[#38bdf8]Analyzing execution plan & HypoPG candidates…[/]"
        )
        self._run_analyze_worker(sql)

    def action_benchmark(self) -> None:
        sql = self.query_one("#sql-editor", TextArea).text.strip()
        if not sql:
            self.query_one("#activity-status", Static).update("[#fb7185]Editor is empty.[/]")
            return
        self.query_one("#activity-status", Static).update(
            "[#34d399]Running Before/After benchmark (1 warmup + 3 runs)…[/]"
        )
        self._run_benchmark_worker(sql)

    def action_audit(self) -> None:
        self.query_one("#activity-status", Static).update(
            "[#38bdf8]Auditing PostgreSQL catalog indexes…[/]"
        )
        self._run_audit_worker()

    @work(thread=True, exclusive=True)
    def _run_analyze_worker(self, sql: str) -> None:
        try:
            report = analyze_query(sql, dsn=self.dsn, use_hypopg=True)
            self.call_from_thread(self._apply_analysis, report)
        except (psycopg.Error, ValueError, RuntimeError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[#fb7185]Analyze failed: {exc}[/]",
            )

    @work(thread=True, exclusive=True)
    def _run_benchmark_worker(self, sql: str) -> None:
        try:
            norm_sql = " ".join(sql.split())
            matched = (
                get_scenario(self.active_scenario_id)
                if self.active_scenario_id
                and norm_sql == " ".join(get_scenario(self.active_scenario_id).sql.split())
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
                f"[#fb7185]Benchmark failed: {exc}[/]",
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
                f"[#fb7185]Audit failed: {exc}[/]",
            )

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[PlanNode | None]) -> None:
        if event.node.data is not None:
            self._render_node_inspector(event.node.data)

    def _render_node_inspector(self, node: PlanNode) -> None:
        share = (node.exclusive_time_ms / self._last_plan_total_ms) * 100.0
        q_err = node.q_error
        q_color = "#fb7185" if q_err >= 10.0 else ("#fbbf24" if q_err >= 3.0 else "#34d399")
        target = f" on [bold #f8fafc]{node.relation_name}[/]" if node.relation_name else ""
        idx = f" via [#38bdf8]{node.index_name}[/]" if node.index_name else ""

        lines = [
            (
                f"[bold #38bdf8]{node.node_type}[/]{target}{idx}  "
                f"[#475569]·[/]  Q-Error: [bold {q_color}]{q_err:.1f}x[/]  "
                f"[#475569]·[/]  Self share: [bold]{share:.1f}%[/]"
            ),
            (
                f"[#94a3b8]Cost:[/] {node.total_cost:,.1f}  [#475569]│[/]  "
                f"[#94a3b8]Time:[/] {node.inclusive_time_ms:.2f}ms total ({node.exclusive_time_ms:.2f}ms self)  [#475569]│[/]  "
                f"[#94a3b8]Rows:[/] {_compact_num(node.total_actual_rows)}/{_compact_num(node.plan_rows)}  [#475569]│[/]  "
                f"[#94a3b8]Buf:[/] {node.shared_hit_blocks:,} hit / {node.shared_read_blocks:,} read"
            ),
        ]
        details: list[str] = []
        if node.index_cond:
            details.append(f"[#34d399]Index Cond:[/] {_truncate(node.index_cond, 62)}")
        if node.filter:
            details.append(f"[#fbbf24]Filter:[/] {_truncate(node.filter, 62)}")
        if node.hash_cond:
            details.append(f"[#c084fc]Hash Cond:[/] {_truncate(node.hash_cond, 62)}")
        if node.sort_key:
            details.append(f"[#38bdf8]Sort Key:[/] {_truncate(', '.join(node.sort_key), 50)}")
        if node.rows_removed_by_filter:
            details.append(f"[#fb7185]Rows Removed:[/] {node.rows_removed_by_filter:,}")

        if details:
            lines.append("  [#475569]·[/]  ".join(details[:2]))
            if len(details) > 2:
                lines.append("  [#475569]·[/]  ".join(details[2:4]))
        else:
            lines.append("[#64748b]Use ↑ / ↓ arrows in Execution Plan tree to inspect any operator node.[/]")

        self.query_one("#node-inspector", Static).update("\n".join(lines))

    def _populate_plan_tree(self, plan: ExecutionPlan) -> None:
        tree: Tree[PlanNode | None] = self.query_one("#plan-tree", Tree)
        tree.clear()
        total_ms = max(plan.execution_time_ms or plan.root.inclusive_time_ms, 0.001)
        self._last_plan_total_ms = total_ms

        def _fmt(node: PlanNode) -> str:
            share = (node.exclusive_time_ms / total_ms) * 100.0 if plan.analyzed else 0.0
            color = "#fb7185" if share >= 40.0 else ("#fbbf24" if share >= 15.0 else "#34d399")
            filled = max(1, min(6, round(share / 100.0 * 6))) if share > 1.0 else 0
            bar = "█" * filled + "░" * (6 - filled)
            target = f" [#94a3b8]on[/] [bold #f8fafc]{node.relation_name}[/]" if node.relation_name else ""
            idx = f" [#38bdf8]({node.index_name})[/]" if node.index_name else ""
            return (
                f"[{color}]{bar}[/] [bold #f8fafc]{node.node_type}[/]{target}{idx}  "
                f"[{color}]{node.exclusive_time_ms:.1f}ms ({share:.0f}%)[/]  "
                f"[#64748b]rows {_compact_num(node.total_actual_rows)}/{_compact_num(node.plan_rows)}[/]"
            )

        hottest_tree_node = tree.root
        hottest_ms = plan.root.exclusive_time_ms

        def _add(parent: TreeNode[PlanNode | None], node: PlanNode) -> None:
            nonlocal hottest_tree_node, hottest_ms
            branch = parent.add(_fmt(node), data=node, expand=True)
            if node.exclusive_time_ms >= hottest_ms:
                hottest_ms = node.exclusive_time_ms
                hottest_tree_node = branch
            for child in node.children:
                _add(branch, child)

        tree.root.data = plan.root
        tree.root.set_label(_fmt(plan.root))
        tree.root.expand()
        for child in plan.root.children:
            _add(tree.root, child)

        if hottest_tree_node.data is not None:
            self.call_after_refresh(tree.move_cursor, hottest_tree_node)
            self._render_node_inspector(hottest_tree_node.data)

    def _apply_analysis(self, report: AnalysisReport) -> None:
        plan = report.plan
        exec_ms = f"{plan.execution_time_ms:.2f} ms" if plan.execution_time_ms else "n/a"
        exec_color = (
            "#fb7185"
            if (plan.execution_time_ms or 0.0) >= 50.0
            else ("#fbbf24" if (plan.execution_time_ms or 0.0) >= 10.0 else "#34d399")
        )
        self.query_one("#kpi-exec", Static).update(_kpi_markup("EXECUTION", exec_ms, exec_color))
        self.query_one("#kpi-cost", Static).update(
            _kpi_markup("PLAN COST", f"{plan.total_cost:,.1f}", "#38bdf8")
        )
        total_buf = plan.total_shared_hit_blocks + plan.total_shared_read_blocks
        self.query_one("#kpi-buf", Static).update(
            _kpi_markup("BUFFERS", f"{total_buf:,} blks", "#c084fc")
        )
        self.query_one("#kpi-diag", Static).update(
            _kpi_markup(
                "DIAGNOSTICS",
                f"{len(report.findings)} warn · {len(report.index_recommendations)} idx",
                "#fbbf24" if report.findings else "#34d399",
            )
        )
        self._populate_plan_tree(plan)

        log = self.query_one("#recos-log", RichLog)
        log.clear()

        if report.findings:
            log.write("[bold #38bdf8]▸ DIAGNOSTIC FINDINGS[/]")
            for f in report.findings:
                log.write(f"  {_sev_badge(f.severity)}  [bold #f8fafc]{f.rule_id}[/]  [#94a3b8]{f.message}[/]")
            log.write("")

        if report.rewrites or report.optimized_sql:
            log.write("[bold #fbbf24]▸ SQL REWRITES[/]")
            for rw in report.rewrites:
                log.write(f"  [bold #f8fafc]{rw.title}[/]  [#64748b]({rw.rule_id})[/]")
                log.write(f"  [#94a3b8]{rw.rationale}[/]")
                if rw.caveat:
                    log.write(f"  [#fbbf24]Note: {rw.caveat}[/]")
            if report.optimized_sql:
                log.write("")
                log.write(
                    Syntax(
                        _format_sql_display(report.optimized_sql),
                        "sql",
                        theme="one-dark",
                        background_color="#111827",
                        word_wrap=True,
                        padding=(0, 1),
                    )
                )
            log.write("")

        if report.index_recommendations:
            log.write("[bold #34d399]▸ INDEX RECOMMENDATIONS[/]")
            for rec in report.index_recommendations:
                badge = (
                    f"[bold #34d399]HypoPG -{rec.cost_reduction_pct:.1f}%[/]"
                    if rec.hypopg_validated
                    else "[#64748b]Unverified[/]"
                )
                log.write(f"  [bold #38bdf8]{rec.table}[/]  {badge}  [#94a3b8]{rec.rationale}[/]")
                log.write(
                    Syntax(
                        rec.concurrent_ddl,
                        "sql",
                        theme="one-dark",
                        background_color="#111827",
                        word_wrap=True,
                        padding=(0, 1),
                    )
                )

        if not (report.findings or report.rewrites or report.index_recommendations):
            log.write("[bold #34d399]✓ No critical issues or index recommendations for this query.[/]")

        log.scroll_home(animate=False)
        self.query_one("#activity-status", Static).update(
            f"[#34d399]✓ Analysis complete[/] [#64748b]· "
            f"{len(report.findings)} finding(s), {len(report.index_recommendations)} index rec(s)[/]"
        )

    def _apply_benchmark(self, res: BenchmarkResult) -> None:
        buf_drop = (
            ((res.buffers_before - res.buffers_after) / res.buffers_before) * 100.0
            if res.buffers_before > 0
            else 0.0
        )
        self.query_one("#bench-kpi-speedup", Static).update(
            _kpi_markup("SPEEDUP", f"{res.speedup:.2f}x", "#34d399" if res.speedup >= 1.5 else "#fbbf24")
        )
        self.query_one("#bench-kpi-buf", Static).update(
            _kpi_markup("BUFFERS", f"{-buf_drop:+.1f}%", "#38bdf8")
        )
        self.query_one("#bench-kpi-cost", Static).update(
            _kpi_markup("COST DROP", f"-{res.cost_reduction_pct:.1f}%", "#c084fc")
        )
        self.query_one("#bench-kpi-equiv", Static).update(
            _kpi_markup(
                "EQUIVALENCE",
                "✓ EXACT" if res.results_equivalent else "✕ MISMATCH",
                "#34d399" if res.results_equivalent else "#fb7185",
            )
        )

        table = self.query_one("#bench-table", DataTable)
        table.clear()
        eq_str = "OK (MD5 exact)" if res.results_equivalent else "MISMATCH"
        table.add_rows(
            [
                ("Median Time", f"{res.before.median_ms:.2f} ms", f"{res.after.median_ms:.2f} ms", f"{res.speedup:.2f}x"),
                ("P95 Time", f"{res.before.p95_ms:.2f} ms", f"{res.after.p95_ms:.2f} ms", "—"),
                ("Planner Cost", f"{res.before.total_cost:,.1f}", f"{res.after.total_cost:,.1f}", f"-{res.cost_reduction_pct:.1f}%"),
                ("Shared Buffers", f"{res.buffers_before:,}", f"{res.buffers_after:,}", eq_str),
                (
                    "Plan Summary",
                    _truncate(res.before.plan_summary, 28),
                    _truncate(res.after.plan_summary, 28),
                    f"{res.after.row_count:,} rows",
                ),
            ]
        )

        log = self.query_one("#bench-log", RichLog)
        log.clear()
        max_ms = max(res.before.median_ms, res.after.median_ms, 0.01)
        b_blocks = max(1, round((res.before.median_ms / max_ms) * 26))
        a_blocks = max(1, round((res.after.median_ms / max_ms) * 26))
        log.write("[bold #38bdf8]▸ LATENCY COMPARISON[/]")
        log.write(f"  [#94a3b8]Before[/]  [#fb7185]{'█' * b_blocks}[/]  [bold #f8fafc]{res.before.median_ms:.2f} ms[/]")
        log.write(f"  [#94a3b8]After [/]  [#34d399]{'█' * a_blocks}[/]  [bold #34d399]{res.after.median_ms:.2f} ms[/]  [#64748b]({res.speedup:.2f}x faster)[/]")
        log.write("")

        log.write("[bold #c084fc]▸ APPLIED ACTIONS[/]")
        if res.applied_actions:
            for action in res.applied_actions:
                log.write(f"  [#34d399]•[/] [#e2e8f0]{action}[/]")
        else:
            log.write("  [#64748b]• None (baseline plan kept)[/]")
        log.write(f"  [#64748b]Equivalence: {res.equivalence_note}[/]")

        if res.optimized_sql != res.original_sql:
            log.write("")
            log.write("[bold #34d399]▸ OPTIMIZED SQL EXECUTED[/]")
            log.write(
                Syntax(
                    _format_sql_display(res.optimized_sql),
                    "sql",
                    theme="one-dark",
                    background_color="#111827",
                    word_wrap=True,
                    padding=(0, 1),
                )
            )

        log.scroll_home(animate=False)
        self.query_one("#tabs", TabbedContent).active = "tab-bench"
        self.query_one("#activity-status", Static).update(
            f"[#34d399]✓ Benchmark complete[/] [#64748b]· {res.speedup:.2f}x "
            f"({res.before.median_ms:.2f}ms → {res.after.median_ms:.2f}ms)[/]"
        )

    def _apply_audit(self, findings: list[Finding]) -> None:
        counts = {
            "REDUNDANT_INDEX": sum(1 for f in findings if f.rule_id == "REDUNDANT_INDEX"),
            "UNUSED_INDEX": sum(1 for f in findings if f.rule_id == "UNUSED_INDEX"),
            "UNINDEXED_FOREIGN_KEY": sum(1 for f in findings if f.rule_id == "UNINDEXED_FOREIGN_KEY"),
        }
        self.query_one("#audit-kpi-redundant", Static).update(
            _kpi_markup("REDUNDANT", str(counts["REDUNDANT_INDEX"]), "#fbbf24" if counts["REDUNDANT_INDEX"] else "#34d399")
        )
        self.query_one("#audit-kpi-unused", Static).update(
            _kpi_markup("UNUSED", str(counts["UNUSED_INDEX"]), "#fbbf24" if counts["UNUSED_INDEX"] else "#34d399")
        )
        self.query_one("#audit-kpi-fk", Static).update(
            _kpi_markup("UNINDEXED FKS", str(counts["UNINDEXED_FOREIGN_KEY"]), "#fb7185" if counts["UNINDEXED_FOREIGN_KEY"] else "#34d399")
        )

        table = self.query_one("#audit-table", DataTable)
        table.clear()
        for f in findings:
            table.add_row(
                f.severity.upper(),
                f.rule_id,
                f.table or "—",
                _short_audit_action(f),
            )

        log = self.query_one("#audit-log", RichLog)
        log.clear()
        if findings:
            ddl_lines = [f.suggestion for f in findings if f.suggestion]
            if ddl_lines:
                log.write("[bold #38bdf8]▸ SUGGESTED PRODUCTION DDL[/]")
                log.write(
                    Syntax(
                        "\n".join(ddl_lines),
                        "sql",
                        theme="one-dark",
                        background_color="#111827",
                        word_wrap=True,
                        padding=(0, 1),
                    )
                )
            log.write("")
            for f in findings:
                log.write(f"{_sev_badge(f.severity)}  [bold #f8fafc]{f.table or 'schema'}[/] [#94a3b8]{f.message}[/]")
        else:
            log.write("[#34d399]✓ No redundant, unused, or unindexed FK issues found.[/]")

        log.scroll_home(animate=False)
        self.query_one("#tabs", TabbedContent).active = "tab-audit"
        self.query_one("#activity-status", Static).update(
            f"[#34d399]✓ Audit complete[/] [#64748b]· {len(findings)} catalog finding(s)[/]"
        )

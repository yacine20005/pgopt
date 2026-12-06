"""Interactive Textual terminal UI for pgopt (Pitch-Black OLED theme)."""

from __future__ import annotations

import re
from typing import ClassVar

import psycopg
from rich.markup import escape
from rich.style import Style
from rich.syntax import Syntax
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.reactive import reactive
from textual.theme import Theme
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
from pgopt.plan.parser import build_parallel_divisors, node_time_share, wall_exclusive_time_ms

OLED_THEME = Theme(
    name="oled-black",
    primary="#38bdf8",
    secondary="#a78bfa",
    accent="#38bdf8",
    success="#22c55e",
    warning="#f59e0b",
    error="#f43f5e",
    foreground="#f4f4f5",
    background="#000000",
    surface="#070709",
    panel="#0c0c10",
    dark=True,
)

PGOPT_EDITOR_THEME = TextAreaTheme(
    name="pgopt",
    base_style=Style(color="#f4f4f5", bgcolor="#000000"),
    gutter_style=Style(color="#52525b", bgcolor="#000000"),
    cursor_style=Style(color="#000000", bgcolor="#38bdf8"),
    cursor_line_style=Style(bgcolor="#0a0a0f"),
    cursor_line_gutter_style=Style(color="#38bdf8", bgcolor="#0a0a0f", bold=True),
    bracket_matching_style=Style(color="#38bdf8", bgcolor="#0c1929", bold=True),
    selection_style=Style(bgcolor="#0c1929"),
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

    def _replace(match: re.Match[str]) -> str:
        prefix = stripped[: match.start()]
        if prefix.count("(") != prefix.count(")") or prefix.count("'") % 2 != 0:
            return match.group(0)
        return "\n"

    return _CLAUSE_RE.sub(_replace, stripped)


def _signed_pct(delta: float) -> str:
    """Format a relative percentage delta with explicit sign and no '-0.0%'."""
    return "0.0%" if abs(delta) < 0.05 else f"{delta:+.1f}%"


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


def _kpi_markup(label: str, value: str, color: str = "#f4f4f5") -> str:
    return f"[#71717a]{label}[/]\n[bold {color}]{value}[/]"


def _sev_badge(severity: str) -> str:
    sev = severity.upper()
    colors = {"HIGH": "#f43f5e", "MEDIUM": "#f59e0b", "LOW": "#38bdf8"}
    color = colors.get(sev, "#a1a1aa")
    return f"[bold {color}]{sev}[/]"


def _sql_block(sql: str) -> Syntax:
    return Syntax(
        sql,
        "sql",
        theme="one-dark",
        background_color="#09090d",
        word_wrap=True,
        padding=(0, 1),
    )


def _short_audit_action(finding: Finding) -> str:
    """Summarize audit DDL into a compact column-friendly action label."""
    s = (finding.suggestion or "").strip()
    if s.upper().startswith("DROP INDEX"):
        target = s.split()[-1].rstrip(";")
        return f"DROP {target}"
    match = re.search(
        r'ON\s+(?:(?:"[^"]+"|[\w]+)\.)?(?:"[^"]+"|[\w]+)\s*(\([^)]+\))',
        s,
        re.IGNORECASE,
    )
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
        Binding("ctrl+a", "audit", "Audit"),
        Binding("ctrl+l", "apply_rewrite", "Apply Rewrite", priority=True),
        Binding("f1", "show_tab('tab-plan')", "Plan", show=False),
        Binding("f2", "show_tab('tab-recos')", "Recs", show=False),
        Binding("f3", "show_tab('tab-bench')", "Bench", show=False),
        Binding("f4", "show_tab('tab-audit')", "Audit", show=False),
        Binding("ctrl+q", "quit", "Quit"),
    ]

    busy: reactive[bool] = reactive(False)

    def __init__(self, dsn: str | None = None, initial_scenario: str | None = None) -> None:
        super().__init__()
        self.dsn = dsn
        self.initial_scenario = initial_scenario or "S02"
        self.active_scenario_id: str | None = self.initial_scenario
        self._last_plan_total_ms: float = 0.001
        self._last_plan_analyzed: bool = True
        self._node_divisors: dict[int, int] = {}
        self._last_optimized_sql: str | None = None

    def compose(self) -> ComposeResult:
        scenario = get_scenario(self.initial_scenario)
        options = [(f"{s.id} — {s.title}", s.id) for s in SCENARIOS]

        with Horizontal(id="topbar"):
            yield Static(
                "[bold #38bdf8]◆ pgopt[/]  [#27272a]│[/]  [#a1a1aa]PostgreSQL Query Optimizer[/]",
                id="brand",
            )
            yield Static("[#71717a]● Connecting…[/]", id="status-badge")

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
                        f"[bold #38bdf8]{escape(scenario.category)}[/] [#3f3f46]·[/] {escape(scenario.description)}",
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
                    "[#71717a]Ready · Ctrl+R analyze · Ctrl+B bench · F1-F4 tabs[/]",
                    id="activity-status",
                )

            with Vertical(id="right-pane"), TabbedContent(id="tabs"):
                with TabPane("1 Plan", id="tab-plan"):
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
                        "[#71717a]Run Analyze (Ctrl+R) to inspect plan nodes, timings, and predicates.[/]",
                        id="node-inspector",
                    )

                with TabPane("2 Recommendations", id="tab-recos"):
                    yield RichLog(id="recos-log", wrap=True, markup=True, auto_scroll=False, min_width=0)

                with TabPane("3 Before / After", id="tab-bench"):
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
                    yield RichLog(id="bench-log", wrap=True, markup=True, auto_scroll=False, min_width=0)

                with TabPane("4 Index Audit", id="tab-audit"):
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
                    yield RichLog(id="audit-log", wrap=True, markup=True, auto_scroll=False, min_width=0)
        yield Footer()

    def on_mount(self) -> None:
        self.register_theme(OLED_THEME)
        self.theme = "oled-black"

        self.query_one("#scenario-box").border_title = "Scenario"
        editor = self.query_one("#sql-editor", TextArea)
        editor.border_title = "SQL Query"
        editor.register_theme(PGOPT_EDITOR_THEME)
        editor.theme = "pgopt"
        self._update_editor_subtitle()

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

    def watch_busy(self, is_busy: bool) -> None:
        if not self.is_mounted:
            return
        for btn_id in ("#btn-analyze", "#btn-bench", "#btn-audit"):
            self.query_one(btn_id, Button).disabled = is_busy

    def _update_editor_subtitle(self) -> None:
        editor = self.query_one("#sql-editor", TextArea)
        text = editor.text
        lines = len(text.splitlines()) if text else 0
        tag = "custom"
        if self.active_scenario_id:
            sc_norm = " ".join(get_scenario(self.active_scenario_id).sql.split())
            if " ".join(text.split()) == sc_norm:
                tag = self.active_scenario_id
        editor.border_subtitle = f"{lines} lines · {tag}"

    @work(thread=True)
    def _check_connection(self) -> None:
        try:
            with connect(self.dsn) as conn:
                hyp_on = has_hypopg(conn)
                pg_major = conn.info.server_version // 10000
                port = conn.info.port
            hyp_badge = "[#22c55e]HypoPG ON[/]" if hyp_on else "[#f59e0b]HypoPG OFF[/]"
            badge = (
                f"[#22c55e]● PG {pg_major}[/]  [#27272a]·[/]  {hyp_badge}  "
                f"[#27272a]·[/]  [#71717a]:{port}[/]"
            )
        except (psycopg.Error, OSError) as exc:
            badge = f"[#f43f5e]● Disconnected: {escape(_truncate(str(exc), 40))}[/]"
        self.call_from_thread(self.query_one("#status-badge", Static).update, badge)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.value == Select.BLANK:
            return
        sc = get_scenario(str(event.value))
        self.active_scenario_id = sc.id
        self._last_optimized_sql = None
        self.query_one("#sql-editor", TextArea).load_text(_format_sql_display(sc.sql))
        self._update_editor_subtitle()
        self.query_one("#scenario-desc", Static).update(
            f"[bold #38bdf8]{escape(sc.category)}[/] [#3f3f46]·[/] {escape(sc.description)}"
        )
        self.query_one("#activity-status", Static).update(
            f"[#38bdf8]Loaded {escape(sc.id)}[/] [#71717a]· {escape(sc.title)}[/]"
        )

    def on_text_area_changed(self, _event: TextArea.Changed) -> None:
        self._update_editor_subtitle()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-analyze":
            self.action_analyze()
        elif event.button.id == "btn-bench":
            self.action_benchmark()
        elif event.button.id == "btn-audit":
            self.action_audit()

    def action_show_tab(self, tab_id: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab_id

    def action_apply_rewrite(self) -> None:
        if not self._last_optimized_sql:
            self.query_one("#activity-status", Static).update(
                "[#71717a]No auto-rewrite available — run Analyze on a rewritable query first.[/]"
            )
            return
        editor = self.query_one("#sql-editor", TextArea)
        editor.load_text(_format_sql_display(self._last_optimized_sql))
        self._update_editor_subtitle()
        self.query_one("#activity-status", Static).update(
            "[#22c55e]✓ Rewritten SQL loaded into editor[/] [#71717a]· press Ctrl+R to re-analyze[/]"
        )

    def _set_busy(self, is_busy: bool) -> None:
        self.busy = is_busy

    def action_analyze(self) -> None:
        if self.busy:
            self.query_one("#activity-status", Static).update(
                "[#f59e0b]Operation in progress — please wait.[/]"
            )
            return
        sql = self.query_one("#sql-editor", TextArea).text.strip()
        if not sql:
            self.query_one("#activity-status", Static).update("[#f43f5e]Editor is empty.[/]")
            return
        self.busy = True
        self.query_one("#activity-status", Static).update(
            "[#38bdf8]Analyzing execution plan & HypoPG candidates…[/]"
        )
        self._run_analyze_worker(sql)

    def action_benchmark(self) -> None:
        if self.busy:
            self.query_one("#activity-status", Static).update(
                "[#f59e0b]Operation in progress — please wait.[/]"
            )
            return
        sql = self.query_one("#sql-editor", TextArea).text.strip()
        if not sql:
            self.query_one("#activity-status", Static).update("[#f43f5e]Editor is empty.[/]")
            return
        self.busy = True
        scenario_id = self.active_scenario_id
        self.query_one("#activity-status", Static).update(
            "[#22c55e]Running Before/After benchmark (1 warmup + 3 runs)…[/]"
        )
        self._run_benchmark_worker(sql, scenario_id)

    def action_audit(self) -> None:
        if self.busy:
            self.query_one("#activity-status", Static).update(
                "[#f59e0b]Operation in progress — please wait.[/]"
            )
            return
        self.busy = True
        self.query_one("#activity-status", Static).update(
            "[#38bdf8]Auditing PostgreSQL catalog indexes…[/]"
        )
        self._run_audit_worker()

    @work(thread=True)
    def _run_analyze_worker(self, sql: str) -> None:
        try:
            report = analyze_query(sql, dsn=self.dsn, use_hypopg=True)
            self.call_from_thread(self._apply_analysis, report)
        except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[#f43f5e]Analyze failed: {escape(str(exc))}[/]",
            )
        finally:
            self.call_from_thread(self._set_busy, False)

    @work(thread=True)
    def _run_benchmark_worker(self, sql: str, scenario_id: str | None) -> None:
        try:
            norm_sql = " ".join(sql.split())
            matched = (
                get_scenario(scenario_id)
                if scenario_id
                and norm_sql == " ".join(get_scenario(scenario_id).sql.split())
                else None
            )
            if matched is not None:
                result = benchmark_scenario(matched, dsn=self.dsn, runs=3, warmup=1)
            else:
                result = benchmark_query(sql, dsn=self.dsn, runs=3, warmup=1)
            self.call_from_thread(self._apply_benchmark, result)
        except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[#f43f5e]Benchmark failed: {escape(str(exc))}[/]",
            )
        finally:
            self.call_from_thread(self._set_busy, False)

    @work(thread=True)
    def _run_audit_worker(self) -> None:
        try:
            with connect(self.dsn) as conn:
                findings = audit_indexes(conn)
            self.call_from_thread(self._apply_audit, findings)
        except (psycopg.Error, ValueError, RuntimeError, OSError) as exc:
            self.call_from_thread(
                self.query_one("#activity-status", Static).update,
                f"[#f43f5e]Audit failed: {escape(str(exc))}[/]",
            )
        finally:
            self.call_from_thread(self._set_busy, False)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[PlanNode | None]) -> None:
        if event.node.data is not None:
            self._render_node_inspector(event.node.data)

    def _render_node_inspector(self, node: PlanNode) -> None:
        div = self._node_divisors.get(id(node), 1)
        eff = max(1, min(node.actual_loops, div)) if div > 1 else 1
        wall_total_ms = node.inclusive_time_ms / eff
        wall_self_ms = wall_exclusive_time_ms(node, div)
        share, _ = node_time_share(
            node, self._last_plan_total_ms, self._last_plan_analyzed, div
        )
        q_err = node.q_error
        q_color = "#f43f5e" if q_err >= 10.0 else ("#f59e0b" if q_err >= 3.0 else "#22c55e")
        target = f" on [bold #ffffff]{escape(node.relation_name)}[/]" if node.relation_name else ""
        idx = f" via [#38bdf8]{escape(node.index_name)}[/]" if node.index_name else ""

        lines = [
            (
                f"[bold #38bdf8]{escape(node.node_type)}[/]{target}{idx}  "
                f"[#3f3f46]·[/]  Q-Error: [bold {q_color}]{q_err:.1f}x[/]  "
                f"[#3f3f46]·[/]  Self share: [bold #ffffff]{share:.1f}%[/]"
            ),
            (
                f"[#a1a1aa]Cost:[/] {node.total_cost:,.1f}  [#27272a]│[/]  "
                f"[#a1a1aa]Time:[/] {wall_total_ms:.2f}ms total ({wall_self_ms:.2f}ms self)  [#27272a]│[/]  "
                f"[#a1a1aa]Rows:[/] {_compact_num(node.total_actual_rows)}/{_compact_num(node.plan_rows)}  [#27272a]│[/]  "
                f"[#a1a1aa]Buf:[/] {node.shared_hit_blocks:,} hit / {node.shared_read_blocks:,} read"
            ),
        ]
        details: list[str] = []
        if node.index_cond:
            details.append(f"[#22c55e]Index Cond:[/] {escape(_truncate(node.index_cond, 62))}")
        if node.filter:
            details.append(f"[#f59e0b]Filter:[/] {escape(_truncate(node.filter, 62))}")
        if node.hash_cond:
            details.append(f"[#a78bfa]Hash Cond:[/] {escape(_truncate(node.hash_cond, 62))}")
        if node.sort_key:
            details.append(f"[#38bdf8]Sort Key:[/] {escape(_truncate(', '.join(node.sort_key), 50))}")
        if node.rows_removed_by_filter:
            details.append(f"[#f43f5e]Rows Removed:[/] {node.rows_removed_by_filter:,}")

        if details:
            lines.append("  [#3f3f46]·[/]  ".join(details[:2]))
            if len(details) > 2:
                lines.append("  [#3f3f46]·[/]  ".join(details[2:4]))
        else:
            lines.append("[#71717a]Use ↑ / ↓ arrows in Execution Plan tree to inspect any operator node.[/]")

        self.query_one("#node-inspector", Static).update("\n".join(lines))

    def _populate_plan_tree(self, plan: ExecutionPlan) -> None:
        tree: Tree[PlanNode | None] = self.query_one("#plan-tree", Tree)
        tree.clear()
        total_ms = max(plan.execution_time_ms or plan.root.inclusive_time_ms, 0.001)
        self._last_plan_total_ms = total_ms
        self._last_plan_analyzed = plan.analyzed
        self._node_divisors = build_parallel_divisors(plan.root)

        def _fmt(node: PlanNode) -> str:
            div = self._node_divisors.get(id(node), 1)
            self_ms = wall_exclusive_time_ms(node, div)
            share, tier = node_time_share(node, total_ms, plan.analyzed, div)
            color = {"high": "#f43f5e", "medium": "#f59e0b", "low": "#22c55e"}[tier]
            filled = max(1, min(6, round(share / 100.0 * 6))) if share > 1.0 else 0
            bar = "█" * filled + "░" * (6 - filled)
            target = (
                f" [#a1a1aa]on[/] [bold #ffffff]{escape(node.relation_name)}[/]"
                if node.relation_name
                else ""
            )
            idx = f" [#38bdf8]({escape(node.index_name)})[/]" if node.index_name else ""
            return (
                f"[{color}]{bar}[/] [bold #f4f4f5]{escape(node.node_type)}[/]{target}{idx}  "
                f"[{color}]{self_ms:.1f}ms ({share:.0f}%)[/]  "
                f"[#71717a]rows {_compact_num(node.total_actual_rows)}/{_compact_num(node.plan_rows)}[/]"
            )

        hottest_tree_node = tree.root
        hottest_ms = wall_exclusive_time_ms(plan.root, self._node_divisors.get(id(plan.root), 1))

        def _add(parent: TreeNode[PlanNode | None], node: PlanNode) -> None:
            nonlocal hottest_tree_node, hottest_ms
            branch = parent.add(_fmt(node), data=node, expand=True)
            self_ms = wall_exclusive_time_ms(node, self._node_divisors.get(id(node), 1))
            if self_ms >= hottest_ms:
                hottest_ms = self_ms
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
        self._last_optimized_sql = report.optimized_sql
        plan = report.plan
        exec_ms = f"{plan.execution_time_ms:.2f} ms" if plan.execution_time_ms is not None else "n/a"
        exec_color = (
            "#f43f5e"
            if (plan.execution_time_ms or 0.0) >= 50.0
            else ("#f59e0b" if (plan.execution_time_ms or 0.0) >= 10.0 else "#22c55e")
        )
        self.query_one("#kpi-exec", Static).update(_kpi_markup("EXECUTION", exec_ms, exec_color))
        self.query_one("#kpi-cost", Static).update(
            _kpi_markup("PLAN COST", f"{plan.total_cost:,.1f}", "#38bdf8")
        )
        total_buf = plan.total_shared_hit_blocks + plan.total_shared_read_blocks
        self.query_one("#kpi-buf", Static).update(
            _kpi_markup("BUFFERS", f"{total_buf:,} blks", "#a78bfa")
        )
        self.query_one("#kpi-diag", Static).update(
            _kpi_markup(
                "DIAGNOSTICS",
                f"{len(report.findings)} warn · {len(report.index_recommendations)} idx",
                "#f59e0b" if report.findings else "#22c55e",
            )
        )
        self._populate_plan_tree(plan)

        log = self.query_one("#recos-log", RichLog)
        log.clear()

        if report.findings:
            log.write("[bold #38bdf8]▸ DIAGNOSTIC FINDINGS[/]")
            for f in report.findings:
                log.write(
                    f"  {_sev_badge(f.severity)}  [bold #f4f4f5]{escape(f.rule_id)}[/]  "
                    f"[#a1a1aa]{escape(f.message)}[/]"
                )
            log.write("")

        if report.rewrites or report.optimized_sql:
            log.write("[bold #f59e0b]▸ SQL REWRITES[/]")
            for rw in report.rewrites:
                log.write(
                    f"  [bold #ffffff]{escape(rw.title)}[/]  [#71717a]({escape(rw.rule_id)})[/]"
                )
                log.write(f"  [#a1a1aa]{escape(rw.rationale)}[/]")
                if rw.caveat:
                    log.write(f"  [#f59e0b]Note: {escape(rw.caveat)}[/]")
            if report.optimized_sql:
                log.write("")
                log.write(_sql_block(_format_sql_display(report.optimized_sql)))
                log.write("  [#71717a]Tip: press Ctrl+L to load rewritten SQL into editor.[/]")
            log.write("")

        if report.index_recommendations:
            log.write("[bold #22c55e]▸ INDEX RECOMMENDATIONS[/]")
            for rec in report.index_recommendations:
                badge = (
                    f"[bold #22c55e]HypoPG -{rec.cost_reduction_pct:.1f}%[/]"
                    if rec.hypopg_validated
                    else "[#71717a]Unverified[/]"
                )
                log.write(
                    f"  [bold #38bdf8]{escape(rec.table)}[/]  {badge}  "
                    f"[#a1a1aa]{escape(rec.rationale)}[/]"
                )
                log.write(_sql_block(rec.concurrent_ddl))

        if not (report.findings or report.rewrites or report.index_recommendations):
            log.write("[bold #22c55e]✓ No critical issues or index recommendations for this query.[/]")

        log.scroll_home(animate=False)
        self.query_one("#activity-status", Static).update(
            f"[#22c55e]✓ Analysis complete[/] [#71717a]· "
            f"{len(report.findings)} finding(s), {len(report.index_recommendations)} index rec(s)[/]"
        )

    def _apply_benchmark(self, res: BenchmarkResult) -> None:
        buf_drop = (
            ((res.buffers_before - res.buffers_after) / res.buffers_before) * 100.0
            if res.buffers_before > 0
            else 0.0
        )
        buf_delta_str = _signed_pct(-buf_drop)
        cost_delta_str = _signed_pct(-res.cost_reduction_pct)
        self.query_one("#bench-kpi-speedup", Static).update(
            _kpi_markup("SPEEDUP", f"{res.speedup:.2f}x", "#22c55e" if res.speedup >= 1.5 else "#f59e0b")
        )
        self.query_one("#bench-kpi-buf", Static).update(
            _kpi_markup("BUFFERS", buf_delta_str, "#38bdf8")
        )
        self.query_one("#bench-kpi-cost", Static).update(
            _kpi_markup("COST DROP", cost_delta_str, "#a78bfa")
        )
        self.query_one("#bench-kpi-equiv", Static).update(
            _kpi_markup(
                "EQUIVALENCE",
                "✓ EXACT" if res.results_equivalent else "✕ MISMATCH",
                "#22c55e" if res.results_equivalent else "#f43f5e",
            )
        )

        table = self.query_one("#bench-table", DataTable)
        table.clear()
        table.add_rows(
            [
                ("Median Time", f"{res.before.median_ms:.2f} ms", f"{res.after.median_ms:.2f} ms", f"{res.speedup:.2f}x"),
                ("P95 Time", f"{res.before.p95_ms:.2f} ms", f"{res.after.p95_ms:.2f} ms", "—"),
                ("Planner Cost", f"{res.before.total_cost:,.1f}", f"{res.after.total_cost:,.1f}", cost_delta_str),
                ("Shared Buffers", f"{res.buffers_before:,}", f"{res.buffers_after:,}", buf_delta_str),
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
        log.write(f"  [#a1a1aa]Before[/]  [#f43f5e]{'█' * b_blocks}[/]  [bold #ffffff]{res.before.median_ms:.2f} ms[/]")
        log.write(f"  [#a1a1aa]After [/]  [#22c55e]{'█' * a_blocks}[/]  [bold #22c55e]{res.after.median_ms:.2f} ms[/]  [#71717a]({res.speedup:.2f}x faster)[/]")
        log.write("")

        log.write("[bold #a78bfa]▸ APPLIED ACTIONS[/]")
        if res.applied_actions:
            for action in res.applied_actions:
                log.write(f"  [#22c55e]•[/] [#f4f4f5]{escape(action)}[/]")
        else:
            log.write("  [#71717a]• None (baseline plan kept)[/]")
        log.write(f"  [#71717a]Equivalence: {escape(res.equivalence_note)}[/]")

        if res.optimized_sql != res.original_sql:
            log.write("")
            log.write("[bold #22c55e]▸ OPTIMIZED SQL EXECUTED[/]")
            log.write(_sql_block(_format_sql_display(res.optimized_sql)))

        log.scroll_home(animate=False)
        self.query_one("#tabs", TabbedContent).active = "tab-bench"
        self.query_one("#activity-status", Static).update(
            f"[#22c55e]✓ Benchmark complete[/] [#71717a]· {res.speedup:.2f}x "
            f"({res.before.median_ms:.2f}ms → {res.after.median_ms:.2f}ms)[/]"
        )

    def _apply_audit(self, findings: list[Finding]) -> None:
        counts = {
            "REDUNDANT_INDEX": sum(1 for f in findings if f.rule_id == "REDUNDANT_INDEX"),
            "UNUSED_INDEX": sum(1 for f in findings if f.rule_id == "UNUSED_INDEX"),
            "UNINDEXED_FOREIGN_KEY": sum(1 for f in findings if f.rule_id == "UNINDEXED_FOREIGN_KEY"),
        }
        self.query_one("#audit-kpi-redundant", Static).update(
            _kpi_markup("REDUNDANT", str(counts["REDUNDANT_INDEX"]), "#f59e0b" if counts["REDUNDANT_INDEX"] else "#22c55e")
        )
        self.query_one("#audit-kpi-unused", Static).update(
            _kpi_markup("UNUSED", str(counts["UNUSED_INDEX"]), "#f59e0b" if counts["UNUSED_INDEX"] else "#22c55e")
        )
        self.query_one("#audit-kpi-fk", Static).update(
            _kpi_markup("UNINDEXED FKS", str(counts["UNINDEXED_FOREIGN_KEY"]), "#f43f5e" if counts["UNINDEXED_FOREIGN_KEY"] else "#22c55e")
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
                log.write(_sql_block("\n".join(ddl_lines)))
            log.write("")
            for f in findings:
                log.write(
                    f"{_sev_badge(f.severity)}  [bold #ffffff]{escape(f.table or 'schema')}[/] "
                    f"[#a1a1aa]{escape(f.message)}[/]"
                )
        else:
            log.write("[#22c55e]✓ No redundant, unused, or unindexed FK issues found.[/]")

        log.scroll_home(animate=False)
        self.query_one("#tabs", TabbedContent).active = "tab-audit"
        self.query_one("#activity-status", Static).update(
            f"[#22c55e]✓ Audit complete[/] [#71717a]· {len(findings)} catalog finding(s)[/]"
        )

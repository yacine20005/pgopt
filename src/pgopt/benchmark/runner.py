"""Before/After benchmark runner with semantic equivalence check and automatic cleanup."""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import asdict
from pathlib import Path
from typing import Any

import psycopg
import sqlglot
from psycopg import sql as pg_sql
from sqlglot import exp
from sqlglot.errors import ParseError

from pgopt.analyzer import analyze_query
from pgopt.catalog.inspector import audit_indexes
from pgopt.dataset.scenarios import SCENARIOS, Scenario
from pgopt.db import _validate_single_statement, connect, explain_query
from pgopt.models import BenchmarkResult, ExecutionPlan, Finding, RunMetrics
from pgopt.plan.parser import parse_explain_json

_SCAN_JOIN_TYPES = (
    "Seq Scan",
    "Index Only Scan",
    "Index Scan",
    "Bitmap Heap Scan",
    "Hash Join",
    "Merge Join",
    "Nested Loop",
)


def _summarize_plan(plan: ExecutionPlan) -> str:
    ops: list[str] = []
    for node in plan.root.walk():
        if node.node_type in _SCAN_JOIN_TYPES:
            label = f"{node.node_type}({node.relation_name})" if node.relation_name else node.node_type
            if label not in ops:
                ops.append(label)
    if ops:
        return " -> ".join(ops[:3])
    return plan.root.node_type


def _has_top_level_order(sql: str) -> bool:
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except ParseError as exc:
        raise ValueError(f"Invalid SQL syntax: {exc}") from exc
    return isinstance(tree, exp.Query) and tree.args.get("order") is not None


_PG_IDENT_PATTERN = r'(?:"((?:[^"]|"")+)"|([a-zA-Z0-9_]+))'


def _unquote_ident(quoted: str | None, plain: str | None) -> str:
    """Return the unescaped identifier from either a quoted or unquoted regex capture."""
    return quoted.replace('""', '"') if quoted is not None else (plain or "")


def _result_fingerprint(conn: psycopg.Connection, sql: str, *, ordered: bool) -> tuple[int, str]:
    """Compute (row_count, md5_hash) of a query result inside a READ ONLY transaction."""
    stmt = _validate_single_statement(sql)
    if ordered:
        fp_sql = (
            "SELECT count(*), COALESCE(md5(string_agg(h, '' ORDER BY rn)), 'empty') "
            f"FROM (SELECT row_number() OVER () AS rn, md5(t::text) AS h FROM (\n{stmt}\n) AS t) AS s;"
        )
    else:
        fp_sql = (
            "SELECT count(*), COALESCE(md5(string_agg(h, '' ORDER BY h)), 'empty') "
            f"FROM (SELECT md5(t::text) AS h FROM (\n{stmt}\n) AS t) AS s;"
        )

    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL TRANSACTION READ ONLY;")
            cur.execute("SET LOCAL statement_timeout = 30000;")
            cur.execute(fp_sql)
            row = cur.fetchone()
    finally:
        conn.rollback()

    return (int(row[0]), str(row[1])) if row else (0, "empty")


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Return the nearest-rank percentile from a non-empty sorted list."""
    idx = max(0, min(len(sorted_values) - 1, math.ceil(pct * len(sorted_values)) - 1))
    return sorted_values[idx]


def _measure_query(
    conn: psycopg.Connection,
    sql: str,
    *,
    warmup: int = 1,
    runs: int = 5,
    ordered: bool = False,
) -> tuple[RunMetrics, ExecutionPlan, str]:
    """Run warmup + N EXPLAIN ANALYZE iterations and compute latency/I/O metrics."""
    for _ in range(max(warmup, 0)):
        explain_query(conn, sql, analyze=True, buffers=True)

    plans: list[ExecutionPlan] = []
    times: list[float] = []
    for _ in range(max(runs, 1)):
        plan = parse_explain_json(explain_query(conn, sql, analyze=True, buffers=True))
        plans.append(plan)
        times.append(plan.execution_time_ms if plan.execution_time_ms is not None else 0.0)

    median_ms = statistics.median(times)
    sorted_times = sorted(times)
    rep_plan = min(
        plans,
        key=lambda p: abs((p.execution_time_ms or 0.0) - median_ms),
    )

    row_count, fp_hash = _result_fingerprint(conn, sql, ordered=ordered)
    metrics = RunMetrics(
        median_ms=round(median_ms, 3),
        p95_ms=round(_percentile(sorted_times, 0.95), 3),
        min_ms=round(sorted_times[0], 3),
        total_cost=round(rep_plan.total_cost, 2),
        shared_hit_blocks=rep_plan.total_shared_hit_blocks,
        shared_read_blocks=rep_plan.total_shared_read_blocks,
        row_count=row_count,
        plan_summary=_summarize_plan(rep_plan),
    )
    return metrics, rep_plan, fp_hash


def _pg_ident(schema: str, name: str) -> pg_sql.Composable:
    """Return a qualified pg_sql.Identifier when schema is not public."""
    if schema and schema != "public":
        return pg_sql.Identifier(schema, name)
    return pg_sql.Identifier(name)


def _make_temp_index_ddl(ddl: str, seq: int) -> tuple[str, str]:
    """Rewrite CREATE INDEX <name> to a unique temporary pgopt_bench_<seq>_<name>."""
    match = re.match(rf"^\s*CREATE\s+INDEX\s+{_PG_IDENT_PATTERN}\s+ON\s+(.+)$", ddl, re.IGNORECASE)
    if not match:
        raise ValueError(f"Unsupported CREATE INDEX DDL: {ddl}")
    quoted_name, unquoted_name, rest = match.groups()
    raw_name = _unquote_ident(quoted_name, unquoted_name)
    safe_suffix = re.sub(r"[^a-zA-Z0-9_]+", "_", raw_name).strip("_").lower() or "idx"
    temp_name = f"pgopt_bench_{seq}_{safe_suffix}"[:63]
    return temp_name, f"CREATE INDEX {temp_name} ON {rest}"


def _build_benchmark_result(
    *,
    scenario_id: str | None,
    title: str,
    category: str,
    original_sql: str,
    optimized_sql: str,
    applied_actions: list[str],
    before: RunMetrics,
    before_plan: ExecutionPlan,
    before_hash: str,
    after: RunMetrics,
    after_plan: ExecutionPlan,
    after_hash: str,
) -> BenchmarkResult:
    speedup = round(before.median_ms / max(after.median_ms, 0.001), 2)
    cost_red = (
        round(((before.total_cost - after.total_cost) / before.total_cost) * 100.0, 2)
        if before.total_cost > 0
        else 0.0
    )
    buf_before = before.shared_hit_blocks + before.shared_read_blocks
    buf_after = after.shared_hit_blocks + after.shared_read_blocks

    equivalent = before.row_count == after.row_count and before_hash == after_hash
    if equivalent:
        eq_note = f"Exact match ({after.row_count} rows, md5={after_hash[:10]})."
    else:
        eq_note = (
            f"Mismatch: before=({before.row_count} rows, {before_hash[:10]}) vs "
            f"after=({after.row_count} rows, {after_hash[:10]})."
        )

    return BenchmarkResult(
        scenario_id=scenario_id,
        title=title,
        category=category,
        original_sql=original_sql,
        optimized_sql=optimized_sql,
        applied_actions=tuple(applied_actions),
        before=before,
        after=after,
        speedup=speedup,
        cost_reduction_pct=cost_red,
        buffers_before=buf_before,
        buffers_after=buf_after,
        results_equivalent=equivalent,
        equivalence_note=eq_note,
        before_plan=before_plan,
        after_plan=after_plan,
    )


def benchmark_query(
    sql: str,
    *,
    dsn: str | None = None,
    runs: int = 5,
    warmup: int = 1,
    scenario_id: str | None = None,
    title: str = "Ad-hoc query",
    category: str = "ad_hoc",
    apply_indexes: bool = True,
    apply_rewrites: bool = True,
    apply_analyze: bool = True,
) -> BenchmarkResult:
    """Measure Before/After performance, verify equivalence, and clean up temp indexes."""
    report = analyze_query(sql, dsn=dsn, use_hypopg=True, analyze_runtime=True)
    ordered = _has_top_level_order(sql)
    target_sql = report.optimized_sql if (apply_rewrites and report.optimized_sql) else sql
    applied_actions: list[str] = []
    if apply_rewrites and report.optimized_sql:
        applied_actions.extend(f"Rewrite: {r.rule_id}" for r in report.rewrites if r.auto_apply)

    with connect(dsn) as ro_conn:
        before, before_plan, before_hash = _measure_query(
            ro_conn, sql, warmup=warmup, runs=runs, ordered=ordered
        )

    # Select at most top-1 recommended index per table to keep benchmark clean and fair.
    chosen_indexes = []
    seen_tables: set[tuple[str, str]] = set()
    if apply_indexes:
        for rec in report.index_recommendations:
            key = (rec.schema, rec.table)
            if key not in seen_tables:
                seen_tables.add(key)
                chosen_indexes.append(rec)

    stale_tables: list[str] = []
    if apply_analyze:
        for finding in report.findings:
            if (
                finding.rule_id == "CARDINALITY_MISESTIMATION"
                and finding.table
                and finding.table not in stale_tables
            ):
                stale_tables.append(finding.table)

    schema_by_table = {
        t.name: t.db
        for t in sqlglot.parse_one(sql, read="postgres").find_all(exp.Table)
        if t.name and t.db
    }
    temp_indexes: list[tuple[str, str]] = []
    with connect(dsn, autocommit=True) as admin_conn:
        try:
            with admin_conn.cursor() as cur:
                for seq, rec in enumerate(chosen_indexes, start=1):
                    t_name, t_ddl = _make_temp_index_ddl(rec.ddl, seq)
                    temp_indexes.append((rec.schema, t_name))
                    cur.execute(
                        pg_sql.SQL("DROP INDEX IF EXISTS {};").format(
                            _pg_ident(rec.schema, t_name)
                        )
                    )
                    cur.execute(t_ddl)
                    applied_actions.append(rec.ddl)

                analyze_targets = sorted(
                    seen_tables | {(schema_by_table.get(tbl, "public"), tbl) for tbl in stale_tables}
                )
                for sch, tbl in analyze_targets:
                    cur.execute(pg_sql.SQL("ANALYZE {};").format(_pg_ident(sch, tbl)))
                for tbl in stale_tables:
                    applied_actions.append(f"ANALYZE {tbl};")

            with connect(dsn) as ro_conn:
                after, after_plan, after_hash = _measure_query(
                    ro_conn, target_sql, warmup=warmup, runs=runs, ordered=ordered
                )
        finally:
            with admin_conn.cursor() as cur:
                for sch, t_name in temp_indexes:
                    cur.execute(
                        pg_sql.SQL("DROP INDEX IF EXISTS {};").format(_pg_ident(sch, t_name))
                    )

    return _build_benchmark_result(
        scenario_id=scenario_id,
        title=title,
        category=category,
        original_sql=sql,
        optimized_sql=target_sql,
        applied_actions=applied_actions,
        before=before,
        before_plan=before_plan,
        before_hash=before_hash,
        after=after,
        after_plan=after_plan,
        after_hash=after_hash,
    )


def _filter_drop_ddls(
    findings: list[Finding],
    active_indexes: set[str],
    allowed_indexes: set[str] | None = None,
) -> list[str]:
    """Return DROP DDLs for redundant/unused indexes while protecting active plan indexes."""
    ddls: list[str] = []
    for f in findings:
        if f.rule_id not in ("REDUNDANT_INDEX", "UNUSED_INDEX") or not f.suggestion:
            continue
        match = re.search(rf"{_PG_IDENT_PATTERN}\s*;?\s*$", f.suggestion)
        if not match:
            continue
        target_name = _unquote_ident(*match.groups())
        if allowed_indexes is not None and target_name not in allowed_indexes:
            continue
        if target_name not in active_indexes:
            ddls.append(f.suggestion)
    return ddls


def _benchmark_index_audit_scenario(
    scenario: Scenario,
    *,
    dsn: str | None = None,
    runs: int = 5,
    warmup: int = 1,
) -> BenchmarkResult:
    """Measure BEFORE with redundant/unused indexes, drop audited bloat, then measure AFTER."""
    ordered = _has_top_level_order(scenario.sql)
    with connect(dsn) as ro_conn:
        before, before_plan, before_hash = _measure_query(
            ro_conn, scenario.sql, warmup=warmup, runs=runs, ordered=ordered
        )
        with ro_conn.cursor() as cur:
            cur.execute("SELECT pg_stat_force_next_flush();")
        ro_conn.commit()
        findings = audit_indexes(ro_conn)

    owned_indexes = {
        name
        for stmt in scenario.setup_sql
        for name in re.findall(
            r"CREATE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_]+)", stmt, re.IGNORECASE
        )
    }
    active_indexes = {n.index_name for n in before_plan.root.walk() if n.index_name}
    drop_ddls = _filter_drop_ddls(findings, active_indexes, allowed_indexes=owned_indexes)
    with connect(dsn, autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        for ddl in drop_ddls:
            # Drop synchronously without CONCURRENTLY inside controlled benchmark cleanup.
            cur.execute(ddl.replace("CONCURRENTLY ", ""))

    with connect(dsn) as ro_conn:
        after, after_plan, after_hash = _measure_query(
            ro_conn, scenario.sql, warmup=warmup, runs=runs, ordered=ordered
        )

    return _build_benchmark_result(
        scenario_id=scenario.id,
        title=scenario.title,
        category=scenario.category,
        original_sql=scenario.sql,
        optimized_sql=scenario.sql,
        applied_actions=drop_ddls,
        before=before,
        before_plan=before_plan,
        before_hash=before_hash,
        after=after,
        after_plan=after_plan,
        after_hash=after_hash,
    )


def benchmark_scenario(
    scenario: Scenario,
    *,
    dsn: str | None = None,
    runs: int = 5,
    warmup: int = 1,
) -> BenchmarkResult:
    """Execute a built-in scenario end-to-end (setup -> benchmark -> guaranteed teardown)."""
    with connect(dsn, autocommit=True) as admin_conn:
        try:
            if scenario.setup_sql:
                with admin_conn.cursor() as cur:
                    for stmt in scenario.setup_sql:
                        cur.execute(stmt)

            if scenario.category == "index_audit":
                return _benchmark_index_audit_scenario(
                    scenario, dsn=dsn, runs=runs, warmup=warmup
                )

            return benchmark_query(
                scenario.sql,
                dsn=dsn,
                runs=runs,
                warmup=warmup,
                scenario_id=scenario.id,
                title=scenario.title,
                category=scenario.category,
                apply_indexes=scenario.category != "statistics",
                apply_rewrites=True,
                apply_analyze=True,
            )
        finally:
            if scenario.teardown_sql:
                with admin_conn.cursor() as cur:
                    for stmt in scenario.teardown_sql:
                        cur.execute(stmt)


def benchmark_all_scenarios(
    *,
    dsn: str | None = None,
    runs: int = 5,
    warmup: int = 1,
) -> list[BenchmarkResult]:
    """Run all 12 scenarios S01-S12 sequentially and return their BenchmarkResult objects."""
    return [benchmark_scenario(sc, dsn=dsn, runs=runs, warmup=warmup) for sc in SCENARIOS]


def export_results_json(results: list[BenchmarkResult], path: Path) -> Path:
    """Serialize benchmark results (excluding verbose raw EXPLAIN JSON) to JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serializable: list[dict[str, Any]] = []
    for res in results:
        serializable.append(
            {
                "scenario_id": res.scenario_id,
                "title": res.title,
                "category": res.category,
                "original_sql": res.original_sql,
                "optimized_sql": res.optimized_sql,
                "applied_actions": list(res.applied_actions),
                "before": asdict(res.before),
                "after": asdict(res.after),
                "speedup": res.speedup,
                "cost_reduction_pct": res.cost_reduction_pct,
                "buffers_before": res.buffers_before,
                "buffers_after": res.buffers_after,
                "results_equivalent": res.results_equivalent,
                "equivalence_note": res.equivalence_note,
            }
        )
    path.write_text(json.dumps(serializable, indent=2), encoding="utf-8")
    return path


def export_results_markdown(results: list[BenchmarkResult], path: Path) -> Path:
    """Write a concise Markdown summary table of Before/After benchmark results."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "| ID | Scenario | Before (ms) | After (ms) | Speedup | Buffers Before | Buffers After | Cost Drop | Equiv |",
        "|---|---|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for r in results:
        sid = r.scenario_id or "-"
        eq = "OK" if r.results_equivalent else "FAIL"
        lines.append(
            f"| {sid} | {r.title} | {r.before.median_ms:.2f} | {r.after.median_ms:.2f} | "
            f"{r.speedup:.2f}x | {r.buffers_before:,} | {r.buffers_after:,} | "
            f"{r.cost_reduction_pct:.1f}% | {eq} |"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path

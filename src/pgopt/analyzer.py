"""Unified query analysis orchestrator combining EXPLAIN, AST, catalog, and HypoPG."""

from __future__ import annotations

import psycopg
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from pgopt.catalog.hypopg import validate_candidates_with_hypopg
from pgopt.catalog.index_advisor import recommend_indexes
from pgopt.catalog.inspector import inspect_tables
from pgopt.db import connect, explain_query, has_extension
from pgopt.models import AnalysisReport, IndexRecommendation
from pgopt.plan.parser import parse_explain_json
from pgopt.plan.rules import analyze_plan
from pgopt.sql_analysis.extractor import extract_query_structure
from pgopt.sql_analysis.rewriter import apply_rewrites


def _merge_candidates(
    primary: list[IndexRecommendation],
    secondary: list[IndexRecommendation],
) -> list[IndexRecommendation]:
    seen = {rec.ddl for rec in primary}
    merged = list(primary)
    for rec in secondary:
        if rec.ddl not in seen:
            seen.add(rec.ddl)
            merged.append(rec)
    return merged


def analyze_query(
    sql: str,
    *,
    dsn: str | None = None,
    conn: psycopg.Connection | None = None,
    use_hypopg: bool = True,
    analyze_runtime: bool = True,
) -> AnalysisReport:
    """Analyze a PostgreSQL SQL query and produce findings, rewrites, and index advice."""
    try:
        parsed_tree = sqlglot.parse_one(sql, read="postgres")
    except ParseError as exc:
        raise ValueError(f"Invalid SQL syntax: {exc}") from exc

    own_conn = conn is None
    active_conn = connect(dsn) if own_conn else conn
    if active_conn is None:
        raise ValueError("A database connection or DSN is required.")

    try:
        raw_plan = explain_query(active_conn, sql, analyze=analyze_runtime)
        plan = parse_explain_json(raw_plan)

        ast_table_nodes = [t for t in parsed_tree.find_all(exp.Table) if t.name]
        ast_tables = {t.name for t in ast_table_nodes}
        explicit_schemas = {t.db for t in ast_table_nodes if t.db}
        has_unqualified = any(not t.db for t in ast_table_nodes)
        target_schemas = explicit_schemas | (
            {"public"} if (has_unqualified or not explicit_schemas) else set()
        )
        referenced_tables = ast_tables | {
            node.relation_name for node in plan.root.walk() if node.relation_name
        }
        tables = (
            inspect_tables(active_conn, table_names=referenced_tables, schemas=target_schemas)
            if referenced_tables
            else {}
        )
        not_null_by_table = {name: info.not_null_columns for name, info in tables.items()}
        rewritten_sql, rewrites = apply_rewrites(sql, not_null_by_table=not_null_by_table)
        optimized_sql = rewritten_sql if any(r.auto_apply for r in rewrites) else None
        pg_trgm_available = has_extension(active_conn, "pg_trgm")

        findings = analyze_plan(plan, tables=tables)
        candidates = recommend_indexes(
            extract_query_structure(sql, tables_meta=tables),
            tables,
            pg_trgm_available=pg_trgm_available,
        )
        if optimized_sql is not None:
            candidates = _merge_candidates(
                recommend_indexes(
                    extract_query_structure(optimized_sql, tables_meta=tables),
                    tables,
                    pg_trgm_available=pg_trgm_available,
                ),
                candidates,
            )

        target_sql = optimized_sql or sql
        if use_hypopg:
            index_recs, hypopg_used = validate_candidates_with_hypopg(
                active_conn, target_sql, candidates
            )
        else:
            index_recs, hypopg_used = candidates, False

        return AnalysisReport(
            sql=sql,
            plan=plan,
            findings=findings,
            rewrites=rewrites,
            optimized_sql=optimized_sql,
            index_recommendations=index_recs,
            hypopg_used=hypopg_used,
        )
    finally:
        if own_conn:
            active_conn.close()

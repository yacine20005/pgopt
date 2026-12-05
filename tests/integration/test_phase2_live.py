"""Non-destructive live integration tests for Phase 2 against the medium dataset."""

from __future__ import annotations

import psycopg
import pytest

from pgopt.catalog.inspector import audit_indexes, inspect_tables
from pgopt.dataset.scenarios import get_scenario
from pgopt.dataset.seed import TABLE_ORDER
from pgopt.db import connect, explain_query, has_hypopg
from pgopt.plan.parser import parse_explain_json
from pgopt.plan.rules import analyze_plan


def test_hypopg_available_and_explain_is_read_only() -> None:
    with connect() as conn:
        assert has_hypopg(conn) is True

        with pytest.raises(ValueError, match="single SQL statement"):
            explain_query(conn, "SELECT 1; SELECT 2;")

        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            explain_query(conn, "DELETE FROM manufacturers WHERE id = 999999;")


def test_catalog_inspection_and_baseline_fk_audit() -> None:
    with connect() as conn:
        tables = inspect_tables(conn)
        assert set(TABLE_ORDER).issubset(tables.keys())
        assert tables["vehicles"].estimated_rows >= 150_000
        assert "status" in tables["vehicles"].column_stats

        status_stats = tables["vehicles"].column_stats["status"]
        assert "maintenance" in status_stats.most_common_vals
        maint_idx = status_stats.most_common_vals.index("maintenance")
        assert 0.01 <= status_stats.most_common_freqs[maint_idx] <= 0.035

        findings = audit_indexes(conn)
        assert any(
            f.rule_id == "UNINDEXED_FOREIGN_KEY" and f.table == "maintenance_records"
            for f in findings
        )


def test_s01_plan_detects_seq_scan() -> None:
    s01 = get_scenario("S01")
    with connect() as conn:
        tables = inspect_tables(conn, table_names=["vehicles"])
        raw = explain_query(conn, s01.sql)
    plan = parse_explain_json(raw)
    findings = analyze_plan(plan, tables=tables)
    assert any(f.rule_id == "SEQ_SCAN_LARGE_TABLE" and f.table == "vehicles" for f in findings)


def test_s11_detects_stale_statistics_and_cleans_up() -> None:
    s11 = get_scenario("S11")
    with connect(autocommit=True) as admin_conn:
        try:
            with admin_conn.cursor() as cur:
                for stmt in s11.setup_sql:
                    cur.execute(stmt)

            with connect() as ro_conn:
                tables = inspect_tables(ro_conn, table_names=["maintenance_records", "vehicles"])
                raw = explain_query(ro_conn, s11.sql)
            plan = parse_explain_json(raw)
            findings = analyze_plan(plan, tables=tables)
            assert any(f.rule_id == "CARDINALITY_MISESTIMATION" for f in findings)
        finally:
            with admin_conn.cursor() as cur:
                for stmt in s11.teardown_sql:
                    cur.execute(stmt)


def test_s12_detects_redundant_and_unused_indexes_and_cleans_up() -> None:
    s12 = get_scenario("S12")
    with connect(autocommit=True) as admin_conn:
        try:
            with admin_conn.cursor() as cur:
                for stmt in s12.setup_sql:
                    cur.execute(stmt)

            with connect() as ro_conn:
                findings = audit_indexes(ro_conn)
            rules = {(f.rule_id, f.table) for f in findings}
            assert ("REDUNDANT_INDEX", "vehicles") in rules
            assert ("UNUSED_INDEX", "customers") in rules
        finally:
            with admin_conn.cursor() as cur:
                for stmt in s12.teardown_sql:
                    cur.execute(stmt)

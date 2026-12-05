"""Unit tests for SQL AST extraction, rewriting, and statement validation."""

from __future__ import annotations

import pytest
import sqlglot

from pgopt.db import _validate_single_statement
from pgopt.sql_analysis.extractor import extract_query_structure
from pgopt.sql_analysis.rewriter import apply_rewrites


def test_extractor_resolves_aliases_predicates_joins_and_order() -> None:
    sql = (
        "SELECT v.id, v.vin, m.cost_eur "
        "FROM maintenance_records m "
        "JOIN vehicles v ON m.vehicle_id = v.id "
        "WHERE v.status = 'available' "
        "AND v.price_eur BETWEEN 18000 AND 25000 "
        "AND m.notes ILIKE '%brake%' "
        "ORDER BY m.service_date DESC LIMIT 20;"
    )
    struct = extract_query_structure(sql)
    assert struct.tables["m"] == "maintenance_records"
    assert struct.tables["v"] == "vehicles"
    assert struct.select_star is False
    assert struct.projected_columns["vehicles"] == ("id", "vin")
    assert struct.projected_columns["maintenance_records"] == ("cost_eur",)
    assert struct.has_limit is True
    assert struct.order_by[0].table == "maintenance_records"
    assert struct.order_by[0].column == "service_date"
    assert struct.order_by[0].descending is True

    preds = {(p.table, p.column, p.op) for p in struct.predicates}
    assert ("vehicles", "status", "eq") in preds
    assert ("vehicles", "price_eur", "range") in preds
    assert ("maintenance_records", "notes", "like_leading") in preds
    assert any(
        jk.left_table == "maintenance_records" and jk.left_col == "vehicle_id"
        for jk in struct.join_keys
    )


def test_rewrite_extract_year_to_range() -> None:
    sql = "SELECT id FROM sales WHERE dealership_id = 7 AND EXTRACT(YEAR FROM sale_date) = 2025;"
    rewritten, recs = apply_rewrites(sql)
    assert [r.rule_id for r in recs] == ["NON_SARGABLE_DATE_EXTRACT"]
    assert "2025-01-01" in rewritten
    assert "2026-01-01" in rewritten
    assert "EXTRACT" not in rewritten.upper()
    sqlglot.parse_one(rewritten, read="postgres")


def test_rewrite_arithmetic_isolates_column() -> None:
    sql = "SELECT id FROM vehicles WHERE price_eur * 1.2 > 84000;"
    rewritten, recs = apply_rewrites(sql)
    assert [r.rule_id for r in recs] == ["NON_SARGABLE_ARITHMETIC"]
    assert "price_eur > 70000" in rewritten
    sqlglot.parse_one(rewritten, read="postgres")

    neg_sql = "SELECT id FROM vehicles WHERE -2 * price_eur < -40000;"
    neg_rewritten, _ = apply_rewrites(neg_sql)
    assert "price_eur > 20000" in neg_rewritten
    sqlglot.parse_one(neg_rewritten, read="postgres")


def test_rewrite_having_pushdown() -> None:
    sql = (
        "SELECT service_type, COUNT(*) AS c FROM maintenance_records "
        "GROUP BY service_type HAVING service_type = 'timing_belt' AND COUNT(*) > 5;"
    )
    rewritten, recs = apply_rewrites(sql)
    assert [r.rule_id for r in recs] == ["HAVING_PREDICATE_PUSHDOWN"]
    assert "WHERE service_type = 'timing_belt'" in rewritten
    assert "HAVING COUNT(*) > 5" in rewritten
    sqlglot.parse_one(rewritten, read="postgres")


def test_rewrite_not_in_qualifies_single_outer_table_and_skips_ambiguous() -> None:
    unqualified_sql = "SELECT id FROM vehicles WHERE id NOT IN (SELECT vehicle_id FROM sales);"
    rewritten, recs = apply_rewrites(unqualified_sql)
    assert [r.rule_id for r in recs] == ["NOT_IN_TO_NOT_EXISTS"]
    assert "vehicle_id = vehicles.id" in rewritten
    sqlglot.parse_one(rewritten, read="postgres")

    ambiguous_sql = (
        "SELECT v.id FROM vehicles v JOIN dealerships d ON v.dealership_id = d.id "
        "WHERE id NOT IN (SELECT vehicle_id FROM sales);"
    )
    _, amb_recs = apply_rewrites(ambiguous_sql)
    assert not any(r.rule_id == "NOT_IN_TO_NOT_EXISTS" for r in amb_recs)

    in_sql = "SELECT v.id FROM vehicles v WHERE v.id IN (SELECT s.vehicle_id FROM sales s);"
    in_rewritten, in_recs = apply_rewrites(in_sql)
    assert [r.rule_id for r in in_recs] == ["IN_SUBQUERY_TO_EXISTS"]
    assert "EXISTS" in in_rewritten
    sqlglot.parse_one(in_rewritten, read="postgres")


def test_advisory_rewrites_do_not_auto_apply() -> None:
    sql = "SELECT * FROM vehicles UNION SELECT * FROM vehicles ORDER BY id OFFSET 2500;"
    rewritten, recs = apply_rewrites(sql)
    assert rewritten == sql.rstrip(";")
    rule_ids = {r.rule_id for r in recs}
    assert {"SELECT_STAR_PROJECTION", "UNION_TO_UNION_ALL", "HIGH_OFFSET_PAGINATION"}.issubset(
        rule_ids
    )
    assert all(not r.auto_apply for r in recs)


def test_validate_single_statement_handles_dollar_quotes_and_rejects_multi() -> None:
    dollar_sql = "SELECT notes FROM maintenance_records WHERE notes = $$a;b$$;"
    assert _validate_single_statement(dollar_sql) == (
        "SELECT notes FROM maintenance_records WHERE notes = $$a;b$$"
    )
    with pytest.raises(ValueError, match="single SQL statement"):
        _validate_single_statement("SELECT 1; SELECT 2;")

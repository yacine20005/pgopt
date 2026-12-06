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


def test_rewriter_edge_cases_or_precedence_not_extract_aggregate_and_int_div() -> None:
    q_having_or = (
        "SELECT service_type, COUNT(*) FROM maintenance_records "
        "WHERE cost_eur < 100 OR cost_eur > 500 GROUP BY service_type "
        "HAVING service_type = 'timing_belt';"
    )
    rw_having, _ = apply_rewrites(q_having_or)
    assert "(cost_eur < 100 OR cost_eur > 500) AND service_type = 'timing_belt'" in rw_having
    sqlglot.parse_one(rw_having, read="postgres")

    q_not_in_or = (
        "SELECT v.id FROM vehicles v WHERE v.id NOT IN "
        "(SELECT s.vehicle_id FROM sales s WHERE s.status = 'completed' OR s.status = 'pending');"
    )
    rw_not_in, _ = apply_rewrites(q_not_in_or)
    assert "(s.status = 'completed' OR s.status = 'pending') AND s.vehicle_id = v.id" in rw_not_in
    sqlglot.parse_one(rw_not_in, read="postgres")

    q_agg = "SELECT v.id FROM vehicles v WHERE v.id NOT IN (SELECT MAX(s.vehicle_id) FROM sales s);"
    rw_agg, recs_agg = apply_rewrites(q_agg)
    assert not recs_agg and "EXISTS" not in rw_agg

    q_not_extract = "SELECT id FROM sales WHERE NOT EXTRACT(YEAR FROM sale_date) = 2025;"
    rw_not_extract, _ = apply_rewrites(q_not_extract)
    assert "NOT (sale_date >= '2025-01-01' AND sale_date < '2026-01-01')" in rw_not_extract

    q_int_div = "SELECT id FROM vehicles WHERE mileage_km / 2 > 1000;"
    rw_int_div, recs_int_div = apply_rewrites(q_int_div)
    assert not recs_int_div and rw_int_div == q_int_div.rstrip(";")

    q_dec_div = "SELECT id FROM vehicles WHERE price_eur / 1.2 > 10000;"
    rw_dec_div, _ = apply_rewrites(q_dec_div)
    assert "price_eur > 12000" in rw_dec_div

    # Edge cases from second audit pass
    q_having_nogroup = "SELECT COUNT(*) FROM vehicles HAVING 1 = 0;"
    rw_nogroup, recs_nogroup = apply_rewrites(q_having_nogroup)
    assert not recs_nogroup and "WHERE" not in rw_nogroup

    q_self_subq = "SELECT id FROM vehicles WHERE id NOT IN (SELECT model_id FROM vehicles);"
    rw_self, recs_self = apply_rewrites(q_self_subq)
    assert not recs_self and "EXISTS" not in rw_self

    q_select_arith = "SELECT id, (price_eur * 1.2 > 84000) AS is_luxury FROM vehicles;"
    rw_sel_arith, recs_sel_arith = apply_rewrites(q_select_arith)
    assert not recs_sel_arith and rw_sel_arith != ""

    q_repeating = "SELECT id FROM vehicles WHERE price_eur * 3 = 100;"
    rw_rep, recs_rep = apply_rewrites(q_repeating)
    assert not recs_rep and "33.33" not in rw_rep

    assert _validate_single_statement("SELECT 1; -- trailing comment") == "SELECT 1"

    q_qual_star = "SELECT v.* FROM vehicles v WHERE v.mileage_km < 3000;"
    assert extract_query_structure(q_qual_star).select_star is True
    _, star_recs = apply_rewrites(q_qual_star)
    assert any(r.rule_id == "SELECT_STAR_PROJECTION" for r in star_recs)


def test_invalid_sql_raises_value_error_and_not_in_null_safety() -> None:
    for bad_sql in ("SELECT FROM", "SELECT * FROM ("):
        with pytest.raises(ValueError, match="Invalid SQL syntax"):
            _validate_single_statement(bad_sql)
        with pytest.raises(ValueError, match="Invalid SQL syntax"):
            apply_rewrites(bad_sql)
        with pytest.raises(ValueError, match="Invalid SQL syntax"):
            extract_query_structure(bad_sql)

    sql = "SELECT v.id FROM vehicles v WHERE v.id NOT IN (SELECT s.vehicle_id FROM sales s);"
    # Nullable inner column -> downgraded to auto_apply=False, SQL unchanged, rewritten_sql populated
    out_unsafe, recs_unsafe = apply_rewrites(
        sql, not_null_by_table={"vehicles": frozenset({"id"}), "sales": frozenset()}
    )
    assert "NOT IN" in out_unsafe and "NOT EXISTS" not in out_unsafe
    assert len(recs_unsafe) == 1
    assert recs_unsafe[0].auto_apply is False
    assert "NOT EXISTS" in recs_unsafe[0].rewritten_sql

    # Both verified NOT NULL -> auto_apply=True
    out_safe, recs_safe = apply_rewrites(
        sql, not_null_by_table={"vehicles": frozenset({"id"}), "sales": frozenset({"vehicle_id"})}
    )
    assert "NOT EXISTS" in out_safe
    assert len(recs_safe) == 1 and recs_safe[0].auto_apply is True

    # IN -> EXISTS must stay restricted to positive WHERE/AND contexts (three-valued NULL safety)
    in_select, recs_in_sel = apply_rewrites(
        "SELECT v.id IN (SELECT s.vehicle_id FROM sales s) FROM vehicles v;"
    )
    assert "EXISTS" not in in_select and not any(
        r.rule_id == "IN_SUBQUERY_TO_EXISTS" for r in recs_in_sel
    )
    in_or, recs_in_or = apply_rewrites(
        "SELECT v.id FROM vehicles v WHERE v.status = 'sold' OR v.id IN (SELECT s.vehicle_id FROM sales s);"
    )
    assert "EXISTS" not in in_or and not any(
        r.rule_id == "IN_SUBQUERY_TO_EXISTS" for r in recs_in_or
    )
    in_and, recs_in_and = apply_rewrites(
        "SELECT v.id FROM vehicles v WHERE v.status = 'sold' AND v.id IN (SELECT s.vehicle_id FROM sales s);"
    )
    assert "EXISTS" in in_and and any(
        r.rule_id == "IN_SUBQUERY_TO_EXISTS" and r.auto_apply for r in recs_in_and
    )

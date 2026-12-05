"""Non-destructive live integration tests for Phase 3 against the medium dataset."""

from __future__ import annotations

import pytest

from pgopt.analyzer import analyze_query
from pgopt.dataset.scenarios import get_scenario
from pgopt.db import connect


@pytest.mark.parametrize("scenario_id", ["S01", "S02", "S03", "S04", "S05"])
def test_analyze_index_scenarios_validated_by_hypopg(scenario_id: str) -> None:
    scenario = get_scenario(scenario_id)
    report = analyze_query(scenario.sql, use_hypopg=True)
    assert report.hypopg_used is True
    assert report.plan.analyzed is True
    assert len(report.index_recommendations) >= 1
    top = report.index_recommendations[0]
    assert top.hypopg_validated is True
    assert top.cost_reduction_pct is not None and top.cost_reduction_pct >= 15.0
    assert report.optimized_sql is None


def test_s03_recommends_partial_index_and_s04_recommends_covering_index() -> None:
    s03 = analyze_query(get_scenario("S03").sql, use_hypopg=True)
    assert any(r.where_clause == "status = 'maintenance'" for r in s03.index_recommendations)

    s04 = analyze_query(get_scenario("S04").sql, use_hypopg=True)
    assert any(
        "final_price_eur" in r.include_columns and r.hypopg_validated
        for r in s04.index_recommendations
    )


@pytest.mark.parametrize(
    ("scenario_id", "expected_rule"),
    [
        ("S06", "NON_SARGABLE_DATE_EXTRACT"),
        ("S07", "NON_SARGABLE_ARITHMETIC"),
        ("S09", "HAVING_PREDICATE_PUSHDOWN"),
        ("S10", "NOT_IN_TO_NOT_EXISTS"),
    ],
)
def test_analyze_rewrite_scenarios(scenario_id: str, expected_rule: str) -> None:
    scenario = get_scenario(scenario_id)
    report = analyze_query(scenario.sql, use_hypopg=True)
    assert report.hypopg_used is True
    assert report.optimized_sql is not None
    assert any(r.rule_id == expected_rule for r in report.rewrites)
    if scenario_id in ("S06", "S07", "S09"):
        assert any(r.hypopg_validated for r in report.index_recommendations)


def test_s08_preserves_gin_trgm_and_fallback_without_hypopg() -> None:
    s08 = get_scenario("S08")
    report = analyze_query(s08.sql, use_hypopg=True)
    assert report.hypopg_used is True
    assert any(r.access_method == "gin" and "gin_trgm_ops" in r.ddl for r in report.index_recommendations)

    s01 = get_scenario("S01")
    with connect() as conn:
        fallback_report = analyze_query(s01.sql, conn=conn, use_hypopg=False)
    assert fallback_report.hypopg_used is False
    assert len(fallback_report.index_recommendations) >= 1
    assert all(not r.hypopg_validated for r in fallback_report.index_recommendations)

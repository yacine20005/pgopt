"""Unit tests for the automotive schema, seeder presets, and S01-S12 scenarios."""

import pytest
import sqlglot

from pgopt.dataset.scenarios import SCENARIOS, get_scenario, list_scenarios
from pgopt.dataset.seed import PRESETS, SCHEMA_PATH, TABLE_ORDER, _build_models_rows


def test_schema_declares_all_bcnf_tables() -> None:
    assert SCHEMA_PATH.exists()
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    for table in TABLE_ORDER:
        assert f"CREATE TABLE {table}" in sql


def test_presets_and_model_catalog() -> None:
    assert set(PRESETS.keys()) == {"small", "medium", "large"}
    models = _build_models_rows()
    assert len(models) == 150
    fuels = {row[3] for row in models}
    assert fuels == {"electric", "hybrid", "diesel", "petrol"}


def test_scenarios_complete_and_valid_postgres_sql() -> None:
    scenarios = list_scenarios()
    assert len(scenarios) == 12
    ids = [s.id for s in scenarios]
    slugs = [s.slug for s in scenarios]
    assert ids == [f"S{i:02d}" for i in range(1, 13)]
    assert len(set(slugs)) == 12

    for scenario in SCENARIOS:
        parsed = sqlglot.parse_one(scenario.sql, read="postgres")
        assert parsed is not None
        assert get_scenario(scenario.id.lower()) == scenario


def test_get_scenario_unknown_raises() -> None:
    with pytest.raises(KeyError):
        get_scenario("S99")

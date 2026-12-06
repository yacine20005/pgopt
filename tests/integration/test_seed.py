"""Integration tests for database seeding and S01-S12 scenario execution."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from pgopt.dataset.scenarios import SCENARIOS
from pgopt.dataset.seed import PRESETS, SeedStats, seed_database
from pgopt.db import connect


@pytest.fixture(scope="module")
def seeded_small_db() -> Iterator[SeedStats]:
    """Seed the small preset once for this module, then restore medium."""
    try:
        yield seed_database(scale="small")
    finally:
        seed_database(scale="medium")


def test_seed_small_counts_and_skew(seeded_small_db: SeedStats) -> None:
    expected = PRESETS["small"]
    assert seeded_small_db.row_counts["manufacturers"] == 25
    assert seeded_small_db.row_counts["models"] == 150
    for table, count in expected.items():
        assert seeded_small_db.row_counts[table] == count

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*)::float / (SELECT count(*) FROM vehicles) "
            "FROM vehicles WHERE status = 'maintenance';"
        )
        maint_ratio = cur.fetchone()[0]
        assert 0.015 <= maint_ratio <= 0.025

        cur.execute(
            "SELECT count(*)::float / (SELECT count(*) FROM vehicles) "
            "FROM vehicles WHERE mileage_km < 3000;"
        )
        low_mile_ratio = cur.fetchone()[0]
        assert 0.01 <= low_mile_ratio <= 0.025

        cur.execute(
            "SELECT count(*)::float / (SELECT count(*) FROM maintenance_records) "
            "FROM maintenance_records WHERE notes ILIKE '%brake%';"
        )
        brake_ratio = cur.fetchone()[0]
        assert 0.015 <= brake_ratio <= 0.025


def test_all_scenarios_execute_and_return_rows(seeded_small_db: SeedStats) -> None:
    with connect(autocommit=True) as conn:
        for scenario in SCENARIOS:
            try:
                with conn.cursor() as cur:
                    for stmt in scenario.setup_sql:
                        cur.execute(stmt)
                    cur.execute(scenario.sql)
                    rows = cur.fetchall()
                    assert len(rows) > 0, f"Scenario {scenario.id} returned 0 rows"
            finally:
                with conn.cursor() as cur:
                    for stmt in scenario.teardown_sql:
                        cur.execute(stmt)

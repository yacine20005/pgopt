"""Curated suite of 12 PostgreSQL optimization benchmark scenarios (S01-S12)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Scenario:
    """Single reproducible SQL optimization benchmark scenario."""

    id: str
    slug: str
    title: str
    category: str
    description: str
    sql: str
    setup_sql: tuple[str, ...] = ()
    teardown_sql: tuple[str, ...] = ()


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="S01",
        slug="seq_scan_selective",
        title="Selective Seq Scan on vehicles",
        category="index",
        description="Highly selective range filter on mileage_km without an index (~1.5% of rows).",
        sql="SELECT id, vin, price_eur, mileage_km FROM vehicles WHERE mileage_km < 3000;",
    ),
    Scenario(
        id="S02",
        slug="composite_ers_index",
        title="Composite Equality-Range-Sort index",
        category="composite_index",
        description=(
            "Equality on status, range on price_eur, and descending sort on listed_at with LIMIT."
        ),
        sql=(
            "SELECT id, vin, price_eur, listed_at FROM vehicles "
            "WHERE status = 'available' AND price_eur BETWEEN 18000 AND 25000 "
            "ORDER BY listed_at DESC LIMIT 20;"
        ),
    ),
    Scenario(
        id="S03",
        slug="partial_index_rare_status",
        title="Partial index on rare status value",
        category="partial_index",
        description=(
            "Targets status = 'maintenance' (~2% of vehicles) combined with dealership_id."
        ),
        sql=(
            "SELECT id, vin, mileage_km, price_eur FROM vehicles "
            "WHERE status = 'maintenance' AND dealership_id = 12;"
        ),
    ),
    Scenario(
        id="S04",
        slug="covering_index_only_scan",
        title="Covering INCLUDE index for Index-Only Scan",
        category="covering_index",
        description=(
            "Targeted column projection on sales enabling an Index-Only Scan via INCLUDE."
        ),
        sql=(
            "SELECT dealership_id, sale_date, final_price_eur FROM sales "
            "WHERE dealership_id = 5 AND sale_date >= TIMESTAMP '2025-06-01';"
        ),
    ),
    Scenario(
        id="S05",
        slug="unindexed_fk_join",
        title="Three-table join with unindexed foreign keys",
        category="join",
        description=(
            "Joins maintenance_records, vehicles, and models where foreign keys lack indexes."
        ),
        sql=(
            "SELECT m.id, v.vin, mo.name AS model_name, m.service_date, m.cost_eur "
            "FROM maintenance_records m "
            "JOIN vehicles v ON m.vehicle_id = v.id "
            "JOIN models mo ON v.model_id = mo.id "
            "WHERE mo.fuel_type = 'electric' AND m.service_date >= DATE '2026-09-01';"
        ),
    ),
    Scenario(
        id="S06",
        slug="non_sargable_date_extract",
        title="Non-SARGable EXTRACT(YEAR) predicate",
        category="rewrite",
        description=(
            "Wrapping sale_date in EXTRACT prevents B-tree range usage; requires range rewrite."
        ),
        sql=(
            "SELECT id, vehicle_id, customer_id, final_price_eur, sale_date FROM sales "
            "WHERE dealership_id = 7 AND EXTRACT(YEAR FROM sale_date) = 2025;"
        ),
    ),
    Scenario(
        id="S07",
        slug="non_sargable_arithmetic",
        title="Non-SARGable arithmetic expression on column",
        category="rewrite",
        description="Linear arithmetic on price_eur prevents direct index lookup.",
        sql="SELECT id, vin, model_year, price_eur FROM vehicles WHERE price_eur * 1.2 > 84000;",
    ),
    Scenario(
        id="S08",
        slug="trigram_ilike_search",
        title="Leading-wildcard ILIKE search with pg_trgm",
        category="trigram",
        description="Substring search '%brake%' on maintenance notes requiring GIN pg_trgm.",
        sql=(
            "SELECT id, vehicle_id, service_date, cost_eur, notes "
            "FROM maintenance_records WHERE notes ILIKE '%brake%';"
        ),
    ),
    Scenario(
        id="S09",
        slug="having_predicate_pushdown",
        title="Misplaced HAVING filter on grouping key",
        category="rewrite",
        description="Filtering grouping column in HAVING instead of pushing it into WHERE.",
        sql=(
            "SELECT service_type, COUNT(*) AS service_count, ROUND(AVG(cost_eur), 2) AS avg_cost "
            "FROM maintenance_records GROUP BY service_type HAVING service_type = 'timing_belt';"
        ),
    ),
    Scenario(
        id="S10",
        slug="not_in_to_not_exists",
        title="NOT IN subquery rewrite to NOT EXISTS",
        category="rewrite",
        description="Correlated/NULL-sensitive NOT IN subquery rewritten to NOT EXISTS.",
        sql=(
            "SELECT v.id, v.vin, v.price_eur FROM vehicles v "
            "WHERE v.status = 'available' AND v.id NOT IN (SELECT s.vehicle_id FROM sales s);"
        ),
    ),
    Scenario(
        id="S11",
        slug="stale_statistics_qerror",
        title="Stale planner statistics causing cardinality misestimation",
        category="statistics",
        description=(
            "Bulk insert of 'timing_belt' rows into maintenance_records without ANALYZE "
            "triggers severe Q-Error."
        ),
        sql=(
            "SELECT m.id, v.vin, m.cost_eur FROM maintenance_records m "
            "JOIN vehicles v ON m.vehicle_id = v.id "
            "WHERE m.service_type = 'timing_belt' AND m.service_date >= DATE '2026-11-01';"
        ),
        setup_sql=(
            "ALTER TABLE maintenance_records SET (autovacuum_enabled = false);",
            (
                "INSERT INTO maintenance_records (vehicle_id, service_date, service_type, "
                "cost_eur, mileage_at_service, notes) "
                "SELECT 1 + (g % 15000), DATE '2026-11-15', 'timing_belt', 650.00, 95000, "
                "'Stale-statistics test batch' FROM generate_series(1, 50000) AS g;"
            ),
        ),
        teardown_sql=(
            "DELETE FROM maintenance_records WHERE notes = 'Stale-statistics test batch';",
            "ALTER TABLE maintenance_records RESET (autovacuum_enabled);",
            "ANALYZE maintenance_records;",
        ),
    ),
    Scenario(
        id="S12",
        slug="redundant_and_unused_indexes",
        title="Redundant prefix and unused index audit",
        category="index_audit",
        description=(
            "Detects redundant prefix index (dealership_id) covered by (dealership_id, status) "
            "and unused secondary indexes."
        ),
        sql=(
            "SELECT id, vin, status FROM vehicles "
            "WHERE dealership_id = 10 AND status = 'available';"
        ),
        setup_sql=(
            "CREATE INDEX IF NOT EXISTS idx_s12_veh_dealer ON vehicles (dealership_id);",
            (
                "CREATE INDEX IF NOT EXISTS idx_s12_veh_dealer_status "
                "ON vehicles (dealership_id, status);"
            ),
            "CREATE INDEX IF NOT EXISTS idx_s12_cust_city ON customers (city);",
        ),
        teardown_sql=(
            "DROP INDEX IF EXISTS idx_s12_veh_dealer;",
            "DROP INDEX IF EXISTS idx_s12_veh_dealer_status;",
            "DROP INDEX IF EXISTS idx_s12_cust_city;",
        ),
    ),
)

_SCENARIO_BY_ID: dict[str, Scenario] = {s.id: s for s in SCENARIOS}


def list_scenarios() -> list[Scenario]:
    """Return all built-in benchmark scenarios ordered S01-S12."""
    return list(SCENARIOS)


def get_scenario(scenario_id: str) -> Scenario:
    """Look up a benchmark scenario by ID (case-insensitive, e.g. 'S01' or 's01')."""
    key = scenario_id.strip().upper()
    if key not in _SCENARIO_BY_ID:
        available = ", ".join(_SCENARIO_BY_ID)
        raise KeyError(f"Unknown scenario '{scenario_id}'. Available scenarios: {available}")
    return _SCENARIO_BY_ID[key]

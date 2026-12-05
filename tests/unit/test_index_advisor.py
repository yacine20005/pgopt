"""Unit tests for the catalog-aware index advisor."""

from __future__ import annotations

from pgopt.catalog.index_advisor import recommend_indexes
from pgopt.models import ColumnStats, IndexInfo, TableInfo
from pgopt.sql_analysis.extractor import extract_query_structure


def test_index_advisor_orders_eq_by_cardinality_and_builds_partial_and_covering() -> None:
    tables = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
            relation_size_bytes=20_000_000,
            index_size_bytes=0,
            total_size_bytes=20_000_000,
            indexes=(
                IndexInfo(
                    name="vehicles_pkey",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("id",),
                    is_primary=True,
                    is_unique=True,
                ),
            ),
            column_stats={
                "status": ColumnStats(
                    name="status",
                    n_distinct=4.0,
                    most_common_vals=("sold", "available", "reserved", "maintenance"),
                    most_common_freqs=(0.75, 0.18, 0.05, 0.02),
                ),
                "dealership_id": ColumnStats(name="dealership_id", n_distinct=80.0),
                "price_eur": ColumnStats(name="price_eur", n_distinct=50000.0),
            },
        )
    }

    sql = (
        "SELECT id, vin FROM vehicles "
        "WHERE status = 'maintenance' AND dealership_id = 12 AND price_eur > 10000;"
    )
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)

    assert any(r.columns == ("dealership_id", "status", "price_eur") for r in recs)
    assert any(r.where_clause == "status = 'maintenance'" for r in recs)
    assert any(set(r.include_columns) == {"id", "vin"} for r in recs)
    assert all("CONCURRENTLY" in r.concurrent_ddl for r in recs)


def test_index_advisor_different_partial_predicate_is_not_blocked() -> None:
    tables = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
            relation_size_bytes=20_000_000,
            index_size_bytes=0,
            total_size_bytes=20_000_000,
            indexes=(
                IndexInfo(
                    name="idx_veh_reserved_part",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("dealership_id",),
                    predicate="((status)::text = 'reserved'::text)",
                ),
            ),
            column_stats={
                "status": ColumnStats(
                    name="status",
                    n_distinct=4.0,
                    most_common_vals=("sold", "available", "reserved", "maintenance"),
                    most_common_freqs=(0.75, 0.18, 0.05, 0.02),
                ),
                "dealership_id": ColumnStats(name="dealership_id", n_distinct=80.0),
            },
        )
    }
    sql = "SELECT id FROM vehicles WHERE status = 'maintenance' AND dealership_id = 12;"
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)
    assert any(r.where_clause == "status = 'maintenance'" for r in recs)


def test_index_advisor_skips_existing_indexes_and_tiny_tables() -> None:
    tables = {
        "models": TableInfo(
            schema="public",
            name="models",
            estimated_rows=150,
            pages=2,
            relation_size_bytes=16384,
            index_size_bytes=0,
            total_size_bytes=16384,
        ),
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
            relation_size_bytes=20_000_000,
            index_size_bytes=0,
            total_size_bytes=20_000_000,
            indexes=(
                IndexInfo(
                    name="idx_vehicles_mileage",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("mileage_km",),
                ),
            ),
        ),
    }
    sql = "SELECT * FROM vehicles v JOIN models mo ON v.model_id = mo.id WHERE v.mileage_km < 3000;"
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)
    assert not any(r.table == "models" for r in recs)
    assert not any(r.columns == ("mileage_km",) for r in recs)
    assert any(r.table == "vehicles" and "model_id" in r.columns for r in recs)


def test_index_advisor_proposes_gin_trgm_for_leading_ilike() -> None:
    tables = {
        "maintenance_records": TableInfo(
            schema="public",
            name="maintenance_records",
            estimated_rows=600_000,
            pages=6_000,
            relation_size_bytes=50_000_000,
            index_size_bytes=0,
            total_size_bytes=50_000_000,
        )
    }
    sql = "SELECT id, notes FROM maintenance_records WHERE notes ILIKE '%brake%';"
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)
    assert len(recs) == 1
    assert recs[0].access_method == "gin"
    assert "gin_trgm_ops" in recs[0].ddl

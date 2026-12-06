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
    assert any(
        r.where_clause == "status = 'maintenance'" and set(r.include_columns) == {"id", "vin"}
        for r in recs
    )
    assert any(set(r.include_columns) == {"id", "vin"} for r in recs)
    assert all("CONCURRENTLY" in r.concurrent_ddl for r in recs)


def test_index_advisor_different_partial_predicate_is_not_blocked() -> None:
    tables = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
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

    existing_same = TableInfo(
        schema="public",
        name="vehicles",
        estimated_rows=200_000,
        pages=2_500,
        indexes=(
            IndexInfo(
                name="idx_veh_maint_part",
                table_name="vehicles",
                access_method="btree",
                key_columns=("dealership_id",),
                predicate="((status)::character varying = 'maintenance'::character varying)",
            ),
        ),
        column_stats=tables["vehicles"].column_stats,
    )
    recs_dup = recommend_indexes(
        extract_query_structure(sql, {"vehicles": existing_same}), {"vehicles": existing_same}
    )
    assert not any(r.where_clause == "status = 'maintenance'" for r in recs_dup)


def test_index_advisor_skips_existing_indexes_and_tiny_tables() -> None:
    tables = {
        "models": TableInfo(
            schema="public",
            name="models",
            estimated_rows=150,
            pages=2,
        ),
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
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
        )
    }
    sql = "SELECT id, notes FROM maintenance_records WHERE notes ILIKE '%brake%';"
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)
    assert len(recs) == 1
    assert recs[0].access_method == "gin"
    assert "gin_trgm_ops" in recs[0].ddl

    recs_no_trgm = recommend_indexes(
        extract_query_structure(sql, tables), tables, pg_trgm_available=False
    )
    assert "CREATE EXTENSION pg_trgm;" in recs_no_trgm[0].rationale


def test_index_advisor_handles_or_predicates_and_non_public_schema() -> None:
    tables = {
        "events": TableInfo(
            schema="analytics",
            name="events",
            estimated_rows=200_000,
            pages=2_500,
            column_stats={
                "status": ColumnStats(
                    name="status",
                    n_distinct=4.0,
                    most_common_vals=("ok", "rare"),
                    most_common_freqs=(0.98, 0.02),
                ),
                "latency_ms": ColumnStats(name="latency_ms", n_distinct=5000.0),
            },
        )
    }
    sql = "SELECT id FROM analytics.events WHERE status = 'rare' OR latency_ms > 500;"
    recs = recommend_indexes(extract_query_structure(sql, tables), tables)
    cols = [r.columns for r in recs]
    assert ("status",) in cols
    assert ("latency_ms",) in cols
    assert ("status", "latency_ms") not in cols
    assert all(r.where_clause is None for r in recs)
    assert all(r.schema == "analytics" for r in recs)
    assert all("ON analytics.events" in r.ddl for r in recs)

    # Qualified star (v.*) must not generate INCLUDE (*), and numeric strings stay quoted.
    star_recs = recommend_indexes(
        extract_query_structure("SELECT v.* FROM analytics.events v WHERE v.latency_ms > 500;", tables),
        tables,
    )
    assert not any("INCLUDE (*)" in r.ddl for r in star_recs)

    zip_tbl = {
        "dealerships": TableInfo(
            schema="public",
            name="dealerships",
            estimated_rows=10_000,
            pages=100,
            column_stats={
                "postal_code": ColumnStats(
                    name="postal_code",
                    n_distinct=10.0,
                    most_common_vals=("75001", "69001"),
                    most_common_freqs=(0.02, 0.98),
                )
            },
        )
    }
    zip_recs = recommend_indexes(
        extract_query_structure(
            "SELECT id FROM dealerships WHERE postal_code = '75001' AND city = 'Paris';", zip_tbl
        ),
        zip_tbl,
    )
    assert any(r.where_clause == "postal_code = '75001'" for r in zip_recs)


def test_index_advisor_checks_indoption_opclass_and_quotes_identifiers() -> None:
    sql_order = (
        "SELECT id FROM vehicles WHERE status = 'available' "
        "ORDER BY listed_at DESC LIMIT 10;"
    )
    stats = {
        "status": ColumnStats(name="status", n_distinct=4.0),
        "listed_at": ColumnStats(name="listed_at", n_distinct=100_000.0),
    }

    asc_tbl = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
            indexes=(
                IndexInfo(
                    name="idx_veh_status_listed_asc",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("status", "listed_at"),
                    indoption=(0, 0),
                ),
            ),
            column_stats=stats,
        )
    }
    recs_asc = recommend_indexes(extract_query_structure(sql_order, asc_tbl), asc_tbl)
    assert any(
        r.columns == ("status", "listed_at") and not r.include_columns and "listed_at DESC" in r.ddl
        for r in recs_asc
    )

    desc_tbl = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_500,
            indexes=(
                IndexInfo(
                    name="idx_veh_status_listed_desc",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("status", "listed_at"),
                    indoption=(0, 1),
                ),
            ),
            column_stats=stats,
        )
    }
    recs_desc = recommend_indexes(extract_query_structure(sql_order, desc_tbl), desc_tbl)
    assert not any(
        r.columns == ("status", "listed_at") and not r.include_columns for r in recs_desc
    )

    gin_tbl = {
        "maintenance_records": TableInfo(
            schema="public",
            name="maintenance_records",
            estimated_rows=600_000,
            pages=6_000,
            indexes=(
                IndexInfo(
                    name="idx_maint_notes_jsonb",
                    table_name="maintenance_records",
                    access_method="gin",
                    key_columns=("notes",),
                    definition="CREATE INDEX idx_maint_notes_jsonb ON public.maintenance_records USING gin (notes jsonb_ops)",
                ),
            ),
        )
    }
    gin_recs = recommend_indexes(
        extract_query_structure(
            "SELECT id FROM maintenance_records WHERE notes ILIKE '%brake%';", gin_tbl
        ),
        gin_tbl,
    )
    assert len(gin_recs) == 1
    assert "gin_trgm_ops" in gin_recs[0].ddl

    quoted_tbl = {
        "Order": TableInfo(
            schema="public",
            name="Order",
            estimated_rows=50_000,
            pages=500,
            column_stats={"user": ColumnStats(name="user", n_distinct=1000.0)},
        )
    }
    quoted_recs = recommend_indexes(
        extract_query_structure('SELECT id FROM "Order" WHERE "user" = 42;', quoted_tbl),
        quoted_tbl,
    )
    assert any('ON "Order" ("user")' in r.ddl for r in quoted_recs)

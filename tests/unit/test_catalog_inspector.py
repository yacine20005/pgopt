"""Unit tests for PostgreSQL catalog index auditing."""

from __future__ import annotations

from pgopt.catalog.inspector import audit_table_indexes
from pgopt.models import ForeignKeyInfo, IndexInfo, TableInfo


def test_audit_table_indexes_detects_redundant_unused_and_missing_fk() -> None:
    tables = {
        "vehicles": TableInfo(
            schema="public",
            name="vehicles",
            estimated_rows=200_000,
            pages=2_000,
            indexes=(
                IndexInfo(
                    name="vehicles_pkey",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("id",),
                    is_primary=True,
                    is_unique=True,
                    idx_scan=100,
                ),
                IndexInfo(
                    name="idx_veh_dealer",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("dealership_id",),
                    size_bytes=4_000_000,
                    idx_scan=0,
                ),
                IndexInfo(
                    name="idx_veh_dealer_status",
                    table_name="vehicles",
                    access_method="btree",
                    key_columns=("dealership_id", "status"),
                    size_bytes=4_500_000,
                    idx_scan=25,
                ),
            ),
            foreign_keys=(
                ForeignKeyInfo(
                    name="vehicles_dealership_id_fkey",
                    table_name="vehicles",
                    columns=("dealership_id",),
                    referenced_table="dealerships",
                    referenced_columns=("id",),
                ),
                ForeignKeyInfo(
                    name="vehicles_model_id_fkey",
                    table_name="vehicles",
                    columns=("model_id",),
                    referenced_table="models",
                    referenced_columns=("id",),
                ),
            ),
        ),
        "customers": TableInfo(
            schema="public",
            name="customers",
            estimated_rows=80_000,
            pages=800,
            indexes=(
                IndexInfo(
                    name="idx_cust_city",
                    table_name="customers",
                    access_method="btree",
                    key_columns=("city",),
                    size_bytes=2_000_000,
                    idx_scan=0,
                ),
            ),
        ),
    }

    findings = audit_table_indexes(tables)
    by_rule = {(f.rule_id, f.table): f for f in findings}

    assert ("REDUNDANT_INDEX", "vehicles") in by_rule
    assert "idx_veh_dealer" in by_rule[("REDUNDANT_INDEX", "vehicles")].title

    assert ("UNUSED_INDEX", "customers") in by_rule
    # Redundant index should not be emitted twice as UNUSED_INDEX
    assert ("UNUSED_INDEX", "vehicles") not in by_rule

    assert ("UNINDEXED_FOREIGN_KEY", "vehicles") in by_rule
    assert "model_id" in by_rule[("UNINDEXED_FOREIGN_KEY", "vehicles")].title

    analytics_tbl = {
        "events": TableInfo(
            schema="analytics",
            name="events",
            estimated_rows=50_000,
            pages=500,
            indexes=(IndexInfo("idx_events_unused", "events", "btree", ("user_id",), idx_scan=0),),
            foreign_keys=(
                ForeignKeyInfo("events_acc_fk", "events", ("account_id",), "accounts", ("id",)),
            ),
        )
    }
    ns_by_rule = {f.rule_id: f for f in audit_table_indexes(analytics_tbl)}
    assert ns_by_rule["UNUSED_INDEX"].suggestion == (
        "DROP INDEX CONCURRENTLY IF EXISTS analytics.idx_events_unused;"
    )
    assert ns_by_rule["UNINDEXED_FOREIGN_KEY"].suggestion == (
        "CREATE INDEX CONCURRENTLY idx_events_account_id ON analytics.events (account_id);"
    )

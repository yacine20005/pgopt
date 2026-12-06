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


def test_audit_handles_invalid_opclass_and_partitioned_tables() -> None:
    tables = {
        "orders": TableInfo(
            schema="public",
            name="orders",
            estimated_rows=100_000,
            pages=1_000,
            indexes=(
                IndexInfo(
                    name="idx_orders_bad",
                    table_name="orders",
                    access_method="btree",
                    key_columns=("customer_id",),
                    is_valid=False,
                    idx_scan=0,
                ),
                IndexInfo(
                    name="idx_orders_cust_desc",
                    table_name="orders",
                    access_method="btree",
                    key_columns=("customer_id",),
                    indoption=(1,),
                    opclass_oids=(1978,),
                    idx_scan=50,
                ),
                IndexInfo(
                    name="idx_orders_cust_asc_status",
                    table_name="orders",
                    access_method="btree",
                    key_columns=("customer_id", "status"),
                    indoption=(0, 0),
                    opclass_oids=(1978, 1989),
                    idx_scan=50,
                ),
            ),
            foreign_keys=(
                ForeignKeyInfo("orders_cust_fk", "orders", ("customer_id",), "customers", ("id",)),
                ForeignKeyInfo("orders_prod_fk", "orders", ("product_id",), "products", ("id",)),
            ),
        ),
        "events_part": TableInfo(
            schema="public",
            name="events_part",
            estimated_rows=500_000,
            pages=5_000,
            is_partitioned=True,
            indexes=(
                IndexInfo(
                    name="idx_events_part_ts",
                    table_name="events_part",
                    access_method="btree",
                    key_columns=("created_at",),
                    idx_scan=0,
                ),
            ),
        ),
    }

    findings = audit_table_indexes(tables)
    rules = {(f.rule_id, f.table, f.severity) for f in findings}
    assert ("INVALID_INDEX", "orders", "high") in rules
    # DESC index should NOT be flagged redundant against ASC composite index
    assert not any(f.rule_id == "REDUNDANT_INDEX" for f in findings)
    # Invalid index must not satisfy orders_prod_fk, while valid orders_cust_fk is satisfied
    fk_titles = [f.title for f in findings if f.rule_id == "UNINDEXED_FOREIGN_KEY"]
    assert len(fk_titles) == 1 and "product_id" in fk_titles[0]
    # Partitioned parent table must not emit UNUSED_INDEX
    assert not any(f.rule_id == "UNUSED_INDEX" and f.table == "events_part" for f in findings)


def test_audit_quotes_reserved_and_mixed_case_identifiers() -> None:
    tables = {
        "Order": TableInfo(
            schema="SalesSchema",
            name="Order",
            estimated_rows=50_000,
            pages=500,
            indexes=(
                IndexInfo(
                    name="Idx_Unused",
                    table_name="Order",
                    access_method="btree",
                    key_columns=("user",),
                    idx_scan=0,
                ),
            ),
            foreign_keys=(
                ForeignKeyInfo(
                    name="order_group_fk",
                    table_name="Order",
                    columns=("Group",),
                    referenced_table="groups",
                    referenced_columns=("id",),
                ),
            ),
        )
    }
    by_rule = {f.rule_id: f for f in audit_table_indexes(tables)}
    assert by_rule["UNUSED_INDEX"].suggestion == (
        'DROP INDEX CONCURRENTLY IF EXISTS "SalesSchema"."Idx_Unused";'
    )
    assert by_rule["UNINDEXED_FOREIGN_KEY"].suggestion == (
        'CREATE INDEX CONCURRENTLY "idx_Order_Group" ON "SalesSchema"."Order" ("Group");'
    )

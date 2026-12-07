"""PostgreSQL system catalog inspector and index quality auditor."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

import psycopg

from pgopt.models import (
    ColumnStats,
    Finding,
    ForeignKeyInfo,
    IndexInfo,
    Severity,
    TableInfo,
)

_PG_RESERVED_WORDS = frozenset(
    {
        "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "both",
        "case", "cast", "check", "collate", "column", "constraint", "create", "current_catalog",
        "current_date", "current_role", "current_time", "current_timestamp", "current_user",
        "default", "deferrable", "desc", "distinct", "do", "else", "end", "except", "false",
        "fetch", "for", "foreign", "from", "grant", "group", "having", "in", "initially",
        "intersect", "into", "leading", "limit", "localtime", "localtimestamp", "not", "null",
        "offset", "on", "only", "or", "order", "placing", "primary", "references", "returning",
        "select", "session_user", "some", "symmetric", "table", "then", "to", "trailing", "true",
        "union", "unique", "user", "using", "variadic", "when", "where", "window", "with",
    }
)


def quote_ident(ident: str) -> str:
    """Quote a PostgreSQL identifier when mixed-case, special-char, or reserved."""
    if re.fullmatch(r"[a-z_][a-z0-9_]*", ident) and ident not in _PG_RESERVED_WORDS:
        return ident
    return '"' + ident.replace('"', '""') + '"'


def _format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def _fetch_tables(
    conn: psycopg.Connection,
    schema_list: list[str],
    names: list[str] | None,
) -> dict[str, dict[str, object]]:
    filter_clause = "AND c.relname = ANY(%s)" if names is not None else ""
    params: tuple[object, ...] = (schema_list, names) if names is not None else (schema_list,)
    table_rows: dict[str, dict[str, object]] = {}
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                n.nspname,
                c.relname,
                GREATEST(c.reltuples, 0)::bigint AS estimated_rows,
                c.relpages::bigint AS pages,
                c.relkind = 'p' AS is_partitioned
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY(%s)
              AND c.relkind IN ('r', 'p')
              {filter_clause}
            ORDER BY c.relname;
            """,
            params,
        )
        for nspname, relname, est_rows, pages, is_partitioned in cur.fetchall():
            table_rows[relname] = {
                "schema": nspname,
                "estimated_rows": int(est_rows),
                "pages": int(pages),
                "is_partitioned": bool(is_partitioned),
            }
    return table_rows


def _fetch_indexes(
    conn: psycopg.Connection,
    schema_list: list[str],
    target_names: list[str],
) -> dict[str, list[IndexInfo]]:
    indexes_by_table: dict[str, list[IndexInfo]] = defaultdict(list)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                tbl.relname AS table_name,
                idx_cls.relname AS index_name,
                am.amname AS access_method,
                ix.indnkeyatts,
                ix.indisunique,
                ix.indisprimary,
                ix.indisvalid,
                pg_get_expr(ix.indpred, ix.indrelid) AS predicate,
                pg_get_indexdef(ix.indexrelid) AS definition,
                pg_relation_size(idx_cls.oid) AS size_bytes,
                COALESCE(sui.idx_scan, 0) AS idx_scan,
                ix.indoption::int2[] AS indoption,
                ix.indclass::oid[] AS opclass_oids,
                array_agg(COALESCE(att.attname, '<expr>') ORDER BY k.ord) AS all_cols
            FROM pg_index ix
            JOIN pg_class tbl ON tbl.oid = ix.indrelid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            JOIN pg_class idx_cls ON idx_cls.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = idx_cls.relam
            LEFT JOIN pg_stat_user_indexes sui ON sui.indexrelid = ix.indexrelid
            CROSS JOIN LATERAL unnest(ix.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
            LEFT JOIN pg_attribute att
                ON att.attrelid = tbl.oid AND att.attnum = k.attnum AND k.attnum > 0
            WHERE n.nspname = ANY(%s)
              AND tbl.relname = ANY(%s)
            GROUP BY
                tbl.relname, idx_cls.relname, idx_cls.oid, am.amname,
                ix.indnkeyatts, ix.indisunique, ix.indisprimary, ix.indisvalid,
                ix.indpred, ix.indrelid, ix.indexrelid, ix.indoption, ix.indclass,
                sui.idx_scan
            ORDER BY tbl.relname, idx_cls.relname;
            """,
            (schema_list, target_names),
        )
        for (
            tbl_name,
            idx_name,
            am_name,
            nkeyatts,
            is_unique,
            is_primary,
            is_valid,
            predicate,
            definition,
            size_bytes,
            idx_scan,
            indoption,
            opclass_oids,
            all_cols,
        ) in cur.fetchall():
            cols = list(all_cols or ())
            indexes_by_table[tbl_name].append(
                IndexInfo(
                    name=idx_name,
                    table_name=tbl_name,
                    access_method=am_name,
                    key_columns=tuple(cols[: int(nkeyatts)]),
                    include_columns=tuple(cols[int(nkeyatts) :]),
                    is_unique=bool(is_unique),
                    is_primary=bool(is_primary),
                    is_valid=bool(is_valid),
                    predicate=predicate,
                    definition=definition,
                    size_bytes=int(size_bytes),
                    idx_scan=int(idx_scan),
                    indoption=tuple(int(x) for x in (indoption or ())),
                    opclass_oids=tuple(int(x) for x in (opclass_oids or ())),
                )
            )
    return indexes_by_table


def _fetch_foreign_keys(
    conn: psycopg.Connection,
    schema_list: list[str],
    target_names: list[str],
) -> dict[str, list[ForeignKeyInfo]]:
    fks_by_table: dict[str, list[ForeignKeyInfo]] = defaultdict(list)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                con.conname,
                tbl.relname AS table_name,
                ref_tbl.relname AS referenced_table,
                array_agg(local_att.attname ORDER BY u.ord) AS local_cols,
                array_agg(ref_att.attname ORDER BY u.ord) AS ref_cols
            FROM pg_constraint con
            JOIN pg_class tbl ON tbl.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            JOIN pg_class ref_tbl ON ref_tbl.oid = con.confrelid
            CROSS JOIN LATERAL unnest(con.conkey, con.confkey)
                WITH ORDINALITY AS u(local_attnum, ref_attnum, ord)
            JOIN pg_attribute local_att
                ON local_att.attrelid = con.conrelid AND local_att.attnum = u.local_attnum
            JOIN pg_attribute ref_att
                ON ref_att.attrelid = con.confrelid AND ref_att.attnum = u.ref_attnum
            WHERE con.contype = 'f'
              AND n.nspname = ANY(%s)
              AND tbl.relname = ANY(%s)
            GROUP BY con.conname, tbl.relname, ref_tbl.relname
            ORDER BY tbl.relname, con.conname;
            """,
            (schema_list, target_names),
        )
        for conname, tbl_name, ref_tbl, local_cols, ref_cols in cur.fetchall():
            fks_by_table[tbl_name].append(
                ForeignKeyInfo(
                    name=conname,
                    table_name=tbl_name,
                    columns=tuple(local_cols),
                    referenced_table=ref_tbl,
                    referenced_columns=tuple(ref_cols),
                )
            )
    return fks_by_table


def _fetch_column_stats_and_not_null(
    conn: psycopg.Connection,
    schema_list: list[str],
    target_names: list[str],
) -> tuple[dict[str, dict[str, ColumnStats]], dict[str, set[str]]]:
    stats_by_table: dict[str, dict[str, ColumnStats]] = defaultdict(dict)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                tablename,
                attname,
                null_frac,
                n_distinct,
                most_common_vals::text::text[],
                most_common_freqs
            FROM pg_stats
            WHERE schemaname = ANY(%s)
              AND tablename = ANY(%s)
            ORDER BY tablename, attname;
            """,
            (schema_list, target_names),
        )
        for tbl_name, attname, null_frac, n_distinct, mcv_raw, mcf_raw in cur.fetchall():
            mcv = tuple(str(v) if v is not None else "" for v in mcv_raw) if mcv_raw else ()
            mcf = tuple(float(x) for x in mcf_raw) if mcf_raw else ()
            stats_by_table[tbl_name][attname] = ColumnStats(
                name=attname,
                null_frac=float(null_frac or 0.0),
                n_distinct=float(n_distinct or 0.0),
                most_common_vals=mcv,
                most_common_freqs=mcf,
            )

    not_null_by_table: dict[str, set[str]] = defaultdict(set)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT tbl.relname AS table_name, att.attname
            FROM pg_attribute att
            JOIN pg_class tbl ON tbl.oid = att.attrelid
            JOIN pg_namespace n ON n.oid = tbl.relnamespace
            WHERE n.nspname = ANY(%s)
              AND tbl.relname = ANY(%s)
              AND att.attnum > 0
              AND NOT att.attisdropped
              AND att.attnotnull
            ORDER BY tbl.relname, att.attnum;
            """,
            (schema_list, target_names),
        )
        for tbl_name, attname in cur.fetchall():
            not_null_by_table[tbl_name].add(attname)

    return stats_by_table, not_null_by_table


def inspect_tables(
    conn: psycopg.Connection,
    table_names: Iterable[str] | None = None,
    schema: str = "public",
    schemas: Iterable[str] | None = None,
) -> dict[str, TableInfo]:
    """Inspect tables, indexes, foreign keys, and pg_stats metadata from PostgreSQL catalogs."""
    schema_list = sorted({s.strip() for s in schemas if s.strip()}) if schemas else [schema]
    names = sorted({name.strip() for name in table_names if name.strip()}) if table_names else None

    table_rows = _fetch_tables(conn, schema_list, names)
    if not table_rows:
        return {}

    target_names = sorted(table_rows)
    indexes_by_table = _fetch_indexes(conn, schema_list, target_names)
    fks_by_table = _fetch_foreign_keys(conn, schema_list, target_names)
    stats_by_table, not_null_by_table = _fetch_column_stats_and_not_null(
        conn, schema_list, target_names
    )

    return {
        tbl_name: TableInfo(
            schema=str(meta["schema"]),
            name=tbl_name,
            estimated_rows=int(meta["estimated_rows"]),
            pages=int(meta["pages"]),
            indexes=tuple(indexes_by_table.get(tbl_name, ())),
            foreign_keys=tuple(fks_by_table.get(tbl_name, ())),
            column_stats=dict(stats_by_table.get(tbl_name, {})),
            not_null_columns=frozenset(not_null_by_table.get(tbl_name, ())),
            is_partitioned=bool(meta["is_partitioned"]),
        )
        for tbl_name, meta in table_rows.items()
    }


def _is_covered_by(candidate: IndexInfo, other: IndexInfo) -> bool:
    """Return True if `candidate` is a strict prefix/duplicate of `other`."""
    if candidate.name == other.name or not other.is_valid:
        return False
    if candidate.access_method != other.access_method:
        return False
    if (candidate.predicate or "") != (other.predicate or ""):
        return False
    if "<expr>" in candidate.key_columns:
        return False
    n_keys = len(candidate.key_columns)
    if n_keys > len(other.key_columns):
        return False
    if other.key_columns[:n_keys] != candidate.key_columns:
        return False
    if (
        candidate.indoption
        and other.indoption
        and other.indoption[:n_keys] != candidate.indoption[:n_keys]
    ):
        return False
    if (
        candidate.opclass_oids
        and other.opclass_oids
        and other.opclass_oids[:n_keys] != candidate.opclass_oids[:n_keys]
    ):
        return False
    if candidate.key_columns == other.key_columns and candidate.is_unique and not other.is_unique:
        return False
    other_all_cols = set(other.key_columns) | set(other.include_columns)
    return set(candidate.include_columns).issubset(other_all_cols)


def audit_table_indexes(tables: dict[str, TableInfo]) -> list[Finding]:
    """Audit catalog TableInfo objects for invalid, redundant, unused, and missing FK indexes."""
    findings: list[Finding] = []
    severity_order: dict[Severity, int] = {"high": 0, "medium": 1, "low": 2, "info": 3}

    for table_name in sorted(tables):
        table = tables[table_name]
        schema_prefix = (
            f"{quote_ident(table.schema)}." if table.schema and table.schema != "public" else ""
        )
        redundant_names: set[str] = set()
        invalid_names: set[str] = set()

        # 0. Invalid indexes (typically from interrupted CREATE INDEX CONCURRENTLY)
        for idx in table.indexes:
            if not idx.is_valid:
                invalid_names.add(idx.name)
                findings.append(
                    Finding(
                        rule_id="INVALID_INDEX",
                        severity="high",
                        title=f"Invalid index '{idx.name}' on {table_name}",
                        message=(
                            f"Index '{idx.name}' on '{table_name}' is marked INVALID in pg_index "
                            "(not usable by queries while still adding write overhead)."
                        ),
                        table=table_name,
                        suggestion=f"DROP INDEX CONCURRENTLY IF EXISTS {schema_prefix}{quote_ident(idx.name)};",
                        metrics={"size_bytes": idx.size_bytes},
                    )
                )

        # 1. Redundant prefix / duplicate indexes
        for idx in table.indexes:
            if idx.is_primary or idx.is_unique or idx.name in invalid_names:
                continue
            covering = [
                other
                for other in table.indexes
                if _is_covered_by(idx, other)
                and (
                    len(other.key_columns) > len(idx.key_columns)
                    or len(other.include_columns) > len(idx.include_columns)
                    or other.name < idx.name
                )
            ]
            if covering:
                covering_names = ", ".join(sorted(c.name for c in covering))
                redundant_names.add(idx.name)
                findings.append(
                    Finding(
                        rule_id="REDUNDANT_INDEX",
                        severity="medium",
                        title=f"Redundant index '{idx.name}' on {table_name}",
                        message=(
                            f"Index '{idx.name}' ({', '.join(idx.key_columns)}) on '{table_name}' "
                            f"is covered by '{covering_names}' and adds write overhead "
                            f"({_format_bytes(idx.size_bytes)})."
                        ),
                        table=table_name,
                        suggestion=f"DROP INDEX CONCURRENTLY IF EXISTS {schema_prefix}{quote_ident(idx.name)};",
                        metrics={"size_bytes": idx.size_bytes, "idx_scan": idx.idx_scan},
                    )
                )

        # 2. Unused secondary indexes (idx_scan == 0); skip partitioned parents where scans sit on children
        if not table.is_partitioned:
            for idx in table.indexes:
                if (
                    idx.is_primary
                    or idx.is_unique
                    or idx.name in redundant_names
                    or idx.name in invalid_names
                ):
                    continue
                if idx.idx_scan == 0:
                    findings.append(
                        Finding(
                            rule_id="UNUSED_INDEX",
                            severity="low",
                            title=f"Unused index '{idx.name}' on {table_name}",
                            message=(
                                f"Index '{idx.name}' ({', '.join(idx.key_columns)}) on '{table_name}' "
                                f"has 0 recorded scans ({_format_bytes(idx.size_bytes)}). "
                                "Verify pg_stat_reset() history before dropping in production."
                            ),
                            table=table_name,
                            suggestion=f"DROP INDEX CONCURRENTLY IF EXISTS {schema_prefix}{quote_ident(idx.name)};",
                            metrics={"size_bytes": idx.size_bytes, "idx_scan": 0},
                        )
                    )

        # 3. Unindexed foreign keys (invalid indexes cannot satisfy FK lookups)
        for fk in table.foreign_keys:
            covered = any(
                idx.is_valid
                and idx.access_method == "btree"
                and idx.predicate is None
                and idx.key_columns[: len(fk.columns)] == fk.columns
                for idx in table.indexes
            )
            if not covered:
                cols_sql = ", ".join(fk.columns)
                cols_ddl = ", ".join(quote_ident(c) for c in fk.columns)
                idx_name = f"idx_{table_name}_{'_'.join(fk.columns)}"
                severity: Severity = "medium" if table.estimated_rows >= 10_000 else "low"
                findings.append(
                    Finding(
                        rule_id="UNINDEXED_FOREIGN_KEY",
                        severity=severity,
                        title=f"Unindexed foreign key ({cols_sql}) on {table_name}",
                        message=(
                            f"Foreign key '{fk.name}' ({cols_sql} -> {fk.referenced_table}) on "
                            f"'{table_name}' (~{table.estimated_rows:,} rows) has no leading B-tree "
                            "index, slowing joins and parent deletes."
                        ),
                        table=table_name,
                        suggestion=(
                            f"CREATE INDEX CONCURRENTLY {quote_ident(idx_name)} "
                            f"ON {schema_prefix}{quote_ident(table_name)} ({cols_ddl});"
                        ),
                        metrics={"table_rows": table.estimated_rows},
                    )
                )

    findings.sort(key=lambda f: (severity_order[f.severity], f.rule_id, f.table or "", f.title))
    return findings


def audit_indexes(conn: psycopg.Connection, schema: str = "public") -> list[Finding]:
    """Inspect all tables in the schema and return index audit findings."""
    tables = inspect_tables(conn, schema=schema)
    return audit_table_indexes(tables)

"""PostgreSQL system catalog inspector and index quality auditor."""

from __future__ import annotations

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


def _parse_pg_array_text(raw: str | None) -> tuple[str, ...]:
    """Parse PostgreSQL's text representation of an array (e.g. pg_stats.most_common_vals)."""
    if not raw:
        return ()
    text = raw.strip()
    if len(text) < 2 or not (text.startswith("{") and text.endswith("}")):
        return ()
    inner = text[1:-1]
    if not inner:
        return ()

    items: list[str] = []
    buf: list[str] = []
    in_quotes = False
    was_quoted = False
    i = 0
    n = len(inner)

    while i < n:
        ch = inner[i]
        if in_quotes:
            if ch == "\\":
                if i + 1 < n:
                    buf.append(inner[i + 1])
                    i += 1
            elif ch == '"':
                if i + 1 < n and inner[i + 1] == '"':
                    buf.append('"')
                    i += 1
                else:
                    in_quotes = False
            else:
                buf.append(ch)
        else:
            if ch == '"':
                in_quotes = True
                was_quoted = True
            elif ch == ",":
                val = "".join(buf)
                items.append("" if (val == "NULL" and not was_quoted) else val)
                buf.clear()
                was_quoted = False
            else:
                buf.append(ch)
        i += 1

    val = "".join(buf)
    items.append("" if (val == "NULL" and not was_quoted) else val)
    return tuple(items)


def _format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{num_bytes} B"


def inspect_tables(
    conn: psycopg.Connection,
    table_names: Iterable[str] | None = None,
    schema: str = "public",
) -> dict[str, TableInfo]:
    """Inspect tables, indexes, foreign keys, and pg_stats metadata from PostgreSQL catalogs."""
    names = sorted({name.strip() for name in table_names if name.strip()}) if table_names else None
    filter_clause = "AND c.relname = ANY(%s)" if names is not None else ""
    params: tuple[object, ...] = (schema, names) if names is not None else (schema,)

    table_rows: dict[str, dict[str, object]] = {}
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
                c.relname,
                GREATEST(c.reltuples, 0)::bigint AS estimated_rows,
                c.relpages::bigint AS pages,
                pg_relation_size(c.oid) AS relation_size_bytes,
                pg_indexes_size(c.oid) AS index_size_bytes,
                pg_total_relation_size(c.oid) AS total_size_bytes,
                st.last_analyze
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_tables st ON st.relid = c.oid
            WHERE n.nspname = %s
              AND c.relkind IN ('r', 'p')
              {filter_clause}
            ORDER BY c.relname;
            """,
            params,
        )
        for relname, est_rows, pages, rel_sz, idx_sz, tot_sz, last_analyze in cur.fetchall():
            table_rows[relname] = {
                "estimated_rows": int(est_rows),
                "pages": int(pages),
                "relation_size_bytes": int(rel_sz),
                "index_size_bytes": int(idx_sz),
                "total_size_bytes": int(tot_sz),
                "last_analyze": last_analyze,
            }

    if not table_rows:
        return {}

    target_names = sorted(table_rows.keys())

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
            WHERE n.nspname = %s
              AND tbl.relname = ANY(%s)
            GROUP BY
                tbl.relname, idx_cls.relname, idx_cls.oid, am.amname,
                ix.indnkeyatts, ix.indisunique, ix.indisprimary, ix.indisvalid,
                ix.indpred, ix.indrelid, ix.indexrelid, sui.idx_scan
            ORDER BY tbl.relname, idx_cls.relname;
            """,
            (schema, target_names),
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
            all_cols,
        ) in cur.fetchall():
            cols = list(all_cols or ())
            key_cols = tuple(cols[: int(nkeyatts)])
            inc_cols = tuple(cols[int(nkeyatts) :])
            indexes_by_table[tbl_name].append(
                IndexInfo(
                    name=idx_name,
                    table_name=tbl_name,
                    access_method=am_name,
                    key_columns=key_cols,
                    include_columns=inc_cols,
                    is_unique=bool(is_unique),
                    is_primary=bool(is_primary),
                    is_valid=bool(is_valid),
                    predicate=predicate,
                    definition=definition,
                    size_bytes=int(size_bytes),
                    idx_scan=int(idx_scan),
                )
            )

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
              AND n.nspname = %s
              AND tbl.relname = ANY(%s)
            GROUP BY con.conname, tbl.relname, ref_tbl.relname
            ORDER BY tbl.relname, con.conname;
            """,
            (schema, target_names),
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

    stats_by_table: dict[str, dict[str, ColumnStats]] = defaultdict(dict)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                tablename,
                attname,
                null_frac,
                n_distinct,
                most_common_vals::text,
                most_common_freqs,
                correlation
            FROM pg_stats
            WHERE schemaname = %s
              AND tablename = ANY(%s)
            ORDER BY tablename, attname;
            """,
            (schema, target_names),
        )
        for tbl_name, attname, null_frac, n_distinct, mcv_raw, mcf_raw, corr in cur.fetchall():
            mcv = _parse_pg_array_text(mcv_raw)
            mcf = tuple(float(x) for x in mcf_raw) if mcf_raw else ()
            stats_by_table[tbl_name][attname] = ColumnStats(
                name=attname,
                null_frac=float(null_frac or 0.0),
                n_distinct=float(n_distinct or 0.0),
                most_common_vals=mcv,
                most_common_freqs=mcf,
                correlation=float(corr) if corr is not None else None,
            )

    result: dict[str, TableInfo] = {}
    for tbl_name, meta in table_rows.items():
        result[tbl_name] = TableInfo(
            schema=schema,
            name=tbl_name,
            estimated_rows=int(meta["estimated_rows"]),
            pages=int(meta["pages"]),
            relation_size_bytes=int(meta["relation_size_bytes"]),
            index_size_bytes=int(meta["index_size_bytes"]),
            total_size_bytes=int(meta["total_size_bytes"]),
            last_analyze=meta["last_analyze"],  # type: ignore[arg-type]
            indexes=tuple(indexes_by_table.get(tbl_name, ())),
            foreign_keys=tuple(fks_by_table.get(tbl_name, ())),
            column_stats=dict(stats_by_table.get(tbl_name, {})),
        )
    return result


def _is_covered_by(candidate: IndexInfo, other: IndexInfo) -> bool:
    """Return True if `candidate` is a strict prefix/duplicate of `other`."""
    if candidate.name == other.name:
        return False
    if candidate.access_method != other.access_method:
        return False
    if (candidate.predicate or "") != (other.predicate or ""):
        return False
    if "<expr>" in candidate.key_columns:
        return False
    if len(candidate.key_columns) > len(other.key_columns):
        return False
    if other.key_columns[: len(candidate.key_columns)] != candidate.key_columns:
        return False
    if candidate.key_columns == other.key_columns and candidate.is_unique and not other.is_unique:
        return False
    other_all_cols = set(other.key_columns) | set(other.include_columns)
    return set(candidate.include_columns).issubset(other_all_cols)


def audit_table_indexes(tables: dict[str, TableInfo]) -> list[Finding]:
    """Audit catalog TableInfo objects for redundant, unused, and missing FK indexes."""
    findings: list[Finding] = []
    severity_order: dict[Severity, int] = {"high": 0, "medium": 1, "low": 2, "info": 3}

    for table_name in sorted(tables):
        table = tables[table_name]
        redundant_names: set[str] = set()

        # 1. Redundant prefix / duplicate indexes
        for idx in table.indexes:
            if idx.is_primary or idx.is_unique:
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
                        suggestion=f"DROP INDEX CONCURRENTLY IF EXISTS {idx.name};",
                        metrics={"size_bytes": idx.size_bytes, "idx_scan": idx.idx_scan},
                    )
                )

        # 2. Unused secondary indexes (idx_scan == 0)
        for idx in table.indexes:
            if idx.is_primary or idx.is_unique or idx.name in redundant_names:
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
                        suggestion=f"DROP INDEX CONCURRENTLY IF EXISTS {idx.name};",
                        metrics={"size_bytes": idx.size_bytes, "idx_scan": 0},
                    )
                )

        # 3. Unindexed foreign keys
        for fk in table.foreign_keys:
            covered = any(
                idx.access_method == "btree"
                and idx.predicate is None
                and idx.key_columns[: len(fk.columns)] == fk.columns
                for idx in table.indexes
            )
            if not covered:
                cols_sql = ", ".join(fk.columns)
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
                            f"CREATE INDEX CONCURRENTLY {idx_name} ON {table_name} ({cols_sql});"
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

"""Catalog-aware SQL index advisor (E-R-S ordering, partial, covering, FK, and GIN trigram)."""

from __future__ import annotations

import re

from pgopt.catalog.inspector import quote_ident
from pgopt.models import ColumnStats, IndexRecommendation, TableInfo
from pgopt.sql_analysis.extractor import PredicateInfo, QueryStructure

_MIN_INDEX_TABLE_ROWS = 500


def _sanitize_ident(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", name).strip("_").lower()


def _effective_n_distinct(stats: ColumnStats | None, table_rows: int) -> float:
    """Convert PostgreSQL pg_stats.n_distinct into an estimated distinct count."""
    if stats is None:
        return 1.0
    if stats.n_distinct < 0:
        return max(1.0, abs(stats.n_distinct) * max(table_rows, 1))
    return max(1.0, stats.n_distinct)


def _mcv_frequency(stats: ColumnStats | None, literal: str | None) -> float | None:
    if stats is None or literal is None or not stats.most_common_vals:
        return None
    for val, freq in zip(stats.most_common_vals, stats.most_common_freqs, strict=False):
        if val == literal:
            return freq
    return None


def _format_where_literal(literal: str) -> str:
    if re.fullmatch(r"-?\d+(?:\.\d+)?", literal):
        return literal
    escaped = literal.replace("'", "''")
    return f"'{escaped}'"


def _normalize_predicate(pred: str) -> str:
    no_casts = re.sub(r"::[a-z0-9_]+(?:\s+varying)?", " ", pred, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", no_casts.replace("(", "").replace(")", "")).strip()
    return re.sub(r"\s*=\s*", " = ", cleaned).lower()


def _is_already_indexed(
    table: TableInfo,
    columns: tuple[str, ...],
    include_columns: tuple[str, ...],
    access_method: str,
    where_clause: str | None,
    desc_columns: set[str] | None = None,
) -> bool:
    """Return True if an existing index already covers the proposed index shape."""
    desc_set = desc_columns or set()
    for idx in table.indexes:
        if not idx.is_valid or idx.access_method != access_method:
            continue
        if where_clause is None and idx.predicate is not None:
            continue
        if access_method == "gin":
            if idx.key_columns == columns and (
                not idx.definition or "gin_trgm_ops" in idx.definition.lower()
            ):
                return True
            continue
        if idx.definition and "_pattern_ops" in idx.definition.lower():
            continue
        if idx.key_columns[: len(columns)] != columns:
            continue
        if (
            len(columns) > 1
            and len(idx.indoption) >= len(columns)
            and any(
                bool(idx.indoption[i] & 1) != (col in desc_set) for i, col in enumerate(columns)
            )
        ):
            continue
        if include_columns:
            covered = set(idx.key_columns) | set(idx.include_columns)
            if not set(include_columns).issubset(covered):
                continue
        if idx.predicate is None or (
            where_clause is not None
            and _normalize_predicate(idx.predicate) == _normalize_predicate(where_clause)
        ):
            return True
    return False


def _build_ddl(
    table: str,
    columns: tuple[str, ...],
    *,
    schema: str = "public",
    include_columns: tuple[str, ...] = (),
    access_method: str = "btree",
    where_clause: str | None = None,
    desc_columns: set[str] | None = None,
) -> tuple[str, str]:
    """Return (standard_create_ddl, concurrent_create_ddl)."""
    suffix_parts = [_sanitize_ident(table), *(_sanitize_ident(c) for c in columns)]
    if include_columns:
        suffix_parts.append("cov")
    if where_clause:
        suffix_parts.append("part")
    if access_method != "btree":
        suffix_parts.append(access_method)
    idx_name = quote_ident("idx_" + "_".join(suffix_parts)[:58])

    if access_method == "gin":
        col_list = ", ".join(f"{quote_ident(col)} gin_trgm_ops" for col in columns)
        using_clause = " USING gin"
    else:
        desc_set = desc_columns or set()
        col_list = ", ".join(
            f"{quote_ident(col)} DESC" if col in desc_set else quote_ident(col)
            for col in columns
        )
        using_clause = ""

    quoted_table = quote_ident(table)
    qualified_table = (
        f"{quote_ident(schema)}.{quoted_table}" if schema != "public" else quoted_table
    )
    inc_list = ", ".join(quote_ident(col) for col in include_columns)
    inc_clause = f" INCLUDE ({inc_list})" if include_columns else ""
    where_sql = f" WHERE {where_clause}" if where_clause else ""

    ddl = (
        f"CREATE INDEX {idx_name} ON {qualified_table}{using_clause} "
        f"({col_list}){inc_clause}{where_sql};"
    )
    concurrent_ddl = (
        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx_name} "
        f"ON {qualified_table}{using_clause} ({col_list}){inc_clause}{where_sql};"
    )
    return ddl, concurrent_ddl


def _add_candidate(
    candidates: list[IndexRecommendation],
    seen_ddls: set[str],
    table_info: TableInfo,
    columns: tuple[str, ...],
    *,
    include_columns: tuple[str, ...] = (),
    access_method: str = "btree",
    where_clause: str | None = None,
    desc_columns: set[str] | None = None,
    rationale: str,
) -> None:
    if not columns:
        return
    if _is_already_indexed(
        table_info,
        columns,
        include_columns,
        access_method,
        where_clause,
        desc_columns=desc_columns,
    ):
        return
    ddl, concurrent_ddl = _build_ddl(
        table_info.name,
        columns,
        schema=table_info.schema,
        include_columns=include_columns,
        access_method=access_method,
        where_clause=where_clause,
        desc_columns=desc_columns,
    )
    if ddl in seen_ddls:
        return
    seen_ddls.add(ddl)
    candidates.append(
        IndexRecommendation(
            table=table_info.name,
            columns=columns,
            include_columns=include_columns,
            access_method=access_method,
            where_clause=where_clause,
            ddl=ddl,
            concurrent_ddl=concurrent_ddl,
            rationale=rationale,
            schema=table_info.schema,
        )
    )


def recommend_indexes(
    query: QueryStructure,
    tables: dict[str, TableInfo],
    *,
    pg_trgm_available: bool = True,
) -> list[IndexRecommendation]:
    """Synthesize candidate indexes from query AST and pg_stats catalog metadata."""
    candidates: list[IndexRecommendation] = []
    seen_ddls: set[str] = set()

    preds_by_table: dict[str, list[PredicateInfo]] = {}
    for pred in query.predicates:
        if pred.table:
            preds_by_table.setdefault(pred.table, []).append(pred)

    for table_name in sorted(set(query.tables.values())):
        table_info = tables.get(table_name)
        if table_info is None or table_info.estimated_rows < _MIN_INDEX_TABLE_ROWS:
            continue

        table_preds = preds_by_table.get(table_name, [])
        and_preds = [p for p in table_preds if not p.in_or]
        or_preds = [p for p in table_preds if p.in_or]

        eq_cols = list(
            dict.fromkeys(p.column for p in and_preds if p.op in ("eq", "in"))
        )
        # Order equality columns by highest n_distinct first to narrow search space rapidly.
        eq_cols.sort(
            key=lambda c: -_effective_n_distinct(
                table_info.column_stats.get(c), table_info.estimated_rows
            )
        )
        range_cols = list(
            dict.fromkeys(
                p.column
                for p in and_preds
                if p.op in ("range", "like_prefix") and p.column not in eq_cols
            )
        )
        order_items = [
            o for o in query.order_by if o.table == table_name and o.column not in eq_cols
        ]
        order_cols = list(dict.fromkeys(o.column for o in order_items))
        desc_cols = {o.column for o in order_items if o.descending}

        # 1. Standard Equality -> Range -> Sort (E-R-S) composite B-tree
        ers_cols = tuple(dict.fromkeys([*eq_cols, *range_cols, *order_cols]))
        like_prefix_note = (
            " (Note: prefix LIKE under non-C locales requires text_pattern_ops / varchar_pattern_ops.)"
            if any(p.op == "like_prefix" and p.column in ers_cols for p in and_preds)
            else ""
        )
        if ers_cols:
            _add_candidate(
                candidates,
                seen_ddls,
                table_info,
                ers_cols,
                desc_columns=desc_cols,
                rationale=(
                    "Composite B-tree ordered Equality -> Range -> Sort "
                    f"({', '.join(ers_cols)}) using pg_stats selectivity.{like_prefix_note}"
                ),
            )

        # 2. E-S-R alternative when ORDER BY + LIMIT can stop early in index order
        if query.has_limit and eq_cols and range_cols and order_cols:
            esr_cols = tuple(dict.fromkeys([*eq_cols, *order_cols, *range_cols]))
            if esr_cols != ers_cols:
                _add_candidate(
                    candidates,
                    seen_ddls,
                    table_info,
                    esr_cols,
                    desc_columns=desc_cols,
                    rationale=(
                        "Limit-oriented Equality -> Sort -> Range index to satisfy ORDER BY "
                        f"and terminate after LIMIT rows.{like_prefix_note}"
                    ),
                )

        # 3. Partial index on rare MCV value of a low-cardinality categorical column
        for pred in and_preds:
            if pred.op != "eq" or pred.literal_value is None:
                continue
            stats = table_info.column_stats.get(pred.column)
            if stats is None or not (0 < stats.n_distinct <= 20):
                continue
            freq = _mcv_frequency(stats, pred.literal_value)
            if freq is not None and freq <= 0.10:
                val_sql = (
                    pred.literal_sql
                    if pred.literal_sql is not None
                    else _format_where_literal(pred.literal_value)
                )
                where_expr = f"{pred.column} = {val_sql}"
                other_cols = tuple(
                    c for c in [*eq_cols, *range_cols, *order_cols] if c != pred.column
                ) or (pred.column,)
                _add_candidate(
                    candidates,
                    seen_ddls,
                    table_info,
                    other_cols,
                    where_clause=where_expr,
                    desc_columns=desc_cols,
                    rationale=(
                        f"Partial index for rare predicate `{where_expr}` "
                        f"(~{freq * 100:.1f}% of rows in pg_stats): smaller index footprint."
                    ),
                )
                if not query.select_star and not _is_already_indexed(
                    table_info, other_cols, (), "btree", where_expr
                ):
                    proj = query.projected_columns.get(table_name, ())
                    extra_inc = tuple(c for c in proj if c not in other_cols)
                    if 1 <= len(extra_inc) <= 4:
                        _add_candidate(
                            candidates,
                            seen_ddls,
                            table_info,
                            other_cols,
                            include_columns=extra_inc,
                            where_clause=where_expr,
                            desc_columns=desc_cols,
                            rationale=(
                                f"Partial covering index INCLUDE ({', '.join(extra_inc)}) for "
                                f"rare predicate `{where_expr}` (~{freq * 100:.1f}% of rows): "
                                "compact Index-Only Scan footprint."
                            ),
                        )

        # 4. Covering INCLUDE index for Index-Only Scan when query projects explicit columns
        if not query.select_star and ers_cols:
            proj = query.projected_columns.get(table_name, ())
            extra_inc = tuple(c for c in proj if c not in ers_cols)
            if 1 <= len(extra_inc) <= 4:
                _add_candidate(
                    candidates,
                    seen_ddls,
                    table_info,
                    ers_cols,
                    include_columns=extra_inc,
                    desc_columns=desc_cols,
                    rationale=(
                        f"Covering index INCLUDE ({', '.join(extra_inc)}) to satisfy "
                        "projection via Index-Only Scan without heap fetches."
                    ),
                )

        # 5. Trigram GIN index for leading-wildcard LIKE / case-insensitive ILIKE
        trgm_warn = (
            ""
            if pg_trgm_available
            else " Warning: pg_trgm extension is not installed (`CREATE EXTENSION pg_trgm;` required)."
        )
        for pred in table_preds:
            if pred.op == "like_leading":
                _add_candidate(
                    candidates,
                    seen_ddls,
                    table_info,
                    (pred.column,),
                    access_method="gin",
                    rationale=(
                        f"GIN trigram index (pg_trgm) accelerates pattern matching `{pred.raw_sql}` "
                        f"(leading wildcards or case-insensitive ILIKE) where standard B-tree cannot help.{trgm_warn}"
                    ),
                )

        # 5b. Single-column B-tree indexes for OR predicates (usable via BitmapOr)
        for pred in or_preds:
            if pred.op in ("eq", "in", "range", "like_prefix"):
                _add_candidate(
                    candidates,
                    seen_ddls,
                    table_info,
                    (pred.column,),
                    rationale=(
                        f"Single-column B-tree on OR predicate `{pred.column}` "
                        f"on '{table_name}' for BitmapOr scan."
                    ),
                )

        # 6. Join / foreign-key index candidates
        join_cols: list[str] = []
        for jk in query.join_keys:
            if jk.left_table == table_name and jk.left_col not in join_cols:
                join_cols.append(jk.left_col)
            if jk.right_table == table_name and jk.right_col not in join_cols:
                join_cols.append(jk.right_col)

        for jcol in join_cols:
            _add_candidate(
                candidates,
                seen_ddls,
                table_info,
                (jcol,),
                rationale=f"B-tree index on join key '{table_name}.{jcol}'.",
            )
            is_unique_single = any(
                (idx.is_primary or idx.is_unique) and idx.key_columns == (jcol,)
                for idx in table_info.indexes
            )
            if not (eq_cols or range_cols) and not query.select_star and not is_unique_single:
                proj = query.projected_columns.get(table_info.name, ())
                needed_cols = tuple(dict.fromkeys([*proj, *join_cols]))
                extra_inc = tuple(c for c in needed_cols if c != jcol)
                if 1 <= len(extra_inc) <= 4:
                    _add_candidate(
                        candidates,
                        seen_ddls,
                        table_info,
                        (jcol,),
                        include_columns=extra_inc,
                        rationale=(
                            f"Covering join index INCLUDE ({', '.join(extra_inc)}) on "
                            f"'{table_info.name}' for Index-Only Scan."
                        ),
                    )
            if eq_cols or range_cols:
                # Join keys are equality predicates and precede range predicates in E-R-S order.
                combo = tuple(dict.fromkeys([*eq_cols, jcol, *range_cols]))
                if len(combo) > 1:
                    _add_candidate(
                        candidates,
                        seen_ddls,
                        table_info,
                        combo,
                        rationale=(
                            f"Composite filter + join key index ({', '.join(combo)}) on "
                            f"'{table_info.name}'."
                        ),
                    )
                    if not query.select_star:
                        proj = query.projected_columns.get(table_info.name, ())
                        extra_inc = tuple(c for c in proj if c not in combo)
                        if 1 <= len(extra_inc) <= 4:
                            _add_candidate(
                                candidates,
                                seen_ddls,
                                table_info,
                                combo,
                                include_columns=extra_inc,
                                rationale=(
                                    f"Covering join index INCLUDE ({', '.join(extra_inc)}) on "
                                    f"'{table_info.name}' for Index-Only Scan."
                                ),
                            )

    return candidates

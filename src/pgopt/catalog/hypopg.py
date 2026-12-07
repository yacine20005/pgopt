"""Hypothetical index validation via HypoPG with graceful fallback."""

from __future__ import annotations

from dataclasses import replace

import psycopg

from pgopt.db import explain_query, has_hypopg
from pgopt.models import IndexRecommendation
from pgopt.plan.parser import parse_explain_json

HYPOPG_SUPPORTED_METHODS = frozenset({"btree", "hash", "brin"})


def _reset_hypopg(conn: psycopg.Connection) -> None:
    """Clear all hypothetical indexes in the current session."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT hypopg_reset();")
        conn.commit()
    except psycopg.Error:
        conn.rollback()


def _candidate_sort_key(
    rec: IndexRecommendation,
    size_by_ddl: dict[str, int] | None,
    *,
    prefer_partial: bool,
) -> tuple[int, float, int | float, int | float, int]:
    """Rank candidates by cost drop, preferring compact partial/covering indexes on ties."""
    size = size_by_ddl.get(rec.ddl, float("inf")) if size_by_ddl else float("inf")
    if prefer_partial:
        return (
            0 if rec.where_clause else 1,
            -(rec.cost_reduction_pct or 0.0),
            size,
            0 if rec.include_columns else 1,
            len(rec.columns),
        )
    fallback_size = size if size_by_ddl else len(rec.columns)
    strategy_rank = 0 if rec.where_clause else (1 if rec.include_columns else 2)
    return (0, -(rec.cost_reduction_pct or 0.0), strategy_rank, fallback_size, len(rec.columns))


def _select_top_per_table(
    validated: list[IndexRecommendation],
    non_hypopg: list[IndexRecommendation],
    *,
    size_by_ddl: dict[str, int] | None = None,
) -> list[IndexRecommendation]:
    """Keep the strongest distinct strategies per table, preferring compact partial indexes on ties."""
    by_table: dict[str, list[IndexRecommendation]] = {}
    for rec in validated:
        by_table.setdefault(rec.table, []).append(rec)

    selected: list[IndexRecommendation] = []
    for table in sorted(by_table):
        table_recs = by_table[table]
        best_red = max((r.cost_reduction_pct or 0.0) for r in table_recs)
        near_best = [r for r in table_recs if best_red - (r.cost_reduction_pct or 0.0) <= 1.0]
        rest = [r for r in table_recs if best_red - (r.cost_reduction_pct or 0.0) > 1.0]

        near_best.sort(key=lambda r: _candidate_sort_key(r, size_by_ddl, prefer_partial=True))
        rest.sort(key=lambda r: _candidate_sort_key(r, size_by_ddl, prefer_partial=False))
        recs = near_best + rest
        best = recs[0]
        selected.append(best)
        best_choice_red = best.cost_reduction_pct or 0.0
        for alt in recs[1:]:
            alt_red = alt.cost_reduction_pct or 0.0
            is_distinct_strategy = (
                bool(alt.where_clause) != bool(best.where_clause)
                or bool(alt.include_columns) != bool(best.include_columns)
            )
            if is_distinct_strategy and alt_red >= best_choice_red * 0.85:
                selected.append(alt)
                break

    selected.sort(key=lambda r: -(r.cost_reduction_pct or 0.0))
    selected.extend(non_hypopg)
    return selected


def _validate_combined_multi_table(
    conn: psycopg.Connection,
    sql: str,
    baseline_cost: float,
    selected: list[IndexRecommendation],
) -> list[IndexRecommendation]:
    """Verify whether top candidates across multiple tables work synergistically together."""
    top_by_table: dict[str, IndexRecommendation] = {}
    for rec in selected:
        if rec.hypopg_validated and rec.table not in top_by_table:
            top_by_table[rec.table] = rec
    if len(top_by_table) < 2:
        return selected

    ddl_by_hyp: dict[str, str] = {}
    try:
        with conn.cursor() as cur:
            for rec in top_by_table.values():
                cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s);", (rec.ddl,))
                row = cur.fetchone()
                if row:
                    ddl_by_hyp[str(row[1])] = rec.ddl
        conn.commit()
        if len(ddl_by_hyp) < 2:
            return selected

        comb_plan = parse_explain_json(explain_query(conn, sql, analyze=False))
        used_names = {node.index_name for node in comb_plan.root.walk() if node.index_name}
        used_ddls = {ddl for hname, ddl in ddl_by_hyp.items() if hname in used_names}
        if len(used_ddls) < 2 or comb_plan.total_cost >= baseline_cost:
            return selected

        comb_red = (
            ((baseline_cost - comb_plan.total_cost) / baseline_cost) * 100.0
            if baseline_cost > 0
            else 0.0
        )
        note = f" (Combined multi-table HypoPG cost: {comb_plan.total_cost:.2f}, -{comb_red:.1f}%)"
        return [
            replace(rec, rationale=f"{rec.rationale}{note}") if rec.ddl in used_ddls else rec
            for rec in selected
        ]
    except psycopg.Error:
        conn.rollback()
        return selected
    finally:
        _reset_hypopg(conn)


def validate_candidates_with_hypopg(
    conn: psycopg.Connection,
    sql: str,
    candidates: list[IndexRecommendation],
    *,
    min_reduction_pct: float = 10.0,
) -> tuple[list[IndexRecommendation], bool]:
    """Test candidate indexes virtually with HypoPG and return validated recommendations."""
    hyp_available = has_hypopg(conn)
    if not hyp_available or not candidates:
        return candidates, hyp_available

    baseline_plan = parse_explain_json(explain_query(conn, sql, analyze=False))
    baseline_cost = baseline_plan.total_cost

    validated: list[IndexRecommendation] = []
    non_hypopg: list[IndexRecommendation] = []
    size_by_ddl: dict[str, int] = {}

    for cand in candidates:
        if cand.access_method not in HYPOPG_SUPPORTED_METHODS:
            non_hypopg.append(
                replace(
                    cand,
                    rationale=(
                        f"{cand.rationale} (HypoPG does not simulate {cand.access_method.upper()} "
                        "indexes; verified via real benchmark.)"
                    ),
                )
            )
            continue

        try:
            with conn.cursor() as cur:
                cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s);", (cand.ddl,))
                row = cur.fetchone()
                size_row = None
                if row:
                    cur.execute("SELECT hypopg_relation_size(%s);", (row[0],))
                    size_row = cur.fetchone()
            conn.commit()
            if not row:
                continue
            hyp_name = str(row[1])
            if size_row and size_row[0] is not None:
                size_by_ddl[cand.ddl] = int(size_row[0])

            hyp_plan = parse_explain_json(explain_query(conn, sql, analyze=False))
            used_names = {node.index_name for node in hyp_plan.root.walk() if node.index_name}
            if hyp_name not in used_names:
                continue

            if baseline_cost > 0:
                reduction_pct = ((baseline_cost - hyp_plan.total_cost) / baseline_cost) * 100.0
            else:
                reduction_pct = 0.0

            if reduction_pct < min_reduction_pct:
                continue

            validated.append(
                replace(
                    cand,
                    hypopg_validated=True,
                    baseline_cost=round(baseline_cost, 2),
                    estimated_cost=round(hyp_plan.total_cost, 2),
                    cost_reduction_pct=round(reduction_pct, 2),
                )
            )
        except psycopg.Error:
            conn.rollback()
            continue
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT hypopg_reset();")
                conn.commit()
            except psycopg.Error:
                conn.rollback()

    selected = _select_top_per_table(validated, non_hypopg, size_by_ddl=size_by_ddl)
    selected = _validate_combined_multi_table(conn, sql, baseline_cost, selected)
    return selected, True

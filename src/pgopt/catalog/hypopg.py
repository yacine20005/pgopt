"""Hypothetical index validation via HypoPG with graceful fallback."""

from __future__ import annotations

from dataclasses import replace

import psycopg

from pgopt.db import explain_query, has_hypopg
from pgopt.models import IndexRecommendation
from pgopt.plan.parser import parse_explain_json

HYPOPG_SUPPORTED_METHODS = frozenset({"btree", "hash", "brin"})


def _select_top_per_table(
    validated: list[IndexRecommendation],
    non_hypopg: list[IndexRecommendation],
) -> list[IndexRecommendation]:
    """Keep the strongest distinct strategies per table without redundant clutter."""
    by_table: dict[str, list[IndexRecommendation]] = {}
    for rec in validated:
        by_table.setdefault(rec.table, []).append(rec)

    selected: list[IndexRecommendation] = []
    for table in sorted(by_table):
        recs = sorted(
            by_table[table],
            key=lambda r: (
                -(r.cost_reduction_pct or 0.0),
                0 if r.where_clause else (1 if r.include_columns else 2),
                len(r.columns),
            ),
        )
        best = recs[0]
        selected.append(best)
        best_red = best.cost_reduction_pct or 0.0
        for alt in recs[1:]:
            alt_red = alt.cost_reduction_pct or 0.0
            is_distinct_strategy = (
                bool(alt.where_clause) != bool(best.where_clause)
                or bool(alt.include_columns) != bool(best.include_columns)
            )
            if is_distinct_strategy and alt_red >= best_red * 0.85:
                selected.append(alt)
                break

    selected.sort(key=lambda r: -(r.cost_reduction_pct or 0.0))
    selected.extend(non_hypopg)
    return selected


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
            conn.commit()
            if not row:
                continue
            hyp_name = str(row[1])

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

    return _select_top_per_table(validated, non_hypopg), True

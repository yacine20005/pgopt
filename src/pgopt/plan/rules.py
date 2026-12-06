"""Heuristic diagnostic rules applied to parsed PostgreSQL execution plans."""

from __future__ import annotations

from pgopt.models import ExecutionPlan, Finding, PlanNode, Severity, TableInfo
from pgopt.plan.parser import build_parallel_divisors, wall_exclusive_time_ms

_SEVERITY_ORDER: dict[Severity, int] = {
    "high": 0,
    "medium": 1,
    "low": 2,
    "info": 3,
}


def _node_table_size(
    node: PlanNode,
    tables: dict[str, TableInfo] | None,
) -> tuple[int, int]:
    """Return (estimated_rows, pages) from catalog metadata or plan fallback."""
    if tables and node.relation_name and node.relation_name in tables:
        info = tables[node.relation_name]
        return info.estimated_rows, info.pages
    total_scanned = int(node.total_actual_rows + node.rows_removed_by_filter)
    return max(total_scanned, int(node.plan_rows)), 0


def analyze_plan(
    plan: ExecutionPlan,
    tables: dict[str, TableInfo] | None = None,
    *,
    min_seq_scan_rows: int = 1_000,
    min_seq_scan_pages: int = 50,
    q_error_threshold: float = 10.0,
) -> list[Finding]:
    """Inspect every node in an ExecutionPlan and return prioritized diagnostic findings."""
    findings: list[Finding] = []
    divisors = build_parallel_divisors(plan.root)

    for node in plan.root.walk():
        table = node.relation_name
        self_ms = wall_exclusive_time_ms(node, divisors.get(id(node), 1))

        # 1. Sequential Scan on non-trivial tables
        if node.node_type == "Seq Scan" and table:
            est_rows, pages = _node_table_size(node, tables)
            is_large = est_rows >= min_seq_scan_rows or pages >= min_seq_scan_pages
            scanned = node.total_actual_rows + node.rows_removed_by_filter
            selectivity = (
                (node.total_actual_rows / scanned) if plan.analyzed and scanned > 0 else 1.0
            )
            selective_filter = node.rows_removed_by_filter > 0 and selectivity < 0.25
            expensive = self_ms >= 5.0 or node.total_cost >= 500.0

            if is_large and (selective_filter or expensive or node.filter is not None):
                severity: Severity = (
                    "high"
                    if (selective_filter and est_rows >= 10_000) or self_ms >= 25.0
                    else "medium"
                )
                filter_desc = f" with filter `{node.filter}`" if node.filter else ""
                findings.append(
                    Finding(
                        rule_id="SEQ_SCAN_LARGE_TABLE",
                        severity=severity,
                        title=f"Sequential scan on {table}",
                        message=(
                            f"Full table Seq Scan on '{table}' (~{est_rows:,} rows)"
                            f"{filter_desc} took {self_ms:.2f} ms and "
                            f"discarded {node.rows_removed_by_filter:,} rows."
                        ),
                        table=table,
                        node_type=node.node_type,
                        suggestion=(
                            f"Add a selective index on '{table}' covering the filter predicate "
                            "or make the predicate SARGable."
                            if node.filter is not None
                            else (
                                f"Add a selective WHERE filter or keyset pagination on '{table}', "
                                "or index the ORDER BY key when paired with LIMIT."
                            )
                        ),
                        metrics={
                            "table_rows": est_rows,
                            "exclusive_time_ms": round(self_ms, 2),
                            "rows_removed": node.rows_removed_by_filter,
                            "selectivity": round(selectivity, 4),
                        },
                    )
                )

        # 2. High filter discard on non-Seq Scan nodes (e.g., Index/Bitmap Scan post-filter)
        elif plan.analyzed and node.rows_removed_by_filter >= 1_000:
            scanned = node.total_actual_rows + node.rows_removed_by_filter
            discard_ratio = (node.rows_removed_by_filter / scanned) if scanned > 0 else 0.0
            if discard_ratio >= 0.80:
                findings.append(
                    Finding(
                        rule_id="HIGH_FILTER_DISCARD",
                        severity="medium",
                        title=f"High filter discard on {node.node_type}",
                        message=(
                            f"{node.node_type} on '{table or 'unknown'}' discarded "
                            f"{discard_ratio * 100:.1f}% ({node.rows_removed_by_filter:,} rows) "
                            f"via filter `{node.filter}`."
                        ),
                        table=table,
                        node_type=node.node_type,
                        suggestion=(
                            "Include filtered columns in a composite index to filter during index "
                            "traversal instead of fetching heap rows."
                        ),
                        metrics={
                            "discard_pct": round(discard_ratio * 100, 1),
                            "rows_removed": node.rows_removed_by_filter,
                        },
                    )
                )

        # 3. Severe cardinality misestimation on scan/join nodes (skip Limit/Sort/Gather wrappers)
        if (
            plan.analyzed
            and node.node_type not in ("Limit", "Gather", "Gather Merge", "Sort")
            and node.actual_rows is not None
            and node.q_error >= q_error_threshold
            and max(node.plan_rows, node.actual_rows) >= 500
        ):
            target = table or node.node_type
            severity = "high" if node.q_error >= 50.0 else "medium"
            findings.append(
                Finding(
                    rule_id="CARDINALITY_MISESTIMATION",
                    severity=severity,
                    title=f"Cardinality misestimation on {target}",
                    message=(
                        f"{node.node_type} estimated {node.plan_rows:,.0f} rows/loop vs "
                        f"{node.actual_rows:,.0f} actual rows/loop (Q-Error = {node.q_error:.1f}x)."
                    ),
                    table=table,
                    node_type=node.node_type,
                    suggestion=(
                        f"Run `ANALYZE {table};` to refresh pg_stats (or consider extended "
                        "statistics with CREATE STATISTICS for correlated columns)."
                        if table
                        else "Run ANALYZE on the underlying tables to refresh planner statistics."
                    ),
                    metrics={
                        "q_error": round(node.q_error, 2),
                        "plan_rows": int(node.plan_rows),
                        "actual_rows": int(node.actual_rows),
                    },
                )
            )

        # 4. External disk sort
        if node.node_type == "Sort" and node.sort_space_type == "Disk":
            sort_cols = ", ".join(node.sort_key) if node.sort_key else "ORDER BY columns"
            findings.append(
                Finding(
                    rule_id="EXTERNAL_DISK_SORT",
                    severity="high",
                    title="External sort spilling to disk",
                    message=(
                        f"Sort ({node.sort_method or 'external'}) on ({sort_cols}) spilled "
                        f"{node.temp_written_blocks:,} temp blocks "
                        f"({node.sort_space_used_kb or 0:,} KB) to disk."
                    ),
                    node_type=node.node_type,
                    suggestion=(
                        f"Create an index aligned with ({sort_cols}) to avoid sorting, or "
                        "increase work_mem for this workload."
                    ),
                    metrics={
                        "sort_space_used_kb": node.sort_space_used_kb or 0,
                        "temp_written_blocks": node.temp_written_blocks,
                    },
                )
            )

        # 5. Hash Join / Hash batch spill to disk
        if node.hash_batches is not None and node.hash_batches > 1:
            findings.append(
                Finding(
                    rule_id="HASH_BATCH_SPILL",
                    severity="medium",
                    title="Hash table spilled across multiple batches",
                    message=(
                        f"{node.node_type} split into {node.hash_batches} batches "
                        f"({node.temp_written_blocks:,} temp blocks written)."
                    ),
                    node_type=node.node_type,
                    suggestion=(
                        "Reduce join input size with selective indexes/predicates or increase "
                        "work_mem so the hash table fits in memory."
                    ),
                    metrics={
                        "hash_batches": node.hash_batches,
                        "temp_written_blocks": node.temp_written_blocks,
                    },
                )
            )

        # 6. Nested Loop explosion over many outer rows
        if node.node_type == "Nested Loop" and plan.analyzed and len(node.children) >= 2:
            inner = node.children[1]
            if inner.actual_loops >= 500 and inner.inclusive_time_ms >= 10.0:
                findings.append(
                    Finding(
                        rule_id="NESTED_LOOP_EXPLOSION",
                        severity="high",
                        title="High-iteration Nested Loop join",
                        message=(
                            f"Nested Loop executed its inner branch ({inner.node_type}"
                            f"{' on ' + inner.relation_name if inner.relation_name else ''}) "
                            f"{inner.actual_loops:,} times ({inner.inclusive_time_ms:.2f} ms)."
                        ),
                        table=inner.relation_name,
                        node_type=node.node_type,
                        suggestion=(
                            "Index the inner join key or refresh statistics so the planner can "
                            "choose an indexed lookup or Hash/Merge Join."
                        ),
                        metrics={
                            "inner_loops": inner.actual_loops,
                            "inner_time_ms": round(inner.inclusive_time_ms, 2),
                        },
                    )
                )

        # 7. Heavy heap fetches on Index Scan / Index Only Scan
        if plan.analyzed and node.node_type == "Index Scan" and table:
            blocks = node.shared_hit_blocks + node.shared_read_blocks
            if node.total_actual_rows >= 500 and blocks >= 500:
                findings.append(
                    Finding(
                        rule_id="INDEX_HEAP_FETCH_HEAVY",
                        severity="low",
                        title=f"Index Scan performing heavy heap reads on {table}",
                        message=(
                            f"Index Scan using '{node.index_name}' read {blocks:,} shared blocks "
                            f"to return {node.total_actual_rows:,.0f} rows."
                        ),
                        table=table,
                        node_type=node.node_type,
                        suggestion=(
                            f"Consider a covering index on '{table}' with INCLUDE (...) for "
                            "projected columns to unlock an Index-Only Scan."
                        ),
                        metrics={
                            "shared_blocks": blocks,
                            "actual_rows": int(node.total_actual_rows),
                        },
                    )
                )
        elif (
            plan.analyzed
            and node.node_type == "Index Only Scan"
            and table
            and node.heap_fetches >= 500
        ):
            findings.append(
                Finding(
                    rule_id="INDEX_HEAP_FETCH_HEAVY",
                    severity="low",
                    title=f"Index-Only Scan with frequent heap fetches on {table}",
                    message=(
                        f"Index Only Scan using '{node.index_name}' performed "
                        f"{node.heap_fetches:,} heap fetches because the visibility map is stale."
                    ),
                    table=table,
                    node_type=node.node_type,
                    suggestion=f"Run `VACUUM {table};` to update the visibility map.",
                    metrics={"heap_fetches": node.heap_fetches},
                )
            )

    findings.sort(
        key=lambda f: (
            _SEVERITY_ORDER[f.severity],
            -float(f.metrics.get("exclusive_time_ms", f.metrics.get("q_error", 0.0))),
            f.rule_id,
        )
    )
    return findings

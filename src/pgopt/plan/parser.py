"""Recursive parser and formatter for PostgreSQL EXPLAIN (FORMAT JSON) output."""

from __future__ import annotations

from typing import Any

from pgopt.models import ExecutionPlan, PlanNode


def _opt_float(raw: Any) -> float | None:
    return float(raw) if raw is not None else None


def _opt_int(raw: Any) -> int | None:
    return int(raw) if raw is not None else None


def _compute_q_error(plan_rows: float, actual_rows: float | None) -> float:
    """Compute per-loop cardinality estimation Q-Error >= 1.0."""
    if actual_rows is None:
        return 1.0
    est = max(plan_rows, 1.0)
    act = max(actual_rows, 1.0)
    if est <= 1.0 and act <= 1.0:
        return 1.0
    return max(est / act, act / est)


def _parse_node(raw: dict[str, Any]) -> PlanNode:
    children = tuple(_parse_node(child) for child in raw.get("Plans", ()))

    actual_total_ms = _opt_float(raw.get("Actual Total Time"))
    actual_startup_ms = _opt_float(raw.get("Actual Startup Time"))
    actual_rows = _opt_float(raw.get("Actual Rows"))
    actual_loops = int(raw.get("Actual Loops", 1) or 1)
    plan_rows = float(raw.get("Plan Rows", 0.0) or 0.0)

    inclusive_ms = (actual_total_ms * actual_loops) if actual_total_ms is not None else 0.0
    child_inclusive_sum = sum(child.inclusive_time_ms for child in children)
    # Clamp at 0.0 because parallel workers can cause child sum > parent wall time.
    exclusive_ms = max(0.0, inclusive_ms - child_inclusive_sum)
    total_actual_rows = (actual_rows * actual_loops) if actual_rows is not None else 0.0

    raw_sort_key = raw.get("Sort Key")
    sort_key = tuple(str(item) for item in raw_sort_key) if raw_sort_key else ()

    return PlanNode(
        node_type=str(raw.get("Node Type", "Unknown")),
        relation_name=raw.get("Relation Name"),
        alias=raw.get("Alias"),
        index_name=raw.get("Index Name"),
        join_type=raw.get("Join Type"),
        startup_cost=float(raw.get("Startup Cost", 0.0) or 0.0),
        total_cost=float(raw.get("Total Cost", 0.0) or 0.0),
        plan_rows=plan_rows,
        plan_width=int(raw.get("Plan Width", 0) or 0),
        actual_startup_time_ms=actual_startup_ms,
        actual_total_time_ms=actual_total_ms,
        actual_rows=actual_rows,
        actual_loops=actual_loops,
        inclusive_time_ms=inclusive_ms,
        exclusive_time_ms=exclusive_ms,
        total_actual_rows=total_actual_rows,
        q_error=_compute_q_error(plan_rows, actual_rows),
        rows_removed_by_filter=int(raw.get("Rows Removed by Filter", 0) or 0),
        rows_removed_by_join_filter=int(raw.get("Rows Removed by Join Filter", 0) or 0),
        heap_fetches=int(raw.get("Heap Fetches", 0) or 0),
        shared_hit_blocks=int(raw.get("Shared Hit Blocks", 0) or 0),
        shared_read_blocks=int(raw.get("Shared Read Blocks", 0) or 0),
        shared_dirtied_blocks=int(raw.get("Shared Dirtied Blocks", 0) or 0),
        shared_written_blocks=int(raw.get("Shared Written Blocks", 0) or 0),
        temp_read_blocks=int(raw.get("Temp Read Blocks", 0) or 0),
        temp_written_blocks=int(raw.get("Temp Written Blocks", 0) or 0),
        filter=raw.get("Filter"),
        index_cond=raw.get("Index Cond"),
        hash_cond=raw.get("Hash Cond"),
        recheck_cond=raw.get("Recheck Cond"),
        sort_key=sort_key,
        sort_method=raw.get("Sort Method"),
        sort_space_type=raw.get("Sort Space Type"),
        sort_space_used_kb=_opt_int(raw.get("Sort Space Used")),
        hash_batches=_opt_int(raw.get("Hash Batches")),
        workers_planned=_opt_int(raw.get("Workers Planned")),
        workers_launched=_opt_int(raw.get("Workers Launched")),
        children=children,
    )


def parse_explain_json(payload: dict[str, Any] | list[dict[str, Any]]) -> ExecutionPlan:
    """Parse PostgreSQL EXPLAIN (FORMAT JSON) output into an ExecutionPlan tree."""
    top = payload[0] if isinstance(payload, list) else payload
    if "Plan" not in top:
        raise ValueError("Invalid EXPLAIN JSON payload: missing top-level 'Plan' key.")

    root = _parse_node(top["Plan"])
    execution_time_ms = _opt_float(top.get("Execution Time"))
    analyzed = execution_time_ms is not None or root.actual_total_time_ms is not None

    return ExecutionPlan(
        root=root,
        planning_time_ms=_opt_float(top.get("Planning Time")),
        execution_time_ms=execution_time_ms,
        total_cost=root.total_cost,
        # PostgreSQL aggregates child buffer counters into parent nodes up to root.
        total_shared_hit_blocks=root.shared_hit_blocks,
        total_shared_read_blocks=root.shared_read_blocks,
        analyzed=analyzed,
        raw_json=top,
    )


def format_plan_tree(plan: ExecutionPlan) -> str:
    """Format an ExecutionPlan into an indented, readable text tree."""
    lines: list[str] = []

    def _visit(node: PlanNode, depth: int) -> None:
        indent = "  " * depth
        prefix = "-> " if depth > 0 else ""
        target = f" on {node.relation_name}" if node.relation_name else ""
        idx = f" using {node.index_name}" if node.index_name else ""
        timing = (
            f"actual={node.inclusive_time_ms:.2f}ms (self={node.exclusive_time_ms:.2f}ms), "
            f"rows={node.total_actual_rows:.0f} vs est={node.plan_rows:.0f}, "
            f"q_err={node.q_error:.1f}"
            if plan.analyzed
            else f"est_rows={node.plan_rows:.0f}"
        )
        lines.append(
            f"{indent}{prefix}{node.node_type}{idx}{target} "
            f"[cost={node.total_cost:.2f}, {timing}]"
        )
        for child in node.children:
            _visit(child, depth + 1)

    _visit(plan.root, 0)
    return "\n".join(lines)

"""Pydantic-backed parser and text formatter for PostgreSQL EXPLAIN (FORMAT JSON)."""

from __future__ import annotations

from typing import Any

from pgopt.models import ExecutionPlan, PlanNode


def parse_explain_json(payload: dict[str, Any] | list[dict[str, Any]]) -> ExecutionPlan:
    """Parse PostgreSQL EXPLAIN (FORMAT JSON) output into an ExecutionPlan tree."""
    top = payload[0] if isinstance(payload, list) else payload
    if "Plan" not in top:
        raise ValueError("Invalid EXPLAIN JSON payload: missing top-level 'Plan' key.")

    root = PlanNode.model_validate(top["Plan"])
    raw_exec_time = top.get("Execution Time")
    execution_time_ms = float(raw_exec_time) if raw_exec_time is not None else None
    raw_plan_time = top.get("Planning Time")
    planning_time_ms = float(raw_plan_time) if raw_plan_time is not None else None
    analyzed = execution_time_ms is not None or root.actual_total_time_ms is not None

    return ExecutionPlan(
        root=root,
        planning_time_ms=planning_time_ms,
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

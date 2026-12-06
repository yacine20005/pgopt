"""Pydantic-backed parser and node-share helpers for PostgreSQL EXPLAIN (FORMAT JSON)."""

from __future__ import annotations

from typing import Any, Literal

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
    )


def node_time_share(
    node: PlanNode, total_ms: float, analyzed: bool
) -> tuple[float, Literal["high", "medium", "low"]]:
    """Return (exclusive_pct, heat_tier) for a PlanNode."""
    share = (node.exclusive_time_ms / total_ms) * 100.0 if analyzed else 0.0
    tier: Literal["high", "medium", "low"] = (
        "high" if share >= 40.0 else ("medium" if share >= 15.0 else "low")
    )
    return share, tier

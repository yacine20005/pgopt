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


def build_parallel_divisors(root: PlanNode) -> dict[int, int]:
    """Map id(node) to its parallel worker divisor (>1 inside Gather/Gather Merge)."""
    divisors: dict[int, int] = {}

    def _walk(node: PlanNode, divisor: int) -> None:
        divisors[id(node)] = divisor
        next_div = (
            divisor * (1 + node.workers_launched)
            if node.node_type in ("Gather", "Gather Merge") and node.workers_launched > 0
            else divisor
        )
        for child in node.children:
            _walk(child, next_div)

    _walk(root, 1)
    return divisors


def _wall_inclusive_ms(node: PlanNode, divisor: int) -> float:
    eff = max(1, min(node.actual_loops, divisor)) if divisor > 1 else 1
    return node.inclusive_time_ms / eff


def wall_exclusive_time_ms(node: PlanNode, parallel_divisor: int = 1) -> float:
    """Wall-clock self time in ms, normalizing parallel worker times under Gather/Gather Merge."""
    is_parallel_root = node.node_type in ("Gather", "Gather Merge") and node.workers_launched > 0
    if parallel_divisor == 1 and not is_parallel_root:
        return node.exclusive_time_ms
    child_div = parallel_divisor * (1 + node.workers_launched) if is_parallel_root else parallel_divisor
    own_wall = _wall_inclusive_ms(node, parallel_divisor)
    child_wall = sum(_wall_inclusive_ms(c, child_div) for c in node.children)
    return max(0.0, own_wall - child_wall)


def node_time_share(
    node: PlanNode,
    total_ms: float,
    analyzed: bool,
    parallel_divisor: int = 1,
) -> tuple[float, Literal["high", "medium", "low"]]:
    """Return (exclusive_pct, heat_tier) for a PlanNode."""
    if not analyzed or total_ms <= 0:
        return 0.0, "low"
    self_ms = wall_exclusive_time_ms(node, parallel_divisor)
    share = min(100.0, max(0.0, (self_ms / total_ms) * 100.0))
    tier: Literal["high", "medium", "low"] = (
        "high" if share >= 40.0 else ("medium" if share >= 15.0 else "low")
    )
    return share, tier

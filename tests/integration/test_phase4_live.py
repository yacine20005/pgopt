"""Non-destructive live integration tests for Phase 4 Before/After benchmarking."""

from __future__ import annotations

import pytest

from pgopt.benchmark.runner import benchmark_scenario
from pgopt.dataset.scenarios import get_scenario
from pgopt.db import connect


@pytest.mark.parametrize("scenario_id", ["S01", "S05", "S06", "S08", "S11", "S12"])
def test_benchmark_representative_scenarios_and_clean_up(scenario_id: str) -> None:
    scenario = get_scenario(scenario_id)
    res = benchmark_scenario(scenario, runs=3, warmup=1)

    assert res.results_equivalent is True, res.equivalence_note
    assert res.before.row_count > 0

    if scenario_id in ("S01", "S06", "S08"):
        assert res.speedup >= 1.2, f"{scenario_id} speedup too low: {res.speedup}x"
        assert res.buffers_after < res.buffers_before
    elif scenario_id == "S05":
        assert res.speedup >= 1.05, f"S05 speedup too low: {res.speedup}x"
        assert res.cost_reduction_pct >= 40.0
    elif scenario_id == "S11":
        before_q = max(n.q_error for n in res.before_plan.root.walk())
        after_q = max(n.q_error for n in res.after_plan.root.walk())
        assert before_q >= 10.0
        assert after_q < before_q
    elif scenario_id == "S12":
        assert len(res.applied_actions) >= 2
        assert res.after.median_ms < 1.0, f"S12 active index was dropped: {res.after.median_ms}ms"

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT indexname
            FROM pg_indexes
            WHERE schemaname = 'public'
              AND (indexname LIKE 'pgopt_bench_%' OR indexname LIKE 'idx_s12_%');
            """
        )
        leftover = cur.fetchall()
        assert leftover == [], f"Leftover temporary indexes found: {leftover}"

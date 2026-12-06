"""Unit tests for EXPLAIN JSON parsing and heuristic plan diagnostic rules."""

from __future__ import annotations

import pytest

from pgopt.models import TableInfo
from pgopt.plan.parser import (
    build_parallel_divisors,
    node_time_share,
    parse_explain_json,
    wall_exclusive_time_ms,
)
from pgopt.plan.rules import analyze_plan


def test_parse_explain_json_and_exclusive_time() -> None:
    payload = [
        {
            "Plan": {
                "Node Type": "Sort",
                "Startup Cost": 1200.0,
                "Total Cost": 1250.5,
                "Plan Rows": 100,
                "Plan Width": 48,
                "Actual Startup Time": 38.0,
                "Actual Total Time": 40.0,
                "Actual Rows": 100,
                "Actual Loops": 1,
                "Shared Hit Blocks": 500,
                "Shared Read Blocks": 250,
                "Sort Key": ["listed_at DESC"],
                "Sort Method": "external merge",
                "Sort Space Used": 4096,
                "Sort Space Type": "Disk",
                "Temp Read Blocks": 512,
                "Temp Written Blocks": 512,
                "Plans": [
                    {
                        "Node Type": "Seq Scan",
                        "Relation Name": "vehicles",
                        "Alias": "vehicles",
                        "Startup Cost": 0.0,
                        "Total Cost": 900.0,
                        "Plan Rows": 100,
                        "Plan Width": 48,
                        "Actual Startup Time": 1.2,
                        "Actual Total Time": 30.0,
                        "Actual Rows": 3000,
                        "Actual Loops": 1,
                        "Filter": "(mileage_km < 3000)",
                        "Rows Removed by Filter": 197000,
                        "Shared Hit Blocks": 500,
                        "Shared Read Blocks": 250,
                    }
                ],
            },
            "Planning Time": 0.45,
            "Execution Time": 40.3,
        }
    ]

    plan = parse_explain_json(payload)
    assert plan.analyzed is True
    assert plan.planning_time_ms == pytest.approx(0.45)
    assert plan.execution_time_ms == pytest.approx(40.3)
    assert plan.total_cost == pytest.approx(1250.5)
    # Root buffers must NOT double-count child buffers
    assert plan.total_shared_hit_blocks == 500
    assert plan.total_shared_read_blocks == 250

    sort_node = plan.root
    scan_node = sort_node.children[0]
    assert sort_node.inclusive_time_ms == pytest.approx(40.0)
    assert sort_node.exclusive_time_ms == pytest.approx(10.0)
    assert scan_node.exclusive_time_ms == pytest.approx(30.0)
    assert scan_node.q_error == pytest.approx(30.0)

    share, tier = node_time_share(scan_node, 40.3, True)
    assert tier == "high"
    assert share > 70.0


def test_parse_parallel_gather_clamps_exclusive_time() -> None:
    payload = {
        "Plan": {
            "Node Type": "Gather",
            "Total Cost": 1000.0,
            "Plan Rows": 500,
            "Actual Total Time": 20.0,
            "Actual Rows": 500,
            "Actual Loops": 1,
            "Workers Planned": 2,
            "Workers Launched": 2,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "sales",
                    "Total Cost": 800.0,
                    "Plan Rows": 500,
                    "Actual Total Time": 15.0,
                    "Actual Rows": 250,
                    "Actual Loops": 2,
                }
            ],
        },
        "Execution Time": 20.5,
    }
    plan = parse_explain_json(payload)
    assert plan.root.exclusive_time_ms == 0.0
    assert plan.root.children[0].total_actual_rows == pytest.approx(500.0)
    assert plan.root.children[0].q_error == pytest.approx(2.0)

    divisors = build_parallel_divisors(plan.root)
    scan = plan.root.children[0]
    share, _ = node_time_share(scan, 20.5, True, divisors[id(scan)])
    assert 0.0 < share <= 100.0
    assert wall_exclusive_time_ms(scan, divisors[id(scan)]) == pytest.approx(15.0)


def test_unfiltered_seq_scan_suggestion_mentions_filter_or_order() -> None:
    payload = {
        "Plan": {
            "Node Type": "Limit",
            "Total Cost": 1200.0,
            "Plan Rows": 20,
            "Actual Total Time": 12.0,
            "Actual Rows": 20,
            "Actual Loops": 1,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "vehicles",
                    "Total Cost": 1200.0,
                    "Plan Rows": 200_000,
                    "Actual Total Time": 11.5,
                    "Actual Rows": 20,
                    "Actual Loops": 1,
                }
            ],
        },
        "Execution Time": 12.1,
    }
    plan = parse_explain_json(payload)
    findings = analyze_plan(plan, tables={"vehicles": TableInfo("public", "vehicles", 200_000, 2000)})
    seq_findings = [f for f in findings if f.rule_id == "SEQ_SCAN_LARGE_TABLE"]
    assert len(seq_findings) == 1
    assert "covering the filter predicate" not in (seq_findings[0].suggestion or "")
    assert "ORDER BY" in (seq_findings[0].suggestion or "")


def test_parse_explain_json_rejects_invalid_payload() -> None:
    with pytest.raises(ValueError, match="Plan"):
        parse_explain_json({"Planning Time": 0.1})


def test_analyze_plan_triggers_all_core_rules() -> None:
    payload = {
        "Plan": {
            "Node Type": "Sort",
            "Total Cost": 2500.0,
            "Plan Rows": 200,
            "Actual Total Time": 85.0,
            "Actual Rows": 200,
            "Actual Loops": 1,
            "Sort Key": ["service_date DESC"],
            "Sort Method": "external merge",
            "Sort Space Type": "Disk",
            "Sort Space Used": 2048,
            "Temp Written Blocks": 256,
            "Plans": [
                {
                    "Node Type": "Hash Join",
                    "Join Type": "Inner",
                    "Total Cost": 2200.0,
                    "Plan Rows": 200,
                    "Actual Total Time": 70.0,
                    "Actual Rows": 200,
                    "Actual Loops": 1,
                    "Hash Batches": 4,
                    "Temp Written Blocks": 128,
                    "Plans": [
                        {
                            "Node Type": "Nested Loop",
                            "Total Cost": 1500.0,
                            "Plan Rows": 1000,
                            "Actual Total Time": 60.0,
                            "Actual Rows": 1000,
                            "Actual Loops": 1,
                            "Plans": [
                                {
                                    "Node Type": "Seq Scan",
                                    "Relation Name": "vehicles",
                                    "Total Cost": 900.0,
                                    "Plan Rows": 20,
                                    "Actual Total Time": 35.0,
                                    "Actual Rows": 1000,
                                    "Actual Loops": 1,
                                    "Filter": "(status = 'maintenance')",
                                    "Rows Removed by Filter": 199000,
                                },
                                {
                                    "Node Type": "Index Scan",
                                    "Relation Name": "maintenance_records",
                                    "Index Name": "idx_maint_veh",
                                    "Total Cost": 500.0,
                                    "Plan Rows": 1,
                                    "Actual Total Time": 0.02,
                                    "Actual Rows": 1,
                                    "Actual Loops": 1000,
                                    "Shared Hit Blocks": 900,
                                    "Shared Read Blocks": 100,
                                    "Rows Removed by Filter": 9000,
                                    "Filter": "(cost_eur > 100)",
                                },
                            ],
                        }
                    ],
                }
            ],
        },
        "Execution Time": 86.0,
    }
    plan = parse_explain_json(payload)
    tables = {
        "vehicles": TableInfo("public", "vehicles", 200_000, 2000),
        "maintenance_records": TableInfo("public", "maintenance_records", 600_000, 6000),
    }

    findings = analyze_plan(plan, tables=tables)
    rule_ids = {f.rule_id for f in findings}
    assert {
        "SEQ_SCAN_LARGE_TABLE",
        "CARDINALITY_MISESTIMATION",
        "EXTERNAL_DISK_SORT",
        "HASH_BATCH_SPILL",
        "NESTED_LOOP_EXPLOSION",
        "HIGH_FILTER_DISCARD",
        "INDEX_HEAP_FETCH_HEAVY",
    }.issubset(rule_ids)


def test_analyze_plan_uses_wall_exclusive_time_under_gather() -> None:
    payload = {
        "Plan": {
            "Node Type": "Gather",
            "Total Cost": 1000.0,
            "Plan Rows": 5000,
            "Actual Total Time": 16.0,
            "Actual Rows": 5000,
            "Actual Loops": 1,
            "Workers Planned": 2,
            "Workers Launched": 2,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "vehicles",
                    "Total Cost": 800.0,
                    "Plan Rows": 5000,
                    "Actual Total Time": 15.0,
                    "Actual Rows": 2500,
                    "Actual Loops": 2,
                    "Filter": "(status = 'sold')",
                    "Rows Removed by Filter": 0,
                }
            ],
        },
        "Execution Time": 16.2,
    }
    plan = parse_explain_json(payload)
    findings = analyze_plan(plan, tables={"vehicles": TableInfo("public", "vehicles", 200_000, 2000)})
    seq_findings = [f for f in findings if f.rule_id == "SEQ_SCAN_LARGE_TABLE"]
    assert len(seq_findings) == 1
    assert seq_findings[0].metrics["exclusive_time_ms"] == 15.0
    assert seq_findings[0].severity == "medium"

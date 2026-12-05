"""Core domain models for pgopt execution plans, catalog metadata, and findings."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

Severity = Literal["high", "medium", "low", "info"]


@dataclass(frozen=True, slots=True)
class PlanNode:
    """Single node in a PostgreSQL execution plan tree."""

    node_type: str
    relation_name: str | None = None
    alias: str | None = None
    index_name: str | None = None
    join_type: str | None = None
    startup_cost: float = 0.0
    total_cost: float = 0.0
    plan_rows: float = 0.0
    plan_width: int = 0
    actual_startup_time_ms: float | None = None
    actual_total_time_ms: float | None = None
    actual_rows: float | None = None
    actual_loops: int = 1
    inclusive_time_ms: float = 0.0
    exclusive_time_ms: float = 0.0
    total_actual_rows: float = 0.0
    q_error: float = 1.0
    rows_removed_by_filter: int = 0
    rows_removed_by_join_filter: int = 0
    heap_fetches: int = 0
    shared_hit_blocks: int = 0
    shared_read_blocks: int = 0
    shared_dirtied_blocks: int = 0
    shared_written_blocks: int = 0
    temp_read_blocks: int = 0
    temp_written_blocks: int = 0
    filter: str | None = None
    index_cond: str | None = None
    hash_cond: str | None = None
    recheck_cond: str | None = None
    sort_key: tuple[str, ...] = ()
    sort_method: str | None = None
    sort_space_type: str | None = None
    sort_space_used_kb: int | None = None
    hash_batches: int | None = None
    workers_planned: int | None = None
    workers_launched: int | None = None
    children: tuple[PlanNode, ...] = ()

    def walk(self) -> Iterator[PlanNode]:
        """Yield this node and all descendants in pre-order traversal."""
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Parsed representation of a full PostgreSQL EXPLAIN JSON output."""

    root: PlanNode
    planning_time_ms: float | None = None
    execution_time_ms: float | None = None
    total_cost: float = 0.0
    total_shared_hit_blocks: int = 0
    total_shared_read_blocks: int = 0
    analyzed: bool = True
    raw_json: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Finding:
    """Diagnostic finding produced by plan rules or catalog index auditing."""

    rule_id: str
    severity: Severity
    title: str
    message: str
    table: str | None = None
    node_type: str | None = None
    suggestion: str | None = None
    metrics: dict[str, float | int | str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ColumnStats:
    """Planner statistics for a single column from pg_stats."""

    name: str
    null_frac: float = 0.0
    n_distinct: float = 0.0
    most_common_vals: tuple[str, ...] = ()
    most_common_freqs: tuple[float, ...] = ()
    correlation: float | None = None


@dataclass(frozen=True, slots=True)
class IndexInfo:
    """Metadata and usage counters for a PostgreSQL index."""

    name: str
    table_name: str
    access_method: str
    key_columns: tuple[str, ...]
    include_columns: tuple[str, ...] = ()
    is_unique: bool = False
    is_primary: bool = False
    is_valid: bool = True
    predicate: str | None = None
    definition: str = ""
    size_bytes: int = 0
    idx_scan: int = 0


@dataclass(frozen=True, slots=True)
class ForeignKeyInfo:
    """Foreign key constraint metadata from pg_constraint."""

    name: str
    table_name: str
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TableInfo:
    """Physical storage, index, FK, and column statistics snapshot for a table."""

    schema: str
    name: str
    estimated_rows: int
    pages: int
    relation_size_bytes: int
    index_size_bytes: int
    total_size_bytes: int
    last_analyze: datetime | None = None
    indexes: tuple[IndexInfo, ...] = ()
    foreign_keys: tuple[ForeignKeyInfo, ...] = ()
    column_stats: dict[str, ColumnStats] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class IndexRecommendation:
    """Candidate index recommendation with optional HypoPG validation."""

    table: str
    columns: tuple[str, ...]
    include_columns: tuple[str, ...] = ()
    access_method: str = "btree"
    where_clause: str | None = None
    ddl: str = ""
    concurrent_ddl: str = ""
    rationale: str = ""
    hypopg_validated: bool = False
    baseline_cost: float | None = None
    estimated_cost: float | None = None
    cost_reduction_pct: float | None = None


@dataclass(frozen=True, slots=True)
class RewriteRecommendation:
    """Deterministic AST-based SQL rewrite recommendation."""

    rule_id: str
    title: str
    rationale: str
    original_sql: str
    rewritten_sql: str
    severity: Severity = "medium"

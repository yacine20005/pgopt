"""Core domain models for pgopt execution plans, catalog metadata, and findings."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Severity = Literal["high", "medium", "low", "info"]


class PlanNode(BaseModel):
    """Single node in a PostgreSQL EXPLAIN (FORMAT JSON) execution plan tree."""

    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="ignore")

    node_type: str = Field(default="Unknown", alias="Node Type")
    relation_name: str | None = Field(default=None, alias="Relation Name")
    alias: str | None = Field(default=None, alias="Alias")
    index_name: str | None = Field(default=None, alias="Index Name")
    total_cost: float = Field(default=0.0, alias="Total Cost")
    plan_rows: float = Field(default=0.0, alias="Plan Rows")
    actual_total_time_ms: float | None = Field(default=None, alias="Actual Total Time")
    actual_rows: float | None = Field(default=None, alias="Actual Rows")
    actual_loops: int = Field(default=1, alias="Actual Loops")
    rows_removed_by_filter: int = Field(default=0, alias="Rows Removed by Filter")
    heap_fetches: int = Field(default=0, alias="Heap Fetches")
    shared_hit_blocks: int = Field(default=0, alias="Shared Hit Blocks")
    shared_read_blocks: int = Field(default=0, alias="Shared Read Blocks")
    temp_written_blocks: int = Field(default=0, alias="Temp Written Blocks")
    filter: str | None = Field(default=None, alias="Filter")
    index_cond: str | None = Field(default=None, alias="Index Cond")
    hash_cond: str | None = Field(default=None, alias="Hash Cond")
    sort_key: tuple[str, ...] = Field(default=(), alias="Sort Key")
    sort_method: str | None = Field(default=None, alias="Sort Method")
    sort_space_type: str | None = Field(default=None, alias="Sort Space Type")
    sort_space_used_kb: int | None = Field(default=None, alias="Sort Space Used")
    hash_batches: int | None = Field(default=None, alias="Hash Batches")
    children: tuple[PlanNode, ...] = Field(default=(), alias="Plans")

    @property
    def inclusive_time_ms(self) -> float:
        """Total time across all loops of this node in milliseconds."""
        if self.actual_total_time_ms is None:
            return 0.0
        return self.actual_total_time_ms * self.actual_loops

    @property
    def exclusive_time_ms(self) -> float:
        """Self time spent in this node excluding children (clamped for parallel workers)."""
        child_time = sum(child.inclusive_time_ms for child in self.children)
        return max(0.0, self.inclusive_time_ms - child_time)

    @property
    def total_actual_rows(self) -> float:
        """Total actual rows processed across all loops."""
        if self.actual_rows is None:
            return 0.0
        return self.actual_rows * self.actual_loops

    @property
    def q_error(self) -> float:
        """Per-loop cardinality estimation Q-Error (>= 1.0)."""
        if self.actual_rows is None:
            return 1.0
        est = max(self.plan_rows, 1.0)
        act = max(self.actual_rows, 1.0)
        if est <= 1.0 and act <= 1.0:
            return 1.0
        return max(est / act, act / est)

    def walk(self) -> Iterator[PlanNode]:
        """Yield this node and all descendants in pre-order traversal."""
        yield self
        for child in self.children:
            yield from child.walk()


PlanNode.model_rebuild()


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
    auto_apply: bool = True
    caveat: str | None = None


@dataclass(frozen=True, slots=True)
class AnalysisReport:
    """Complete diagnostic report returned by pgopt.analyzer.analyze_query."""

    sql: str
    plan: ExecutionPlan
    findings: list[Finding]
    rewrites: list[RewriteRecommendation]
    optimized_sql: str | None
    index_recommendations: list[IndexRecommendation]
    hypopg_used: bool
    tables_inspected: dict[str, TableInfo] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """Measured runtime and I/O summary across repeated query executions."""

    median_ms: float
    p95_ms: float
    min_ms: float
    total_cost: float
    shared_hit_blocks: int
    shared_read_blocks: int
    row_count: int
    plan_summary: str


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    """Before/After benchmark comparison with semantic equivalence verification."""

    scenario_id: str | None
    title: str
    category: str
    original_sql: str
    optimized_sql: str
    applied_actions: tuple[str, ...]
    before: RunMetrics
    after: RunMetrics
    speedup: float
    cost_reduction_pct: float
    buffers_before: int
    buffers_after: int
    results_equivalent: bool
    equivalence_note: str
    before_plan: ExecutionPlan
    after_plan: ExecutionPlan

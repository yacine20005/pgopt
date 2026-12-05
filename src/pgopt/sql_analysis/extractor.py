"""SQL AST extractor using sqlglot (PostgreSQL dialect)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import sqlglot
from sqlglot import exp

from pgopt.models import TableInfo

PredicateOp = Literal["eq", "range", "in", "like_leading", "like_prefix", "func", "is_null"]


@dataclass(frozen=True, slots=True)
class PredicateInfo:
    """Normalized representation of a WHERE / filter predicate extracted from SQL AST."""

    table: str | None
    column: str
    op: PredicateOp
    literal_value: str | None = None
    raw_sql: str = ""


@dataclass(frozen=True, slots=True)
class JoinKeyInfo:
    """Equi-join key pair extracted from JOIN ON or correlated WHERE clauses."""

    left_table: str | None
    left_col: str
    right_table: str | None
    right_col: str


@dataclass(frozen=True, slots=True)
class OrderItem:
    """Single ORDER BY column specification."""

    table: str | None
    column: str
    descending: bool = False


@dataclass(frozen=True, slots=True)
class QueryStructure:
    """Structural summary of a SQL query AST used by the index advisor."""

    tables: dict[str, str]
    select_star: bool
    projected_columns: dict[str, tuple[str, ...]]
    predicates: tuple[PredicateInfo, ...]
    join_keys: tuple[JoinKeyInfo, ...]
    order_by: tuple[OrderItem, ...]
    group_by: tuple[tuple[str | None, str], ...]
    has_limit: bool
    offset_value: int | None
    has_union_distinct: bool


def _collect_alias_map(tree: exp.Expression) -> dict[str, str]:
    """Map every table alias (and bare table name) to its physical table name."""
    aliases: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        real_name = tbl.name
        if not real_name:
            continue
        alias = tbl.alias_or_name
        aliases[alias] = real_name
        aliases.setdefault(real_name, real_name)
    return aliases


def _resolve_column(
    col: exp.Column,
    alias_map: dict[str, str],
    tables_meta: dict[str, TableInfo] | None,
) -> tuple[str | None, str]:
    """Resolve a sqlglot Column to (physical_table_name, column_name)."""
    if col.table:
        return alias_map.get(col.table, col.table), col.name

    distinct_tables = sorted(set(alias_map.values()))
    if len(distinct_tables) == 1:
        return distinct_tables[0], col.name

    if tables_meta:
        matches = [
            tbl
            for tbl in distinct_tables
            if tbl in tables_meta and col.name in tables_meta[tbl].column_stats
        ]
        if len(matches) == 1:
            return matches[0], col.name

    return None, col.name


def _literal_as_str(node: exp.Expression | None) -> str | None:
    if isinstance(node, exp.Literal):
        return str(node.this)
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return f"-{node.this.this}"
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal):
        return str(node.this.this)
    if isinstance(node, exp.Boolean):
        return "true" if node.this else "false"
    return None


def _extract_conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    """Flatten top-level AND / Paren expressions into individual conjuncts."""
    if node is None:
        return []
    if isinstance(node, exp.Paren):
        return _extract_conjuncts(node.this)
    if isinstance(node, exp.And):
        return _extract_conjuncts(node.left) + _extract_conjuncts(node.right)
    return [node]


def _extract_wrapped_columns(node: exp.Expression) -> list[exp.Column]:
    return [c for c in node.find_all(exp.Column) if c.name]


def _classify_predicate(
    node: exp.Expression,
    alias_map: dict[str, str],
    tables_meta: dict[str, TableInfo] | None,
    predicates: list[PredicateInfo],
    join_keys: list[JoinKeyInfo],
) -> None:
    """Classify a single boolean predicate node into PredicateInfo or JoinKeyInfo."""
    if isinstance(node, exp.Paren):
        for inner in _extract_conjuncts(node.this):
            _classify_predicate(inner, alias_map, tables_meta, predicates, join_keys)
        return

    if isinstance(node, exp.Or):
        for branch in (node.left, node.right):
            for inner in _extract_conjuncts(branch):
                _classify_predicate(inner, alias_map, tables_meta, predicates, join_keys)
        return

    if isinstance(node, exp.EQ):
        left, right = node.left, node.right
        if isinstance(left, exp.Column) and isinstance(right, exp.Column):
            lt, lc = _resolve_column(left, alias_map, tables_meta)
            rt, rc = _resolve_column(right, alias_map, tables_meta)
            join_keys.append(JoinKeyInfo(lt, lc, rt, rc))
            return
        if isinstance(left, exp.Column) and not isinstance(right, exp.Subquery):
            tbl, col = _resolve_column(left, alias_map, tables_meta)
            predicates.append(
                PredicateInfo(tbl, col, "eq", _literal_as_str(right), node.sql("postgres"))
            )
            return
        if isinstance(right, exp.Column) and not isinstance(left, exp.Subquery):
            tbl, col = _resolve_column(right, alias_map, tables_meta)
            predicates.append(
                PredicateInfo(tbl, col, "eq", _literal_as_str(left), node.sql("postgres"))
            )
            return

    if isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
        left, right = node.left, node.right
        if isinstance(left, exp.Column) and _literal_as_str(right) is not None:
            tbl, col = _resolve_column(left, alias_map, tables_meta)
            predicates.append(
                PredicateInfo(tbl, col, "range", _literal_as_str(right), node.sql("postgres"))
            )
            return
        if isinstance(right, exp.Column) and _literal_as_str(left) is not None:
            tbl, col = _resolve_column(right, alias_map, tables_meta)
            predicates.append(
                PredicateInfo(tbl, col, "range", _literal_as_str(left), node.sql("postgres"))
            )
            return

    if isinstance(node, exp.Between) and isinstance(node.this, exp.Column):
        tbl, col = _resolve_column(node.this, alias_map, tables_meta)
        predicates.append(PredicateInfo(tbl, col, "range", None, node.sql("postgres")))
        return

    if isinstance(node, exp.In) and isinstance(node.this, exp.Column):
        if node.args.get("query") is None and node.expressions:
            tbl, col = _resolve_column(node.this, alias_map, tables_meta)
            predicates.append(PredicateInfo(tbl, col, "in", None, node.sql("postgres")))
        return

    if isinstance(node, (exp.Like, exp.ILike)) and isinstance(node.this, exp.Column):
        tbl, col = _resolve_column(node.this, alias_map, tables_meta)
        pat = _literal_as_str(node.expression)
        op: PredicateOp = (
            "like_leading" if pat is not None and pat.startswith(("%", "_")) else "like_prefix"
        )
        predicates.append(PredicateInfo(tbl, col, op, pat, node.sql("postgres")))
        return

    if isinstance(node, exp.Is) and isinstance(node.this, exp.Column):
        if isinstance(node.expression, exp.Null):
            tbl, col = _resolve_column(node.this, alias_map, tables_meta)
            predicates.append(PredicateInfo(tbl, col, "is_null", None, node.sql("postgres")))
        return

    # Fallback: wrapped column inside EXTRACT / arithmetic / SQL function
    if isinstance(node, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        for side in (node.left, node.right):
            if not isinstance(side, exp.Column):
                for col_node in _extract_wrapped_columns(side):
                    tbl, col = _resolve_column(col_node, alias_map, tables_meta)
                    predicates.append(PredicateInfo(tbl, col, "func", None, node.sql("postgres")))


def extract_query_structure(
    sql: str,
    tables_meta: dict[str, TableInfo] | None = None,
) -> QueryStructure:
    """Parse a PostgreSQL query into structural metadata for index/rewrite analysis."""
    tree = sqlglot.parse_one(sql, read="postgres")
    alias_map = _collect_alias_map(tree)

    select_star = False
    projected: dict[str, list[str]] = {}
    predicates: list[PredicateInfo] = []
    join_keys: list[JoinKeyInfo] = []
    order_items: list[OrderItem] = []
    group_items: list[tuple[str | None, str]] = []
    has_limit = False
    offset_value: int | None = None
    has_union_distinct = False

    if isinstance(tree, exp.Select):
        for expr in tree.expressions:
            if isinstance(expr, exp.Star):
                select_star = True
            else:
                for col_node in expr.find_all(exp.Column):
                    tbl, col_name = _resolve_column(col_node, alias_map, tables_meta)
                    if tbl:
                        cols = projected.setdefault(tbl, [])
                        if col_name not in cols:
                            cols.append(col_name)

        has_limit = tree.args.get("limit") is not None
        offset_node = tree.args.get("offset")
        if isinstance(offset_node, exp.Offset) and isinstance(offset_node.expression, exp.Literal):
            try:
                offset_value = int(offset_node.expression.this)
            except ValueError:
                offset_value = None

        order_node = tree.args.get("order")
        if isinstance(order_node, exp.Order):
            for ordered in order_node.expressions:
                if isinstance(ordered.this, exp.Column):
                    tbl, col_name = _resolve_column(ordered.this, alias_map, tables_meta)
                    order_items.append(
                        OrderItem(tbl, col_name, bool(ordered.args.get("desc", False)))
                    )

        group_node = tree.args.get("group")
        if isinstance(group_node, exp.Group):
            for g_expr in group_node.expressions:
                if isinstance(g_expr, exp.Column):
                    group_items.append(_resolve_column(g_expr, alias_map, tables_meta))

    for where_node in tree.find_all(exp.Where):
        for conj in _extract_conjuncts(where_node.this):
            _classify_predicate(conj, alias_map, tables_meta, predicates, join_keys)

    for join_node in tree.find_all(exp.Join):
        on_expr = join_node.args.get("on")
        for conj in _extract_conjuncts(on_expr):
            _classify_predicate(conj, alias_map, tables_meta, predicates, join_keys)

    for union_node in tree.find_all(exp.Union):
        if union_node.args.get("distinct", True):
            has_union_distinct = True

    return QueryStructure(
        tables=alias_map,
        select_star=select_star,
        projected_columns={k: tuple(v) for k, v in projected.items()},
        predicates=tuple(predicates),
        join_keys=tuple(join_keys),
        order_by=tuple(order_items),
        group_by=tuple(group_items),
        has_limit=has_limit,
        offset_value=offset_value,
        has_union_distinct=has_union_distinct,
    )

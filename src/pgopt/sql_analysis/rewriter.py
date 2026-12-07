"""Deterministic AST-based SQL query rewriter using sqlglot (PostgreSQL dialect)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from pgopt.models import RewriteRecommendation

_FLIP_COMPARISON: dict[type[exp.Binary], type[exp.Binary]] = {
    exp.EQ: exp.EQ,
    exp.NEQ: exp.NEQ,
    exp.GT: exp.LT,
    exp.GTE: exp.LTE,
    exp.LT: exp.GT,
    exp.LTE: exp.GTE,
}


def _parse_decimal(node: exp.Expression | None) -> Decimal | None:
    if isinstance(node, exp.Literal) and not node.is_string:
        try:
            return Decimal(str(node.this))
        except InvalidOperation:
            return None
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        try:
            return -Decimal(str(node.this.this))
        except InvalidOperation:
            return None
    return None


def _decimal_literal(value: Decimal) -> exp.Expression:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text == "-0":
        text = "0"
    if text.startswith("-"):
        return exp.Neg(this=exp.Literal.number(text[1:]))
    return exp.Literal.number(text)


def _split_and(node: exp.Expression | None) -> list[exp.Expression]:
    """Flatten top-level AND / Paren expressions into individual conjuncts."""
    if node is None:
        return []
    if isinstance(node, exp.Paren):
        return _split_and(node.this)
    if isinstance(node, exp.And):
        return _split_and(node.left) + _split_and(node.right)
    return [node]


def _paren_if_or(node: exp.Expression) -> exp.Expression:
    return exp.Paren(this=node) if isinstance(node, exp.Or) else node


def _join_and(parts: list[exp.Expression]) -> exp.Expression:
    expr = _paren_if_or(parts[0])
    for part in parts[1:]:
        expr = exp.And(this=expr, expression=_paren_if_or(part))
    return expr


def _rewrite_extract_year(tree: exp.Expression) -> bool:
    """Rewrite EXTRACT(YEAR FROM col) = YYYY into an index-friendly date range."""
    changed = False
    for eq in list(tree.find_all(exp.EQ)):
        if eq.find_ancestor(exp.Where, exp.Join, exp.Having) is None:
            continue
        left, right = eq.left, eq.right
        if isinstance(right, exp.Extract) and isinstance(left, exp.Literal):
            left, right = right, left
        if not isinstance(left, exp.Extract) or not isinstance(right, exp.Literal):
            continue
        part = left.this
        col = left.expression
        if not (isinstance(part, exp.Var) and str(part.this).upper() == "YEAR"):
            continue
        if not isinstance(col, exp.Column) or right.is_string:
            continue
        try:
            year = int(str(right.this))
        except ValueError:
            continue

        start = exp.Literal.string(f"{year}-01-01")
        end = exp.Literal.string(f"{year + 1}-01-01")
        replacement = exp.And(
            this=exp.GTE(this=col.copy(), expression=start),
            expression=exp.LT(this=col.copy(), expression=end),
        )
        if isinstance(eq.parent, (exp.Or, exp.Not)):
            replacement = exp.Paren(this=replacement)
        eq.replace(replacement)
        changed = True
    return changed


def _solve_linear_rhs(
    op: exp.Expression,
    k: Decimal,
    rhs_val: Decimal,
    *,
    col_on_left: bool,
    comp_cls: type[exp.Binary],
) -> tuple[Decimal, type[exp.Binary]] | None:
    """Solve simple linear `col <op> k <cmp> rhs_val` (or `k <op> col`) for the isolated constant."""
    if isinstance(op, exp.Mul):
        if k == 0:
            return None
        new_rhs = rhs_val / k
        if new_rhs * k != rhs_val:
            return None
        return new_rhs, (_FLIP_COMPARISON[comp_cls] if k < 0 else comp_cls)
    if isinstance(op, exp.Div):
        # Skip integer divisors because PostgreSQL truncates integer division.
        if not col_on_left or k == 0 or k == k.to_integral_value():
            return None
        return rhs_val * k, (_FLIP_COMPARISON[comp_cls] if k < 0 else comp_cls)
    if isinstance(op, exp.Add):
        return rhs_val - k, comp_cls
    if isinstance(op, exp.Sub):
        if col_on_left:
            return rhs_val + k, comp_cls
        return k - rhs_val, _FLIP_COMPARISON[comp_cls]
    return None


def _rewrite_arithmetic(tree: exp.Expression) -> bool:
    """Isolate bare columns in simple linear arithmetic comparisons (col * k > c)."""
    changed = False
    comp_types = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)

    for node in list(tree.find_all(*comp_types)):
        if node.find_ancestor(exp.Where, exp.Join, exp.Having) is None:
            continue
        comp_cls: type[exp.Binary] = type(node)
        left, right = node.left, node.right

        # Normalize so arithmetic expression is on the left and constant is on the right.
        if _parse_decimal(left) is not None and isinstance(
            right, (exp.Mul, exp.Div, exp.Add, exp.Sub)
        ):
            left, right = right, left
            comp_cls = _FLIP_COMPARISON[comp_cls]

        rhs_val = _parse_decimal(right)
        if rhs_val is None or not isinstance(left, (exp.Mul, exp.Div, exp.Add, exp.Sub)):
            continue

        a_left, a_right = left.left, left.right
        col: exp.Column | None = None
        k: Decimal | None = None
        col_on_left = True

        if isinstance(a_left, exp.Column) and (d := _parse_decimal(a_right)) is not None:
            col, k, col_on_left = a_left, d, True
        elif isinstance(a_right, exp.Column) and (d := _parse_decimal(a_left)) is not None:
            col, k, col_on_left = a_right, d, False

        if col is None or k is None:
            continue

        solved = _solve_linear_rhs(left, k, rhs_val, col_on_left=col_on_left, comp_cls=comp_cls)
        if solved is None:
            continue

        new_rhs, new_cmp = solved
        node.replace(new_cmp(this=col.copy(), expression=_decimal_literal(new_rhs)))
        changed = True
    return changed


def _rewrite_having_pushdown(tree: exp.Expression) -> bool:
    """Move non-aggregated HAVING conjuncts into WHERE."""
    changed = False
    for select in list(tree.find_all(exp.Select)):
        having = select.args.get("having")
        if not isinstance(having, exp.Having) or select.args.get("group") is None:
            continue
        conjuncts = _split_and(having.this)
        pushable = [c for c in conjuncts if c.find(exp.AggFunc) is None]
        remaining = [c for c in conjuncts if c.find(exp.AggFunc) is not None]
        if not pushable:
            continue

        where = select.args.get("where")
        existing = _split_and(where.this) if isinstance(where, exp.Where) else []
        select.set("where", exp.Where(this=_join_and(existing + [p.copy() for p in pushable])))
        if remaining:
            select.set("having", exp.Having(this=_join_and(remaining)))
        else:
            select.set("having", None)
        changed = True
    return changed


def _select_alias_map(select: exp.Select) -> dict[str, str]:
    aliases: dict[str, str] = {}
    from_node = select.args.get("from_")
    if (
        isinstance(from_node, exp.From)
        and isinstance(from_node.this, exp.Table)
        and from_node.this.name
    ):
        tbl = from_node.this
        aliases[tbl.alias_or_name] = tbl.name
        aliases.setdefault(tbl.name, tbl.name)
    for join in select.args.get("joins") or ():
        if isinstance(join, exp.Join) and isinstance(join.this, exp.Table) and join.this.name:
            tbl = join.this
            aliases[tbl.alias_or_name] = tbl.name
            aliases.setdefault(tbl.name, tbl.name)
    return aliases


def _is_col_not_null(
    col_expr: exp.Expression,
    select: exp.Select | None,
    not_null_by_table: dict[str, frozenset[str]],
) -> bool:
    if not isinstance(col_expr, exp.Column) or select is None:
        return False
    aliases = _select_alias_map(select)
    if col_expr.table:
        tbl_name = aliases.get(col_expr.table)
    else:
        distinct = set(aliases.values())
        tbl_name = next(iter(distinct)) if len(distinct) == 1 else None
    if not tbl_name:
        return False
    return col_expr.name in not_null_by_table.get(tbl_name, frozenset())


def _in_positive_where_context(node: exp.Expression) -> bool:
    """Return True if node sits in a positive WHERE/AND boolean context (not OR/NOT/SELECT)."""
    cur = node.parent
    while cur is not None:
        if isinstance(cur, exp.Where):
            return True
        if isinstance(cur, (exp.And, exp.Paren)):
            cur = cur.parent
            continue
        return False
    return False


def _resolve_outer_column(
    outer_expr: exp.Expression,
    outer_select: exp.Select | None,
    sub_select: exp.Select,
) -> exp.Expression | None:
    """Qualify an unambiguous outer column and guard against inner-table alias collisions."""
    if isinstance(outer_expr, exp.Column) and not outer_expr.table:
        from_node = outer_select.args.get("from_") if outer_select else None
        joins = outer_select.args.get("joins") if outer_select else None
        if (
            isinstance(from_node, exp.From)
            and isinstance(from_node.this, exp.Table)
            and not joins
        ):
            outer_expr = exp.Column(
                this=outer_expr.this.copy(),
                table=exp.to_identifier(from_node.this.alias_or_name),
            )
        else:
            # Skip unqualified outer column in multi-table queries to avoid misbinding.
            return None

    if isinstance(outer_expr, exp.Column) and outer_expr.table:
        inner_aliases = {t.alias_or_name for t in sub_select.find_all(exp.Table) if t.name}
        if outer_expr.table in inner_aliases:
            return None
    return outer_expr


def _rewrite_subquery_in(
    tree: exp.Expression,
    *,
    negated: bool,
    not_null_by_table: dict[str, frozenset[str]] | None = None,
) -> bool:
    """Rewrite `col NOT IN (SELECT x ...)` -> `NOT EXISTS` or `col IN (SELECT ...)` -> `EXISTS`."""
    changed = False
    candidates = list(tree.find_all(exp.Not)) if negated else list(tree.find_all(exp.In))

    for node in candidates:
        if negated:
            if not isinstance(node, exp.Not):
                continue
            in_node = node.this
            if not isinstance(in_node, exp.In):
                continue
            target: exp.Expression = node
        else:
            if not isinstance(node, exp.In) or isinstance(node.parent, exp.Not):
                continue
            in_node = node
            target = node
            if not _in_positive_where_context(target):
                continue

        subquery = in_node.args.get("query")
        if not isinstance(subquery, exp.Subquery):
            continue
        sub_select = subquery.this
        if not isinstance(sub_select, exp.Select):
            continue
        if len(sub_select.expressions) != 1:
            continue
        if (
            sub_select.args.get("limit") is not None
            or sub_select.args.get("offset") is not None
            or sub_select.args.get("group") is not None
            or sub_select.args.get("having") is not None
        ):
            continue

        outer_select = node.find_ancestor(exp.Select)
        outer_expr = _resolve_outer_column(in_node.this, outer_select, sub_select)
        if outer_expr is None:
            continue

        inner_expr = sub_select.expressions[0]
        if isinstance(inner_expr, exp.Alias):
            inner_expr = inner_expr.this
        if inner_expr.find(exp.AggFunc) is not None or inner_expr.find(exp.Window) is not None:
            continue

        if (
            negated
            and not_null_by_table is not None
            and not (
                _is_col_not_null(outer_expr, outer_select, not_null_by_table)
                and _is_col_not_null(inner_expr, sub_select, not_null_by_table)
            )
        ):
            continue

        corr = exp.EQ(this=inner_expr.copy(), expression=outer_expr.copy())
        new_sub = sub_select.copy()
        new_sub.set("expressions", [exp.Literal.number(1)])
        new_sub.set("distinct", None)

        old_where = new_sub.args.get("where")
        if isinstance(old_where, exp.Where):
            new_sub.set(
                "where",
                exp.Where(this=exp.And(this=_paren_if_or(old_where.this), expression=corr)),
            )
        else:
            new_sub.set("where", exp.Where(this=corr))

        exists_node: exp.Expression = exp.Exists(this=new_sub)
        if negated:
            exists_node = exp.Not(this=exists_node)
        target.replace(exists_node)
        changed = True
    return changed


def apply_rewrites(
    sql: str,
    *,
    not_null_by_table: dict[str, frozenset[str]] | None = None,
) -> tuple[str, list[RewriteRecommendation]]:
    """Apply deterministic AST rewrites and collect all advisory rewrite recommendations."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except ParseError as exc:
        raise ValueError(f"Invalid SQL syntax: {exc}") from exc
    recommendations: list[RewriteRecommendation] = []

    auto_rules: tuple[tuple[str, str, str, str | None, object], ...] = (
        (
            "NON_SARGABLE_DATE_EXTRACT",
            "Convert EXTRACT(YEAR FROM col) to SARGable date range",
            (
                "Wrapping a date/timestamp column in EXTRACT() prevents PostgreSQL from using a "
                "standard B-tree range scan. Rewriting to [YYYY-01-01, YYYY+1-01-01) preserves "
                "semantics and unlocks B-tree range scans."
            ),
            None,
            _rewrite_extract_year,
        ),
        (
            "NON_SARGABLE_ARITHMETIC",
            "Isolate column from arithmetic expression",
            (
                "Applying arithmetic directly to a filtered column blocks index lookups. Moving "
                "the constant factor to the right-hand side restores SARGability."
            ),
            None,
            _rewrite_arithmetic,
        ),
        (
            "HAVING_PREDICATE_PUSHDOWN",
            "Push non-aggregated HAVING filter down to WHERE",
            (
                "Filtering grouping columns in HAVING forces PostgreSQL to scan and aggregate all "
                "rows before discarding groups. Moving it to WHERE filters rows before grouping "
                "and enables index usage."
            ),
            None,
            _rewrite_having_pushdown,
        ),
        (
            "NOT_IN_TO_NOT_EXISTS",
            "Rewrite NOT IN (subquery) to NOT EXISTS",
            (
                "NOT EXISTS allows PostgreSQL to choose a Hash Anti Join or indexed anti-join "
                "without NULL-trap fallbacks."
            ),
            (
                "Semantically identical when both compared columns are NOT NULL; if nullable, "
                "NOT IN returns zero rows whenever any NULL is present whereas NOT EXISTS "
                "returns unmatched outer rows."
            ),
            lambda t: _rewrite_subquery_in(
                t, negated=True, not_null_by_table=not_null_by_table
            ),
        ),
        (
            "IN_SUBQUERY_TO_EXISTS",
            "Rewrite IN (subquery) to EXISTS semi-join",
            "EXISTS stops at the first matching inner row and gives the planner cleaner semi-join paths.",
            None,
            lambda t: _rewrite_subquery_in(t, negated=False),
        ),
    )

    for rule_id, title, rationale, caveat, transform in auto_rules:
        before_sql = tree.sql(dialect="postgres")
        if transform(tree):  # type: ignore[operator]
            after_sql = tree.sql(dialect="postgres")
            if after_sql != before_sql:
                recommendations.append(
                    RewriteRecommendation(
                        rule_id=rule_id,
                        title=title,
                        rationale=rationale,
                        original_sql=before_sql,
                        rewritten_sql=after_sql,
                        severity="high" if rule_id.startswith("NON_SARGABLE") else "medium",
                        auto_apply=True,
                        caveat=caveat,
                    )
                )
        if rule_id == "NOT_IN_TO_NOT_EXISTS" and not_null_by_table is not None:
            advisory_tree = tree.copy()
            if _rewrite_subquery_in(advisory_tree, negated=True, not_null_by_table=None):
                advisory_sql = advisory_tree.sql(dialect="postgres")
                if advisory_sql != before_sql:
                    recommendations.append(
                        RewriteRecommendation(
                            rule_id=rule_id,
                            title=title,
                            rationale=rationale,
                            original_sql=tree.sql(dialect="postgres"),
                            rewritten_sql=advisory_sql,
                            severity="medium",
                            auto_apply=False,
                            caveat=(
                                "Auto-apply disabled: outer or subquery column is not verified "
                                "NOT NULL in pg_attribute; verify NULL semantics before applying."
                            ),
                        )
                    )

    final_sql = (
        tree.sql(dialect="postgres")
        if any(r.auto_apply for r in recommendations)
        else sql.strip().removesuffix(";").strip()
    )

    # Advisory-only rules (do not alter query output automatically)
    for select in tree.find_all(exp.Select):
        if any(e.is_star for e in select.expressions):
            recommendations.append(
                RewriteRecommendation(
                    rule_id="SELECT_STAR_PROJECTION",
                    title="Avoid SELECT * in performance-critical queries",
                    rationale=(
                        "Selecting all columns increases heap/TOAST I/O and prevents PostgreSQL "
                        "from using an Index-Only Scan even with a covering index."
                    ),
                    original_sql=final_sql,
                    rewritten_sql=final_sql,
                    severity="low",
                    auto_apply=False,
                    caveat="Replace `*` explicitly with the columns required by the caller.",
                )
            )
            break

    if any(u.args.get("distinct", True) for u in tree.find_all(exp.Union)):
        recommendations.append(
            RewriteRecommendation(
                rule_id="UNION_TO_UNION_ALL",
                title="Consider UNION ALL instead of UNION",
                rationale=(
                    "UNION performs a full Sort/HashAggregate deduplication across both branches; "
                    "UNION ALL streams rows directly with zero deduplication cost."
                ),
                original_sql=final_sql,
                rewritten_sql=final_sql,
                severity="low",
                auto_apply=False,
                caveat="Safe only when branches are disjoint or duplicate rows are acceptable.",
            )
        )

    for offset_node in tree.find_all(exp.Offset):
        if (
            isinstance(offset_node.expression, exp.Literal)
            and not offset_node.expression.is_string
        ):
            try:
                offset_val = int(offset_node.expression.this)
            except ValueError:
                offset_val = 0
            if offset_val >= 1_000:
                recommendations.append(
                    RewriteRecommendation(
                        rule_id="HIGH_OFFSET_PAGINATION",
                        title="Replace deep OFFSET with keyset pagination",
                        rationale=(
                            f"OFFSET {offset_val:,} still forces PostgreSQL to scan and discard "
                            "leading rows; keyset pagination (`WHERE (sort_col, id) < (...)`) "
                            "keeps page fetches O(log N)."
                        ),
                        original_sql=final_sql,
                        rewritten_sql=final_sql,
                        severity="medium",
                        auto_apply=False,
                        caveat="Requires stable deterministic sort keys (e.g. `(listed_at, id)`).",
                    )
                )
                break

    return final_sql, recommendations

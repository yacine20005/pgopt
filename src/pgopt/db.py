"""Database connection and safe read-only EXPLAIN execution helpers."""

from __future__ import annotations

import os
from typing import Any

import psycopg
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

DEFAULT_DSN = "postgresql://pgopt:pgopt@localhost:5433/pgopt"


def get_dsn(dsn: str | None = None) -> str:
    """Resolve the PostgreSQL connection DSN from argument, environment, or default."""
    if dsn:
        return dsn
    return os.environ.get("PGOPT_DSN", DEFAULT_DSN)


def connect(dsn: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    """Open a PostgreSQL connection using psycopg3."""
    return psycopg.connect(get_dsn(dsn), autocommit=autocommit)


def has_extension(conn: psycopg.Connection, name: str) -> bool:
    """Return True if the given extension is installed in the connected database."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = %s;", (name,))
        return cur.fetchone() is not None


def has_hypopg(conn: psycopg.Connection) -> bool:
    """Return True if the HypoPG extension is available."""
    return has_extension(conn, "hypopg")


def _validate_single_statement(sql: str) -> str:
    """Validate that input contains a single SQL statement and strip trailing semicolon."""
    cleaned = sql.strip()
    if not cleaned:
        raise ValueError("SQL query must not be empty.")
    try:
        raw_stmts = [stmt for stmt in sqlglot.parse(cleaned, read="postgres") if stmt is not None]
    except ParseError as exc:
        raise ValueError(f"Invalid SQL syntax: {exc}") from exc
    stmts = [stmt for stmt in raw_stmts if not isinstance(stmt, exp.Semicolon)]
    if not stmts:
        raise ValueError("SQL query must not be empty.")
    if len(stmts) > 1:
        raise ValueError("Only a single SQL statement is allowed in explain_query.")
    if any(isinstance(stmt, exp.Semicolon) for stmt in raw_stmts):
        return stmts[0].sql("postgres")
    return cleaned.removesuffix(";").strip()


def explain_query(
    conn: psycopg.Connection,
    sql: str,
    *,
    analyze: bool = True,
    buffers: bool = True,
    statement_timeout_ms: int = 30_000,
) -> dict[str, Any]:
    """Run EXPLAIN (FORMAT JSON) inside a READ ONLY transaction and always roll back."""
    if conn.autocommit:
        raise ValueError("explain_query requires a non-autocommit connection.")
    if statement_timeout_ms <= 0:
        raise ValueError("statement_timeout_ms must be positive.")

    statement = _validate_single_statement(sql)
    options: list[str] = []
    if analyze:
        options.append("ANALYZE")
        if buffers:
            options.append("BUFFERS")
    options.append("FORMAT JSON")
    explain_sql = f"EXPLAIN ({', '.join(options)}) {statement}"

    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL TRANSACTION READ ONLY;")
            cur.execute(f"SET LOCAL statement_timeout = {int(statement_timeout_ms)};")
            cur.execute(explain_sql)
            row = cur.fetchone()
    finally:
        conn.rollback()

    if not row or not row[0]:
        raise RuntimeError("PostgreSQL returned an empty EXPLAIN payload.")

    payload = row[0]
    if isinstance(payload, list):
        return payload[0]
    return payload

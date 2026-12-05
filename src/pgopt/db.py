"""Database connection and safe read-only EXPLAIN execution helpers."""

from __future__ import annotations

import os
from typing import Any

import psycopg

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
    """Strip whitespace and trailing semicolon, rejecting empty or multi-statement SQL."""
    cleaned = sql.strip()
    if not cleaned:
        raise ValueError("SQL query must not be empty.")

    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    semicolon_positions: list[int] = []
    i = 0
    n = len(cleaned)

    while i < n:
        ch = cleaned[i]
        nxt = cleaned[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
        elif in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 1
        elif in_single:
            if ch == "'":
                if nxt == "'":
                    i += 1
                else:
                    in_single = False
        elif in_double:
            if ch == '"':
                if nxt == '"':
                    i += 1
                else:
                    in_double = False
        else:
            if ch == "-" and nxt == "-":
                in_line_comment = True
                i += 1
            elif ch == "/" and nxt == "*":
                in_block_comment = True
                i += 1
            elif ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == ";":
                semicolon_positions.append(i)
        i += 1

    if semicolon_positions:
        if len(semicolon_positions) > 1 or semicolon_positions[0] != n - 1:
            raise ValueError("Only a single SQL statement is allowed in explain_query.")
        cleaned = cleaned[:-1].strip()

    if not cleaned:
        raise ValueError("SQL query must not be empty.")
    return cleaned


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

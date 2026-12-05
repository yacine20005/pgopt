"""Database connection helpers for pgopt."""

from __future__ import annotations

import os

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

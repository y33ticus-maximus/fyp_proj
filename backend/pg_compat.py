"""Small compatibility layer for existing SQLite-shaped PPE SQL on Neon PostgreSQL.

The original SQLite path is left untouched for existing tests and local use.
PostgreSQL gets real transactions, server-generated IDs, and compatible rows.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import re


def postgres_enabled() -> bool:
    return bool(os.getenv("DATABASE_URL", "").strip())


class CompatRow(dict):
    """Dictionary row with SQLite's numeric-column indexing as well."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class CompatCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def fetchone(self):
        row = self._cursor.fetchone()
        return CompatRow(row) if row is not None else None

    def fetchall(self):
        return [CompatRow(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield CompatRow(row)


class PostgresCompatConnection:
    """Only adapts the few SQLite cursor behaviors this prototype depends on."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql: str, params=None):
        # SQLite BEGIN IMMEDIATE serializes writers for incident grouping. Use a
        # transaction-scoped PostgreSQL advisory lock to retain that behavior in
        # this single-prototype database (prevents duplicate video incidents).
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            self.connection.execute("SELECT pg_advisory_xact_lock(730915271)")
            return None
        sql = re.sub(r"\bMIN\(first_video_seconds\s*,", "LEAST(first_video_seconds,", sql, flags=re.I)
        sql = re.sub(r"\bMAX\(last_video_seconds\s*,", "GREATEST(last_video_seconds,", sql, flags=re.I)
        sql = re.sub(r"\s+COLLATE\s+NOCASE", "", sql, flags=re.I)
        # Psycopg uses %s / %(name)s, while sqlite uses ? and :name.
        if isinstance(params, dict):
            sql = re.sub(r"(?<!:):([A-Za-z_]\w*)", lambda m: "%(" + m[1] + ")s", sql)
        elif params is not None:
            sql = sql.replace("?", "%s")
        # PostgreSQL requires RETURNING to recover the generated PK; sqlite's
        # Cursor.lastrowid was used in the original incident grouping logic.
        generating_id = bool(re.match(r"\s*INSERT\s+INTO\s+(incidents|analyses)\b", sql, re.I))
        if generating_id and not re.search(r"\bRETURNING\b", sql, re.I):
            sql = sql.rstrip().rstrip(";") + " RETURNING id"
        cursor = self.connection.execute(sql, params)
        if generating_id:
            row = cursor.fetchone()
            return CompatCursor(cursor, row["id"] if row else None)
        return CompatCursor(cursor)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


@contextmanager
def postgres_connection():
    import psycopg
    from psycopg.rows import dict_row

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is required for PostgreSQL mode")
    with psycopg.connect(url, row_factory=dict_row, connect_timeout=15) as conn:
        yield PostgresCompatConnection(conn)

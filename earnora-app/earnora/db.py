from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from contextlib import contextmanager
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
SCHEMA_PATH = BASE_DIR / "database" / "schema.sql"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if DATABASE_URL:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg import IntegrityError as IntegrityError, Error as DatabaseError
else:
    psycopg = None
    dict_row = None
    IntegrityError = sqlite3.IntegrityError
    DatabaseError = sqlite3.Error


class PostgresCompat:
    """Small compatibility wrapper for the existing qmark-parameterized SQL layer."""
    def __init__(self, raw: Any):
        self.raw = raw

    def execute(self, query: str, params: tuple | list | None = None):
        sql = query.replace("owner_user_id IS ?", "owner_user_id IS NOT DISTINCT FROM %s")
        sql = sql.replace("?", "%s")
        return self.raw.execute(sql, tuple(params or ()))

    def commit(self):
        return self.raw.commit()

    def rollback(self):
        return self.raw.rollback()

    def close(self):
        return self.raw.close()

    def __getattr__(self, name: str):
        return getattr(self.raw, name)


def db_path() -> Path:
    raw = os.getenv("EARNORA_DB_PATH", "./data/earnora.sqlite3")
    path = Path(raw)
    if not path.is_absolute():
        path = (BASE_DIR / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def connect():
    if DATABASE_URL:
        raw = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
        return PostgresCompat(raw)
    conn = sqlite3.connect(db_path(), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 20000")
    return conn


def postgres_schema(schema: str) -> list[str]:
    """Translate the portable SQLite schema to PostgreSQL and append immutable-ledger triggers."""
    import sqlparse

    schema = schema.replace("PRAGMA foreign_keys = ON;", "")
    schema = schema.replace(" TEXT NOT NULL UNIQUE COLLATE NOCASE", " TEXT NOT NULL UNIQUE")
    schema = schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    schema = re.sub(r"CREATE TRIGGER IF NOT EXISTS .*?END;", "", schema, flags=re.I | re.S)
    schema = schema.replace("INSERT OR IGNORE INTO platform_settings", "INSERT INTO platform_settings")
    statements = [s.strip() for s in sqlparse.split(schema) if s.strip()]
    for index, statement in enumerate(statements):
        if "INSERT INTO platform_settings(key,value) VALUES" in statement:
            statements[index] = statement.rstrip().rstrip(";") + " ON CONFLICT (key) DO NOTHING"

    statements.extend([
        """CREATE OR REPLACE FUNCTION earnora_immutable_ledger_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          RAISE EXCEPTION 'ledger rows are immutable; create a reversing transaction instead';
        END; $$""",
        "DROP TRIGGER IF EXISTS ledger_entries_immutable ON ledger_entries",
        "CREATE TRIGGER ledger_entries_immutable BEFORE UPDATE OR DELETE ON ledger_entries FOR EACH ROW EXECUTE FUNCTION earnora_immutable_ledger_guard()",
        "DROP TRIGGER IF EXISTS ledger_transactions_immutable ON ledger_transactions",
        "CREATE TRIGGER ledger_transactions_immutable BEFORE UPDATE OR DELETE ON ledger_transactions FOR EACH ROW EXECUTE FUNCTION earnora_immutable_ledger_guard()",
    ])
    return statements


def init_db() -> None:
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    if DATABASE_URL:
        conn = connect()
        try:
            for statement in postgres_schema(schema):
                conn.execute(statement)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return
    conn = connect()
    try:
        conn.executescript(schema)
    finally:
        conn.close()


@contextmanager
def transaction(immediate: bool = True):
    conn = connect()
    try:
        if DATABASE_URL:
            conn.execute("BEGIN")
            conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        else:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

"""Database persistence for NetChat (Phase 12: Neon Postgres + SQLite fallback).

Uses psycopg_pool.ConnectionPool when DATABASE_URL starts with "postgres",
otherwise falls back to local SQLite (DB_PATH). Never logs DATABASE_URL.
"""

import atexit
import sqlite3
import threading
import time
from typing import Any

from app.config import DATABASE_URL, DB_PATH

_db_lock = threading.Lock()
_pg_pool: Any = None
_pg_pool_lock = threading.Lock()


def _use_postgres() -> bool:
    """Return True when configured with a PostgreSQL DATABASE_URL."""
    return DATABASE_URL.startswith("postgres")


def _sql(query: str) -> str:
    """Adapt SQLite '?' placeholders to '%s' when running on PostgreSQL."""
    return query.replace("?", "%s") if _use_postgres() else query


def _get_pg_pool():
    """Lazily create and return the psycopg ConnectionPool for Neon Postgres."""
    global _pg_pool
    with _pg_pool_lock:
        if _pg_pool is not None:
            return _pg_pool
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        _pg_pool = ConnectionPool(
            conninfo=DATABASE_URL,
            min_size=1,
            max_size=5,
            timeout=10.0,
            open=True,
            check=ConnectionPool.check_connection,
            kwargs={"sslmode": "require", "row_factory": dict_row},
        )
        return _pg_pool


@atexit.register
def _close_pg_pool() -> None:
    """Close the Postgres connection pool cleanly before interpreter shutdown."""
    global _pg_pool
    if _pg_pool is not None:
        try:
            _pg_pool.close()
        except Exception:
            pass
        _pg_pool = None


def _connect_sqlite() -> sqlite3.Connection:
    """Open a SQLite connection with row dictionary access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _run_query(
    query: str,
    params: tuple[Any, ...] = (),
    *,
    fetch: str = "none",
) -> Any:
    """Execute a query on Postgres (with 1 OperationalError retry) or SQLite."""
    sql = _sql(query)
    if _use_postgres():
        import psycopg

        pool = _get_pg_pool()
        for attempt in range(2):
            try:
                with pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(sql, params)
                        if fetch == "one":
                            res = cur.fetchone()
                        elif fetch == "all":
                            res = cur.fetchall()
                        elif fetch == "rowcount":
                            res = cur.rowcount
                        else:
                            res = None
                    conn.commit()
                return res
            except psycopg.OperationalError:
                if attempt == 1:
                    raise
    else:
        with _db_lock:
            with _connect_sqlite() as conn:
                cur = conn.execute(sql, params)
                if fetch == "one":
                    row = cur.fetchone()
                    res = dict(row) if row is not None else None
                elif fetch == "all":
                    res = [dict(r) for r in cur.fetchall()]
                elif fetch == "rowcount":
                    res = cur.rowcount
                else:
                    res = None
                conn.commit()
                return res


def init_db() -> None:
    """Create the bans and messages tables idempotently."""
    if _use_postgres():
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS bans (
                nickname TEXT PRIMARY KEY,
                banned_at BIGINT NOT NULL,
                banned_by TEXT NOT NULL,
                last_addr TEXT NOT NULL
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id BIGSERIAL PRIMARY KEY,
                ts BIGINT NOT NULL,
                room TEXT NOT NULL,
                sender TEXT NOT NULL,
                text TEXT NOT NULL
            )
            """
        )
    else:
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS bans (
                nickname TEXT PRIMARY KEY,
                banned_at INTEGER NOT NULL,
                banned_by TEXT NOT NULL,
                last_addr TEXT NOT NULL
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                room TEXT NOT NULL,
                sender TEXT NOT NULL,
                text TEXT NOT NULL
            )
            """
        )
    _run_query("CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id)")


def check_db() -> bool:
    """Run a lightweight SELECT 1 to verify database connectivity."""
    try:
        _run_query("SELECT 1", fetch="one")
        return True
    except Exception:
        return False


def add_ban(nickname: str, banned_by: str, last_addr: str = "") -> None:
    """Insert or update a banned nickname (stored lowercase)."""
    clean_nick = nickname.strip().lower()
    _run_query(
        """
        INSERT INTO bans (nickname, banned_at, banned_by, last_addr)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(nickname) DO UPDATE SET
            banned_at = EXCLUDED.banned_at,
            banned_by = EXCLUDED.banned_by,
            last_addr = EXCLUDED.last_addr
        """,
        (clean_nick, int(time.time()), banned_by, last_addr),
    )


def remove_ban(nickname: str) -> bool:
    """Remove a nickname from the bans table. Returns True if a row was deleted."""
    clean_nick = nickname.strip().lower()
    deleted = _run_query("DELETE FROM bans WHERE nickname = ?", (clean_nick,), fetch="rowcount")
    return bool(deleted and deleted > 0)


def is_banned(nickname: str) -> bool:
    """Return True if the nickname (case-insensitive) is currently banned."""
    clean_nick = nickname.strip().lower()
    row = _run_query("SELECT 1 FROM bans WHERE nickname = ?", (clean_nick,), fetch="one")
    return row is not None


def list_bans() -> list[dict[str, Any]]:
    """Return all banned records ordered newest-first."""
    return _run_query(
        "SELECT nickname, banned_at, banned_by, last_addr FROM bans ORDER BY banned_at DESC",
        fetch="all",
    )


def save_message(ts: int, room: str, sender: str, text: str) -> None:
    """Persist one room chat message verbatim (UTF-8)."""
    _run_query(
        "INSERT INTO messages (ts, room, sender, text) VALUES (?, ?, ?, ?)",
        (ts, room, sender, text),
    )


def get_history(room: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to `limit` most recent messages for `room`, oldest first."""
    rows = _run_query(
        """
        SELECT id, ts, room, sender, text
        FROM messages
        WHERE room = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (room, limit),
        fetch="all",
    )
    return list(reversed(rows))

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


def _ensure_column(table: str, column: str, col_def: str) -> None:
    """Idempotently add a column to an existing table on SQLite or Postgres."""
    if _use_postgres():
        _run_query(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {col_def}")
    else:
        rows = _run_query(f"PRAGMA table_info({table})", fetch="all")
        if not any(r["name"] == column for r in rows):
            _run_query(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_db() -> None:
    """Create the bans, mutes, messages, and audit_log tables idempotently."""
    int_type = "BIGINT" if _use_postgres() else "INTEGER"
    if _use_postgres():
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS bans (
                nickname TEXT PRIMARY KEY,
                banned_at BIGINT NOT NULL,
                banned_by TEXT NOT NULL,
                last_addr TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                expires_at BIGINT,
                banned_by_role TEXT NOT NULL DEFAULT 'admin'
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS mutes (
                nickname TEXT PRIMARY KEY,
                until_ts BIGINT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                muted_by TEXT NOT NULL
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
                last_addr TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                expires_at INTEGER,
                banned_by_role TEXT NOT NULL DEFAULT 'admin'
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS mutes (
                nickname TEXT PRIMARY KEY,
                until_ts INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                muted_by TEXT NOT NULL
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
    _ensure_column("bans", "reason", "TEXT NOT NULL DEFAULT ''")
    _ensure_column("bans", "expires_at", int_type)
    _ensure_column("bans", "banned_by_role", "TEXT NOT NULL DEFAULT 'admin'")
    _run_query("CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id)")

    if _use_postgres():
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id BIGSERIAL PRIMARY KEY,
                ts BIGINT NOT NULL,
                actor_role TEXT NOT NULL,
                actor_label TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                detail TEXT NOT NULL,
                ip TEXT NOT NULL
            )
            """
        )
    else:
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                actor_role TEXT NOT NULL,
                actor_label TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                detail TEXT NOT NULL,
                ip TEXT NOT NULL
            )
            """
        )
    _run_query("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts DESC)")


def check_db() -> bool:
    """Run a lightweight SELECT 1 to verify database connectivity."""
    try:
        _run_query("SELECT 1", fetch="one")
        return True
    except Exception:
        return False


def add_ban(
    nickname: str,
    banned_by: str,
    last_addr: str = "",
    reason: str = "",
    expires_at: int | None = None,
    banned_by_role: str = "admin",
) -> None:
    """Insert or update a banned nickname (stored lowercase)."""
    clean_nick = nickname.strip().lower()
    _run_query(
        """
        INSERT INTO bans (nickname, banned_at, banned_by, last_addr, reason, expires_at, banned_by_role)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(nickname) DO UPDATE SET
            banned_at = EXCLUDED.banned_at,
            banned_by = EXCLUDED.banned_by,
            last_addr = EXCLUDED.last_addr,
            reason = EXCLUDED.reason,
            expires_at = EXCLUDED.expires_at,
            banned_by_role = EXCLUDED.banned_by_role
        """,
        (clean_nick, int(time.time()), banned_by, last_addr, reason, expires_at, banned_by_role),
    )


def remove_ban(nickname: str) -> bool:
    """Remove a nickname from the bans table. Returns True if a row was deleted."""
    clean_nick = nickname.strip().lower()
    deleted = _run_query("DELETE FROM bans WHERE nickname = ?", (clean_nick,), fetch="rowcount")
    return bool(deleted and deleted > 0)


def get_ban(nickname: str) -> dict[str, Any] | None:
    """Return active ban record for nickname, or None if not banned / expired."""
    clean_nick = nickname.strip().lower()
    row = _run_query(
        """
        SELECT nickname, banned_at, banned_by, banned_by_role, last_addr, reason, expires_at
        FROM bans
        WHERE nickname = ?
        """,
        (clean_nick,),
        fetch="one",
    )
    if row is None:
        return None
    if row["expires_at"] is not None and row["expires_at"] <= int(time.time()):
        remove_ban(clean_nick)
        return None
    return row


def is_banned(nickname: str) -> bool:
    """Return True if the nickname (case-insensitive) has an active ban."""
    return get_ban(nickname) is not None


def list_bans() -> list[dict[str, Any]]:
    """Return all active banned records ordered newest-first."""
    now = int(time.time())
    return _run_query(
        """
        SELECT nickname, banned_at, banned_by, banned_by_role, last_addr, reason, expires_at
        FROM bans
        WHERE expires_at IS NULL OR expires_at > ?
        ORDER BY banned_at DESC
        """,
        (now,),
        fetch="all",
    )


def add_mute(nickname: str, until_ts: int, reason: str, muted_by: str) -> None:
    """Insert or update a timed mute for a nickname (stored lowercase)."""
    clean_nick = nickname.strip().lower()
    _run_query(
        """
        INSERT INTO mutes (nickname, until_ts, reason, muted_by)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(nickname) DO UPDATE SET
            until_ts = EXCLUDED.until_ts,
            reason = EXCLUDED.reason,
            muted_by = EXCLUDED.muted_by
        """,
        (clean_nick, until_ts, reason, muted_by),
    )


def remove_mute(nickname: str) -> bool:
    """Remove a mute by nickname."""
    clean_nick = nickname.strip().lower()
    deleted = _run_query("DELETE FROM mutes WHERE nickname = ?", (clean_nick,), fetch="rowcount")
    return bool(deleted and deleted > 0)


def get_mute(nickname: str) -> dict[str, Any] | None:
    """Return active mute for nickname, or None if not muted / expired."""
    clean_nick = nickname.strip().lower()
    row = _run_query(
        "SELECT nickname, until_ts, reason, muted_by FROM mutes WHERE nickname = ?",
        (clean_nick,),
        fetch="one",
    )
    if row is None:
        return None
    if row["until_ts"] <= int(time.time()):
        remove_mute(clean_nick)
        return None
    return row


def list_mutes() -> list[dict[str, Any]]:
    """Return all currently active mutes."""
    now = int(time.time())
    return _run_query(
        """
        SELECT nickname, until_ts, reason, muted_by
        FROM mutes
        WHERE until_ts > ?
        ORDER BY until_ts ASC
        """,
        (now,),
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


def add_audit(
    actor_role: str,
    actor_label: str,
    action: str,
    target: str = "",
    detail: str = "",
    ip: str = "",
) -> None:
    """Append an immutable audit log entry."""
    _run_query(
        """
        INSERT INTO audit_log (ts, actor_role, actor_label, action, target, detail, ip)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (int(time.time()), actor_role, actor_label, action, target, detail, ip),
    )


def list_audit(
    actor: str = "",
    action: str = "",
    date_from: int | None = None,
    date_to: int | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """Return paginated audit log entries (newest first) with parameterized filters."""
    page = max(1, page)
    page_size = max(1, min(100, page_size))
    clauses = ["1=1"]
    params: list[Any] = []

    if actor.strip():
        clauses.append("LOWER(actor_label) LIKE LOWER(?)")
        params.append(f"%{actor.strip()}%")
    if action.strip():
        clauses.append("LOWER(action) LIKE LOWER(?)")
        params.append(f"%{action.strip()}%")
    if date_from is not None:
        clauses.append("ts >= ?")
        params.append(date_from)
    if date_to is not None:
        clauses.append("ts <= ?")
        params.append(date_to)

    where_sql = " AND ".join(clauses)
    count_row = _run_query(
        f"SELECT COUNT(*) AS cnt FROM audit_log WHERE {where_sql}",
        tuple(params),
        fetch="one",
    )
    total = int(count_row["cnt"]) if count_row else 0
    offset = (page - 1) * page_size
    items = _run_query(
        f"""
        SELECT id, ts, actor_role, actor_label, action, target, detail, ip
        FROM audit_log
        WHERE {where_sql}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [page_size, offset]),
        fetch="all",
    )
    return {"items": items, "total": total, "page": page, "page_size": page_size}

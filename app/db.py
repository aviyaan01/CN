"""Database persistence for NetChat (Phase 12: Neon Postgres + SQLite fallback).

Uses psycopg_pool.ConnectionPool when DATABASE_URL starts with "postgres",
otherwise falls back to local SQLite (DB_PATH). Never logs DATABASE_URL.
"""

import atexit
from datetime import datetime, timezone
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from typing import Any
import unicodedata

try:
    from argon2 import PasswordHasher as _Argon2Hasher
    from argon2.exceptions import VerifyMismatchError as _Argon2Mismatch
except ImportError:  # pragma: no cover - fallback when argon2-cffi is not installed
    _Argon2Hasher = None
    _Argon2Mismatch = Exception

from app.config import (
    DATABASE_URL,
    DB_PATH,
    HEARTBEAT_TIMEOUT,
    MAX_FILE_SIZE_MB,
    MAX_MESSAGE_LENGTH,
    RATE_BURST,
    RATE_LIMIT_PER_SEC,
)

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
                elif fetch == "lastrowid":
                    res = cur.lastrowid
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
    _ensure_column("messages", "deleted", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column("messages", "deleted_by", "TEXT NOT NULL DEFAULT ''")
    _ensure_column("messages", "deleted_at", int_type)
    _run_query("CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id)")

    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS rooms_meta (
            name TEXT PRIMARY KEY,
            topic TEXT NOT NULL DEFAULT '',
            locked INTEGER NOT NULL DEFAULT 0,
            read_only INTEGER NOT NULL DEFAULT 0,
            max_users INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL DEFAULT 'system',
            created_at {int_type} NOT NULL DEFAULT 0
        )
        """
    )
    _run_query(
        """
        INSERT INTO rooms_meta (name, topic, locked, read_only, max_users, created_by, created_at)
        VALUES (?, '', 0, 0, 0, 'system', ?)
        ON CONFLICT(name) DO NOTHING
        """,
        ("general", int(time.time())),
    )

    pk_type = "BIGSERIAL PRIMARY KEY" if _use_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS reports (
            id {pk_type},
            ts {int_type} NOT NULL,
            message_id {int_type} NOT NULL,
            reported_nick TEXT NOT NULL,
            message_text_snapshot TEXT NOT NULL,
            reporter TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            resolved_by TEXT NOT NULL DEFAULT '',
            resolved_at {int_type}
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS word_filter (
            word TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            added_by TEXT NOT NULL,
            ts {int_type} NOT NULL
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS announcements (
            id {pk_type},
            ts {int_type} NOT NULL,
            room TEXT NOT NULL,
            text TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 1,
            by_actor TEXT NOT NULL
        )
        """
    )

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
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            updated_at {int_type} NOT NULL
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS files (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            size {int_type} NOT NULL,
            uploader TEXT NOT NULL,
            room TEXT NOT NULL,
            ts {int_type} NOT NULL,
            path TEXT NOT NULL
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS users (
            id {pk_type},
            username TEXT NOT NULL,
            username_lower TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            full_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            about TEXT NOT NULL DEFAULT 'Hey there! I am using NetChat',
            avatar_color INTEGER NOT NULL DEFAULT 0,
            avatar_data TEXT,
            created_at {int_type} NOT NULL,
            last_seen_at {int_type} NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            role TEXT NOT NULL DEFAULT 'user',
            invite_code TEXT NOT NULL UNIQUE
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id {int_type} PRIMARY KEY,
            last_seen_visibility TEXT NOT NULL DEFAULT 'everyone',
            read_receipts INTEGER NOT NULL DEFAULT 1,
            discoverable INTEGER NOT NULL DEFAULT 1,
            who_can_message TEXT NOT NULL DEFAULT 'everyone'
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS sessions (
            id {pk_type},
            user_id {int_type} NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            created_at {int_type} NOT NULL,
            expires_at {int_type} NOT NULL,
            last_used_at {int_type} NOT NULL,
            device_label TEXT NOT NULL DEFAULT 'Unknown',
            ip TEXT NOT NULL DEFAULT ''
        )
        """
    )
    _run_query("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id)")
    _run_query("CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions (token_hash)")
    invalidate_settings_cache()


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


def save_message(ts: int, room: str, sender: str, text: str) -> int:
    """Persist one room chat message verbatim (UTF-8) and return its id."""
    if _use_postgres():
        row = _run_query(
            "INSERT INTO messages (ts, room, sender, text) VALUES (?, ?, ?, ?) RETURNING id",
            (ts, room, sender, text),
            fetch="one",
        )
        return int(row["id"])
    row_id = _run_query(
        "INSERT INTO messages (ts, room, sender, text) VALUES (?, ?, ?, ?)",
        (ts, room, sender, text),
        fetch="lastrowid",
    )
    return int(row_id or 0)


def get_history(room: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to `limit` most recent non-deleted messages for `room`, oldest first."""
    rows = _run_query(
        """
        SELECT id, ts, room, sender, text
        FROM messages
        WHERE room = ? AND deleted = 0
        ORDER BY id DESC
        LIMIT ?
        """,
        (room, limit),
        fetch="all",
    )
    return list(reversed(rows))


def get_room_meta(name: str) -> dict[str, Any] | None:
    """Return metadata for a room or None if not registered."""
    row = _run_query(
        "SELECT name, topic, locked, read_only, max_users, created_by, created_at FROM rooms_meta WHERE name = ?",
        (name,),
        fetch="one",
    )
    if row is None:
        return None
    row["locked"] = bool(row["locked"])
    row["read_only"] = bool(row["read_only"])
    return row


def ensure_room_meta(name: str, created_by: str = "system") -> dict[str, Any]:
    """Create a default rooms_meta row if missing and return it."""
    _run_query(
        """
        INSERT INTO rooms_meta (name, topic, locked, read_only, max_users, created_by, created_at)
        VALUES (?, '', 0, 0, 0, ?, ?)
        ON CONFLICT(name) DO NOTHING
        """,
        (name, created_by, int(time.time())),
    )
    return get_room_meta(name) or {
        "name": name,
        "topic": "",
        "locked": False,
        "read_only": False,
        "max_users": 0,
    }


def update_room_meta(
    name: str,
    *,
    topic: str | None = None,
    locked: bool | None = None,
    read_only: bool | None = None,
    max_users: int | None = None,
) -> dict[str, Any] | None:
    """Update room metadata fields and return the updated record."""
    cur = get_room_meta(name)
    if cur is None:
        return None
    new_topic = cur["topic"] if topic is None else topic[:200]
    new_locked = int(cur["locked"] if locked is None else locked)
    new_ro = int(cur["read_only"] if read_only is None else read_only)
    new_max = cur["max_users"] if max_users is None else max(0, max_users)
    _run_query(
        """
        UPDATE rooms_meta
        SET topic = ?, locked = ?, read_only = ?, max_users = ?
        WHERE name = ?
        """,
        (new_topic, new_locked, new_ro, new_max, name),
    )
    return get_room_meta(name)


def delete_room_meta(name: str) -> bool:
    """Delete a room's metadata row."""
    cnt = _run_query("DELETE FROM rooms_meta WHERE name = ?", (name,), fetch="rowcount")
    return bool(cnt and cnt > 0)


def list_rooms_meta() -> list[dict[str, Any]]:
    """Return all rooms_meta rows with stored message counts."""
    rows = _run_query(
        """
        SELECT r.name, r.topic, r.locked, r.read_only, r.max_users, r.created_by, r.created_at,
               (SELECT COUNT(*) FROM messages m WHERE m.room = r.name AND m.deleted = 0) AS message_count
        FROM rooms_meta r
        ORDER BY r.name ASC
        """,
        fetch="all",
    )
    for r in rows:
        r["locked"] = bool(r["locked"])
        r["read_only"] = bool(r["read_only"])
    return rows


def clear_room_messages(room: str) -> int:
    """Delete stored message history for a specific room."""
    cnt = _run_query("DELETE FROM messages WHERE room = ?", (room,), fetch="rowcount")
    return int(cnt or 0)


def soft_delete_message(msg_id: int, deleted_by: str) -> dict[str, Any] | None:
    """Soft-delete a message by id and return {id, room} if found."""
    row = _run_query("SELECT id, room FROM messages WHERE id = ?", (msg_id,), fetch="one")
    if row is None:
        return None
    _run_query(
        "UPDATE messages SET deleted = 1, deleted_by = ?, deleted_at = ? WHERE id = ?",
        (deleted_by, int(time.time()), msg_id),
    )
    return row


def list_messages(
    room: str = "",
    sender: str = "",
    q: str = "",
    date_from: int | None = None,
    date_to: int | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """Return paginated messages with parameterized search filters."""
    page = max(1, page)
    page_size = max(1, min(100, page_size))
    clauses = ["1=1"]
    params: list[Any] = []

    if room.strip():
        clauses.append("room = ?")
        params.append(room.strip())
    if sender.strip():
        clauses.append("LOWER(sender) LIKE LOWER(?)")
        params.append(f"%{sender.strip()}%")
    if q.strip():
        clauses.append("LOWER(text) LIKE LOWER(?)")
        params.append(f"%{q.strip()}%")
    if date_from is not None:
        clauses.append("ts >= ?")
        params.append(date_from)
    if date_to is not None:
        clauses.append("ts <= ?")
        params.append(date_to)

    where_sql = " AND ".join(clauses)
    cnt_row = _run_query(f"SELECT COUNT(*) AS cnt FROM messages WHERE {where_sql}", tuple(params), fetch="one")
    total = int(cnt_row["cnt"]) if cnt_row else 0
    offset = (page - 1) * page_size
    items = _run_query(
        f"""
        SELECT id, ts, room, sender, text, deleted, deleted_by, deleted_at
        FROM messages
        WHERE {where_sql}
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        tuple(params + [page_size, offset]),
        fetch="all",
    )
    for it in items:
        it["deleted"] = bool(it["deleted"])
    return {"items": items, "total": total, "page": page, "page_size": page_size}


# --- Runtime settings (Phase 13 Part E) ---

_SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "rate_limit_per_sec": {"type": "int", "min": 1, "max": 50, "default": RATE_LIMIT_PER_SEC},
    "rate_burst": {"type": "int", "min": 1, "max": 100, "default": RATE_BURST},
    "max_message_length": {"type": "int", "min": 50, "max": 2000, "default": MAX_MESSAGE_LENGTH},
    "max_file_size_mb": {"type": "int", "min": 1, "max": 50, "default": MAX_FILE_SIZE_MB},
    "maintenance_mode": {"type": "bool", "default": False},
    "global_read_only": {"type": "bool", "default": False},
    "require_encryption": {"type": "bool", "default": False},
    "welcome_message": {"type": "str", "max": 200, "default": ""},
    "heartbeat_timeout": {"type": "int", "min": 10, "max": 120, "default": HEARTBEAT_TIMEOUT},
}

_settings_lock = threading.Lock()
_settings_cache: dict[str, Any] | None = None


def invalidate_settings_cache() -> None:
    """Clear the in-memory settings cache so the next read reloads from DB."""
    global _settings_cache
    with _settings_lock:
        _settings_cache = None


def _parse_setting_value(key: str, raw: Any) -> Any:
    """Validate and coerce a setting value against _SETTINGS_SCHEMA."""
    spec = _SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"Unknown setting key: {key}")
    kind = spec["type"]
    if kind == "int":
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be an integer")
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        if val < spec["min"] or val > spec["max"]:
            raise ValueError(f"{key} must be between {spec['min']} and {spec['max']}")
        return val
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
        raise ValueError(f"{key} must be a boolean")
    if kind == "str":
        val_str = str(raw if raw is not None else "")
        if len(val_str) > spec["max"]:
            raise ValueError(f"{key} must be at most {spec['max']} characters")
        return val_str
    raise ValueError(f"Unsupported setting type for {key}")


def _serialize_setting_value(key: str, val: Any) -> str:
    spec = _SETTINGS_SCHEMA[key]
    if spec["type"] == "bool":
        return "true" if val else "false"
    return str(val)


def reload_settings_cache() -> dict[str, Any]:
    """Load settings from DB merged with config defaults into the in-memory cache."""
    global _settings_cache
    merged = {k: spec["default"] for k, spec in _SETTINGS_SCHEMA.items()}
    try:
        rows = _run_query("SELECT key, value FROM settings", fetch="all")
    except Exception:
        rows = []
    for row in rows:
        k = row["key"]
        if k in _SETTINGS_SCHEMA:
            try:
                merged[k] = _parse_setting_value(k, row["value"])
            except ValueError:
                pass
    with _settings_lock:
        _settings_cache = dict(merged)
    return dict(merged)


def get_runtime_settings() -> dict[str, Any]:
    """Return a copy of the cached runtime settings (reloading if needed)."""
    with _settings_lock:
        if _settings_cache is not None:
            return dict(_settings_cache)
    return reload_settings_cache()


def get_setting(key: str) -> Any:
    """Return a single runtime setting value from cache."""
    return get_runtime_settings()[key]


def update_settings(
    updates: dict[str, Any], updated_by: str
) -> tuple[dict[str, Any], dict[str, tuple[Any, Any]]]:
    """Validate, persist, and cache updated settings; return (new_settings, changes)."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("Settings payload must be a non-empty object")
    current = get_runtime_settings()
    validated: dict[str, Any] = {}
    for k, v in updates.items():
        if k not in _SETTINGS_SCHEMA:
            raise ValueError(f"Unknown or non-editable setting: {k}")
        validated[k] = _parse_setting_value(k, v)

    now = int(time.time())
    changes: dict[str, tuple[Any, Any]] = {}
    for k, new_val in validated.items():
        old_val = current[k]
        if old_val != new_val:
            changes[k] = (old_val, new_val)
            _run_query(
                """
                INSERT INTO settings (key, value, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                """,
                (k, _serialize_setting_value(k, new_val), updated_by, now),
            )
            current[k] = new_val

    with _settings_lock:
        _settings_cache = dict(current)
    return dict(current), changes


# --- File manager persistence (Phase 13 Part E) ---


def record_file(
    file_id: str, name: str, size: int, uploader: str, room: str, path: str
) -> dict[str, Any]:
    """Persist metadata for a completed file upload."""
    now = int(time.time())
    _run_query(
        """
        INSERT INTO files (id, name, size, uploader, room, ts, path)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = EXCLUDED.name,
            size = EXCLUDED.size,
            uploader = EXCLUDED.uploader,
            room = EXCLUDED.room,
            ts = EXCLUDED.ts,
            path = EXCLUDED.path
        """,
        (file_id, name, size, uploader, room, now, path),
    )
    return {
        "id": file_id,
        "name": name,
        "size": size,
        "uploader": uploader,
        "room": room,
        "ts": now,
        "path": path,
    }


def list_files() -> list[dict[str, Any]]:
    """Return uploaded files newest first."""
    return _run_query(
        "SELECT id, name, size, uploader, room, ts, path FROM files ORDER BY ts DESC",
        fetch="all",
    )


def get_file_record(file_id: str) -> dict[str, Any] | None:
    """Return a single file record by transfer id."""
    return _run_query(
        "SELECT id, name, size, uploader, room, ts, path FROM files WHERE id = ?",
        (file_id,),
        fetch="one",
    )


def delete_file_record(file_id: str) -> dict[str, Any] | None:
    """Delete a file record by id and return the deleted row."""
    row = get_file_record(file_id)
    if row is None:
        return None
    _run_query("DELETE FROM files WHERE id = ?", (file_id,))
    return row


def clear_all_messages() -> int:
    """Delete all stored chat messages (Danger Zone action)."""
    cnt = _run_query("DELETE FROM messages", fetch="rowcount")
    return int(cnt or 0)


def get_db_overview_stats(now_ts: int | None = None) -> dict[str, Any]:
    """Return 24h message metrics, top rooms, open reports, active bans/mutes, and DB mode."""
    now = int(now_ts if now_ts is not None else time.time())
    since_24h = now - 86400

    msg_rows = _run_query(
        "SELECT ts, room FROM messages WHERE deleted = 0 AND ts >= ?",
        (since_24h,),
        fetch="all",
    )
    current_hour_start = (now // 3600) * 3600
    hour_starts = [current_hour_start - (23 - i) * 3600 for i in range(24)]
    hour_counts: dict[int, int] = {h: 0 for h in hour_starts}
    room_counts: dict[str, int] = {}

    for r in msg_rows:
        ts_val = int(r["ts"])
        bucket = (ts_val // 3600) * 3600
        if bucket in hour_counts:
            hour_counts[bucket] += 1
        rm = r["room"]
        room_counts[rm] = room_counts.get(rm, 0) + 1

    messages_per_hour = [
        {
            "hour_ts": h,
            "label": datetime.fromtimestamp(h, tz=timezone.utc).strftime("%H:00"),
            "count": hour_counts[h],
        }
        for h in hour_starts
    ]
    top_rooms = [
        {"room": rm, "messages": cnt}
        for rm, cnt in sorted(room_counts.items(), key=lambda item: (-item[1], item[0]))[:5]
    ]

    rep_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM reports WHERE status = 'open'", fetch="one"
    )
    ban_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM bans WHERE expires_at IS NULL OR expires_at > ?",
        (now,),
        fetch="one",
    )
    mute_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM mutes WHERE until_ts > ?",
        (now,),
        fetch="one",
    )

    return {
        "messages_24h": len(msg_rows),
        "messages_per_hour": messages_per_hour,
        "top_rooms": top_rooms,
        "open_reports": int(rep_row["cnt"]) if rep_row else 0,
        "active_bans": int(ban_row["cnt"]) if ban_row else 0,
        "active_mutes": int(mute_row["cnt"]) if mute_row else 0,
        "deployment_mode": "Postgres" if _use_postgres() else "SQLite",
    }


# --- User accounts, passwords, sessions & privacy settings (Phase 14A) ---

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_.]{2,19}$")
_RESERVED_USERNAMES = {
    "admin",
    "administrator",
    "root",
    "system",
    "support",
    "netchat",
    "moderator",
    "null",
}
_COMMON_PASSWORDS = {
    "12345678",
    "123456789",
    "1234567890",
    "password",
    "password123",
    "qwerty123",
    "letmein1",
    "admin123",
    "welcome1",
    "iloveyou",
    "abc12345",
    "monkey123",
}
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_ph = _Argon2Hasher() if _Argon2Hasher is not None else None


def hash_password(password: str) -> str:
    """Hash a password with argon2-cffi (or salted hashlib.scrypt fallback)."""
    if _ph is not None:
        return _ph.hash(password)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against an argon2 or scrypt hash."""
    if not password_hash:
        return False
    if password_hash.startswith("scrypt$"):
        try:
            _, salt_hex, dk_hex = password_hash.split("$", 2)
            dk = hashlib.scrypt(
                password.encode("utf-8"),
                salt=bytes.fromhex(salt_hex),
                n=16384,
                r=8,
                p=1,
                dklen=32,
            )
            return hmac.compare_digest(dk.hex(), dk_hex)
        except Exception:
            return False
    if _ph is not None:
        try:
            return bool(_ph.verify(password_hash, password))
        except (_Argon2Mismatch, Exception):
            return False
    return False


_DUMMY_HASH = hash_password("netchat-dummy-timing-check-99")


def clean_unicode_name(raw: str) -> str:
    """Strip control and zero-width characters while preserving Bangla/Unicode letters."""
    s = _ZERO_WIDTH_RE.sub("", str(raw or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")
    return " ".join(s.split()).strip()


def validate_username(raw: str) -> str:
    """Validate and return normalized username (3-20 chars, lowercase/digits/._)."""
    u = str(raw or "").strip()
    lower = u.lower()
    if not _USERNAME_RE.match(lower) or ".." in lower:
        raise ValueError(
            "Username must be 3-20 chars, start with a letter, use only letters, digits, _ or ., and have no '..'."
        )
    if lower in _RESERVED_USERNAMES:
        raise ValueError("This username is reserved.")
    return u


def validate_password(password: str, username: str = "") -> str:
    """Enforce password length (8-72), not equal to username, and not common."""
    pw = str(password or "")
    if len(pw) < 8 or len(pw) > 72:
        raise ValueError("Password must be between 8 and 72 characters.")
    if username and pw.lower() == username.strip().lower():
        raise ValueError("Password cannot be the same as your username.")
    if pw.lower() in _COMMON_PASSWORDS:
        raise ValueError("Password is too common. Please choose a stronger password.")
    return pw


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    """Return user dict without password_hash."""
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "full_name": row["full_name"],
        "about": row["about"],
        "avatar_color": int(row["avatar_color"]),
        "avatar_data": row["avatar_data"],
        "created_at": int(row["created_at"]),
        "last_seen_at": int(row["last_seen_at"]),
        "is_active": bool(row["is_active"]),
        "role": row["role"],
        "invite_code": row["invite_code"],
    }


def _gen_invite_code() -> str:
    return secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10]


def is_username_available(username: str) -> bool:
    """Return True if username is valid and not yet taken."""
    try:
        u = validate_username(username)
    except ValueError:
        return False
    row = _run_query(
        "SELECT id FROM users WHERE username_lower = ?",
        (u.lower(),),
        fetch="one",
    )
    return row is None


def create_user(
    username: str,
    full_name: str,
    display_name: str,
    password: str,
    role: str = "user",
) -> dict[str, Any]:
    """Validate and insert a new user + default user_settings."""
    u = validate_username(username)
    u_lower = u.lower()
    clean_full = clean_unicode_name(full_name)
    if len(clean_full) < 2 or len(clean_full) > 60:
        raise ValueError("Full name must be 2 to 60 characters.")
    clean_disp = clean_unicode_name(display_name or clean_full)
    if len(clean_disp) < 1 or len(clean_disp) > 30:
        raise ValueError("Display name must be 1 to 30 characters.")
    pw = validate_password(password, u)

    existing = _run_query(
        "SELECT id FROM users WHERE username_lower = ?",
        (u_lower,),
        fetch="one",
    )
    if existing is not None:
        raise ValueError("Username is already taken.")

    pw_hash = hash_password(pw)
    now = int(time.time())
    avatar_color = secrets.randbelow(10)
    invite = _gen_invite_code()

    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO users (
                username, username_lower, display_name, full_name, password_hash,
                about, avatar_color, avatar_data, created_at, last_seen_at,
                is_active, role, invite_code
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            RETURNING id
            """,
            (
                u,
                u_lower,
                clean_disp,
                clean_full,
                pw_hash,
                "Hey there! I am using NetChat",
                avatar_color,
                None,
                now,
                now,
                role,
                invite,
            ),
            fetch="one",
        )
        uid = int(row["id"])
    else:
        uid = int(
            _run_query(
                """
                INSERT INTO users (
                    username, username_lower, display_name, full_name, password_hash,
                    about, avatar_color, avatar_data, created_at, last_seen_at,
                    is_active, role, invite_code
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    u,
                    u_lower,
                    clean_disp,
                    clean_full,
                    pw_hash,
                    "Hey there! I am using NetChat",
                    avatar_color,
                    None,
                    now,
                    now,
                    role,
                    invite,
                ),
                fetch="lastrowid",
            )
            or 0
        )

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message)
        VALUES (?, 'everyone', 1, 1, 'everyone')
        ON CONFLICT(user_id) DO NOTHING
        """,
        (uid,),
    )
    user = get_user_by_id(uid)
    assert user is not None
    return user


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    """Return public user dict by id, or None."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    return _public_user(row) if row else None


def get_user_by_username(username: str) -> dict[str, Any] | None:
    """Return public user dict by case-insensitive username, or None."""
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ?",
        (str(username or "").strip().lower(),),
        fetch="one",
    )
    return _public_user(row) if row else None


def authenticate_user(username: str, password: str) -> tuple[dict[str, Any] | None, str | None]:
    """Verify credentials; returns (user, error_reason). Always runs hash check for timing."""
    u_lower = str(username or "").strip().lower()
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ?",
        (u_lower,),
        fetch="one",
    )
    if row is None:
        verify_password(password, _DUMMY_HASH)
        return None, "Invalid username or password"

    ok = verify_password(password, row["password_hash"])
    if not ok:
        return None, "Invalid username or password"

    if not bool(row["is_active"]):
        return None, "Account is inactive or deleted"

    if is_banned(row["username"]) or is_banned(f"uid:{row['id']}"):
        return None, "This account is banned"

    return _public_user(row), None


def update_user_profile(user_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Update allowed profile fields (display_name, full_name, about, avatar_color, avatar_data)."""
    user = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if user is None:
        raise ValueError("User not found")

    disp = user["display_name"]
    full = user["full_name"]
    about = user["about"]
    color = int(user["avatar_color"])
    av_data = user["avatar_data"]

    if "display_name" in updates and updates["display_name"] is not None:
        disp = clean_unicode_name(updates["display_name"])
        if len(disp) < 1 or len(disp) > 30:
            raise ValueError("Display name must be 1 to 30 characters.")
    if "full_name" in updates and updates["full_name"] is not None:
        full = clean_unicode_name(updates["full_name"])
        if len(full) < 2 or len(full) > 60:
            raise ValueError("Full name must be 2 to 60 characters.")
    if "about" in updates and updates["about"] is not None:
        about = clean_unicode_name(updates["about"])[:160]
    if "avatar_color" in updates and updates["avatar_color"] is not None:
        try:
            color = int(updates["avatar_color"])
        except (TypeError, ValueError) as exc:
            raise ValueError("avatar_color must be an integer 0..9") from exc
        if color < 0 or color > 9:
            raise ValueError("avatar_color must be between 0 and 9")
    if "avatar_data" in updates:
        raw_av = updates["avatar_data"]
        if raw_av is None or raw_av == "":
            av_data = None
        else:
            s = str(raw_av)
            if not s.startswith("data:image/jpeg;base64,") and not s.startswith("data:image/png;base64,"):
                raise ValueError("Avatar must be a JPEG or PNG data URL.")
            if len(s.encode("utf-8")) > 100 * 1024:
                raise ValueError("Avatar image exceeds 100 KB limit.")
            av_data = s

    _run_query(
        """
        UPDATE users
        SET display_name = ?, full_name = ?, about = ?, avatar_color = ?, avatar_data = ?
        WHERE id = ?
        """,
        (disp, full, about, color, av_data, user_id),
    )
    updated = get_user_by_id(user_id)
    assert updated is not None
    return updated


def change_user_password(
    user_id: int,
    old_password: str,
    new_password: str,
    keep_token_hash: str | None = None,
) -> None:
    """Verify old password, set new password, and revoke other sessions."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        raise ValueError("User not found")
    if not verify_password(old_password, row["password_hash"]):
        raise ValueError("Current password is incorrect.")
    pw = validate_password(new_password, row["username"])
    new_hash = hash_password(pw)
    _run_query("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
    delete_all_sessions(user_id, keep_token_hash=keep_token_hash)


def regenerate_invite_code(user_id: int) -> str:
    """Generate a new unique invite_code for the user."""
    code = _gen_invite_code()
    _run_query("UPDATE users SET invite_code = ? WHERE id = ?", (code, user_id))
    return code


def delete_user_account(user_id: int, password: str, typed_username: str) -> None:
    """Soft-delete and anonymize account after verifying password and typed username."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        raise ValueError("User not found")
    if not verify_password(password, row["password_hash"]):
        raise ValueError("Incorrect password.")
    if str(typed_username or "").strip().lower() != row["username_lower"]:
        raise ValueError("Typed username does not match.")

    anon_lower = f"deleted_{user_id}_{int(time.time())}"
    _run_query(
        """
        UPDATE users
        SET is_active = 0,
            username = ?,
            username_lower = ?,
            display_name = 'Deleted user',
            full_name = 'Deleted user',
            about = '',
            avatar_data = NULL
        WHERE id = ?
        """,
        (anon_lower, anon_lower, user_id),
    )
    delete_all_sessions(user_id)


def get_user_settings(user_id: int) -> dict[str, Any]:
    """Return privacy settings for user_id."""
    row = _run_query("SELECT * FROM user_settings WHERE user_id = ?", (user_id,), fetch="one")
    if row is None:
        return {
            "last_seen_visibility": "everyone",
            "read_receipts": True,
            "discoverable": True,
            "who_can_message": "everyone",
        }
    return {
        "last_seen_visibility": row["last_seen_visibility"],
        "read_receipts": bool(row["read_receipts"]),
        "discoverable": bool(row["discoverable"]),
        "who_can_message": row["who_can_message"],
    }


def update_user_settings(user_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist privacy settings."""
    cur = get_user_settings(user_id)
    lsv = str(updates.get("last_seen_visibility", cur["last_seen_visibility"]))
    if lsv not in {"everyone", "contacts", "nobody"}:
        raise ValueError("Invalid last_seen_visibility")
    wcm = str(updates.get("who_can_message", cur["who_can_message"]))
    if wcm not in {"everyone", "contacts"}:
        raise ValueError("Invalid who_can_message")
    rr = 1 if bool(updates.get("read_receipts", cur["read_receipts"])) else 0
    disc = 1 if bool(updates.get("discoverable", cur["discoverable"])) else 0

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            last_seen_visibility = EXCLUDED.last_seen_visibility,
            read_receipts = EXCLUDED.read_receipts,
            discoverable = EXCLUDED.discoverable,
            who_can_message = EXCLUDED.who_can_message
        """,
        (user_id, lsv, rr, disc, wcm),
    )
    return get_user_settings(user_id)


def hash_session_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a session token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_session(user_id: int, device_label: str = "Browser", ip: str = "") -> tuple[str, dict[str, Any]]:
    """Create a 30-day session, storing only sha256(token)."""
    raw_token = secrets.token_urlsafe(32)
    t_hash = hash_session_token(raw_token)
    now = int(time.time())
    expires_at = now + 30 * 86400
    clean_dev = clean_unicode_name(device_label)[:40] or "Unknown"
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO sessions (user_id, token_hash, created_at, expires_at, last_used_at, device_label, ip)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (user_id, t_hash, now, expires_at, now, clean_dev, ip[:64]),
            fetch="one",
        )
        sid = int(row["id"])
    else:
        sid = int(
            _run_query(
                """
                INSERT INTO sessions (user_id, token_hash, created_at, expires_at, last_used_at, device_label, ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, t_hash, now, expires_at, now, clean_dev, ip[:64]),
                fetch="lastrowid",
            )
            or 0
        )
    return raw_token, {
        "id": sid,
        "user_id": user_id,
        "created_at": now,
        "expires_at": expires_at,
        "last_used_at": now,
        "device_label": clean_dev,
        "ip": ip[:64],
    }


def get_session_by_token(raw_token: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Validate token, check expiry, active user & ban; return (session, user) or None."""
    if not raw_token:
        return None
    t_hash = hash_session_token(raw_token)
    row = _run_query("SELECT * FROM sessions WHERE token_hash = ?", (t_hash,), fetch="one")
    if row is None:
        return None
    now = int(time.time())
    if int(row["expires_at"]) <= now:
        _run_query("DELETE FROM sessions WHERE id = ?", (row["id"],))
        return None
    u_row = _run_query("SELECT * FROM users WHERE id = ?", (row["user_id"],), fetch="one")
    if u_row is None or not bool(u_row["is_active"]):
        return None
    if is_banned(u_row["username"]) or is_banned(f"uid:{u_row['id']}"):
        return None
    _run_query("UPDATE sessions SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    _run_query("UPDATE users SET last_seen_at = ? WHERE id = ?", (now, u_row["id"]))
    return dict(row), _public_user(u_row)


def list_user_sessions(user_id: int, current_token_hash: str | None = None) -> list[dict[str, Any]]:
    """Return active sessions for user_id."""
    now = int(time.time())
    rows = _run_query(
        """
        SELECT id, created_at, expires_at, last_used_at, device_label, ip, token_hash
        FROM sessions
        WHERE user_id = ? AND expires_at > ?
        ORDER BY last_used_at DESC
        """,
        (user_id, now),
        fetch="all",
    )
    out = []
    for r in rows:
        out.append(
            {
                "id": int(r["id"]),
                "created_at": int(r["created_at"]),
                "expires_at": int(r["expires_at"]),
                "last_used_at": int(r["last_used_at"]),
                "device_label": r["device_label"],
                "ip": r["ip"],
                "current": bool(current_token_hash and r["token_hash"] == current_token_hash),
            }
        )
    return out


def delete_session(user_id: int, session_id: int) -> bool:
    """Delete a specific session owned by user_id."""
    cnt = _run_query(
        "DELETE FROM sessions WHERE id = ? AND user_id = ?",
        (session_id, user_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def delete_session_by_token(raw_token: str) -> None:
    """Delete session matching raw_token."""
    if not raw_token:
        return
    _run_query("DELETE FROM sessions WHERE token_hash = ?", (hash_session_token(raw_token),))


def delete_all_sessions(user_id: int, keep_token_hash: str | None = None) -> None:
    """Delete all sessions for user_id, optionally keeping one session."""
    if keep_token_hash:
        _run_query(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user_id, keep_token_hash),
        )
    else:
        _run_query("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def touch_user_last_seen(user_id: int) -> None:
    """Update last_seen_at for user_id."""
    _run_query("UPDATE users SET last_seen_at = ? WHERE id = ?", (int(time.time()), user_id))


def create_report(message_id: int, reporter: str, reason: str) -> dict[str, Any]:
    """Create a message report enforcing duplicate and 5/hour rate limits."""
    msg = _run_query(
        "SELECT id, sender, text FROM messages WHERE id = ?",
        (message_id,),
        fetch="one",
    )
    if msg is None:
        raise ValueError("Reported message not found.")

    dup = _run_query(
        "SELECT 1 FROM reports WHERE message_id = ? AND reporter = ?",
        (message_id, reporter),
        fetch="one",
    )
    if dup is not None:
        raise ValueError("You have already reported this message.")

    hour_ago = int(time.time()) - 3600
    cnt_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM reports WHERE reporter = ? AND ts >= ?",
        (reporter, hour_ago),
        fetch="one",
    )
    if cnt_row and int(cnt_row["cnt"]) >= 5:
        raise ValueError("Report limit reached (max 5 reports per hour).")

    now = int(time.time())
    clean_reason = (reason or "other").strip()[:200]
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO reports (ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status)
            VALUES (?, ?, ?, ?, ?, ?, 'open')
            RETURNING id
            """,
            (now, message_id, msg["sender"], msg["text"][:500], reporter, clean_reason),
            fetch="one",
        )
        rid = int(row["id"])
    else:
        rid = int(
            _run_query(
                """
                INSERT INTO reports (ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status)
                VALUES (?, ?, ?, ?, ?, ?, 'open')
                """,
                (now, message_id, msg["sender"], msg["text"][:500], reporter, clean_reason),
                fetch="lastrowid",
            )
            or 0
        )
    return {
        "id": rid,
        "ts": now,
        "message_id": message_id,
        "reported_nick": msg["sender"],
        "message_text_snapshot": msg["text"][:500],
        "reporter": reporter,
        "reason": clean_reason,
        "status": "open",
    }


def list_reports(status: str = "") -> list[dict[str, Any]]:
    """Return reports filtered optionally by status ('open', 'resolved', 'dismissed')."""
    if status.strip():
        return _run_query(
            """
            SELECT id, ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, resolved_by, resolved_at
            FROM reports
            WHERE status = ?
            ORDER BY id DESC
            """,
            (status.strip(),),
            fetch="all",
        )
    return _run_query(
        """
        SELECT id, ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, resolved_by, resolved_at
        FROM reports
        ORDER BY id DESC
        """,
        fetch="all",
    )


def update_report_status(report_id: int, status: str, resolved_by: str) -> dict[str, Any] | None:
    """Resolve or dismiss a report and return its record."""
    row = _run_query(
        "SELECT id, message_id, reported_nick, status FROM reports WHERE id = ?",
        (report_id,),
        fetch="one",
    )
    if row is None:
        return None
    _run_query(
        "UPDATE reports SET status = ?, resolved_by = ?, resolved_at = ? WHERE id = ?",
        (status, resolved_by, int(time.time()), report_id),
    )
    row["status"] = status
    return row


def list_word_filter() -> list[dict[str, Any]]:
    """Return all word filter rules."""
    return _run_query(
        "SELECT word, action, added_by, ts FROM word_filter ORDER BY word ASC",
        fetch="all",
    )


def add_word_filter(word: str, action: str, added_by: str) -> None:
    """Add or update a filtered word ('block' or 'mask')."""
    clean = word.strip().lower()
    _run_query(
        """
        INSERT INTO word_filter (word, action, added_by, ts)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(word) DO UPDATE SET action = EXCLUDED.action, added_by = EXCLUDED.added_by, ts = EXCLUDED.ts
        """,
        (clean, action, added_by, int(time.time())),
    )


def remove_word_filter(word: str) -> bool:
    """Delete a word from the word filter."""
    cnt = _run_query("DELETE FROM word_filter WHERE word = ?", (word.strip().lower(),), fetch="rowcount")
    return bool(cnt and cnt > 0)


def add_announcement(room: str, text: str, pinned: bool, by_actor: str) -> dict[str, Any]:
    """Save an announcement and return it."""
    now = int(time.time())
    pin_int = 1 if pinned else 0
    if _use_postgres():
        row = _run_query(
            "INSERT INTO announcements (ts, room, text, pinned, by_actor) VALUES (?, ?, ?, ?, ?) RETURNING id",
            (now, room, text, pin_int, by_actor),
            fetch="one",
        )
        aid = int(row["id"])
    else:
        aid = int(
            _run_query(
                "INSERT INTO announcements (ts, room, text, pinned, by_actor) VALUES (?, ?, ?, ?, ?)",
                (now, room, text, pin_int, by_actor),
                fetch="lastrowid",
            )
            or 0
        )
    return {"id": aid, "ts": now, "room": room, "text": text, "pinned": bool(pinned), "by": by_actor}


def list_announcements(room: str | None = None, pinned_only: bool = False) -> list[dict[str, Any]]:
    """List announcements, optionally filtered by room ('all' + room) and pinned."""
    clauses = ["1=1"]
    params: list[Any] = []
    if pinned_only:
        clauses.append("pinned = 1")
    if room is not None:
        clauses.append("(room = 'all' OR room = ?)")
        params.append(room)
    where_sql = " AND ".join(clauses)
    rows = _run_query(
        f"SELECT id, ts, room, text, pinned, by_actor AS by FROM announcements WHERE {where_sql} ORDER BY id DESC",
        tuple(params),
        fetch="all",
    )
    for r in rows:
        r["pinned"] = bool(r["pinned"])
    return rows


def delete_announcement(ann_id: int) -> bool:
    """Remove/unpin an announcement by id."""
    cnt = _run_query("DELETE FROM announcements WHERE id = ?", (ann_id,), fetch="rowcount")
    return bool(cnt and cnt > 0)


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


# --- Runtime settings (Phase 13 Part E) ---

_SETTINGS_SCHEMA: dict[str, dict[str, Any]] = {
    "rate_limit_per_sec": {"type": "int", "min": 1, "max": 50, "default": RATE_LIMIT_PER_SEC},
    "rate_burst": {"type": "int", "min": 1, "max": 100, "default": RATE_BURST},
    "max_message_length": {"type": "int", "min": 50, "max": 2000, "default": MAX_MESSAGE_LENGTH},
    "max_file_size_mb": {"type": "int", "min": 1, "max": 50, "default": MAX_FILE_SIZE_MB},
    "maintenance_mode": {"type": "bool", "default": False},
    "global_read_only": {"type": "bool", "default": False},
    "require_encryption": {"type": "bool", "default": False},
    "welcome_message": {"type": "str", "max": 200, "default": ""},
    "heartbeat_timeout": {"type": "int", "min": 10, "max": 120, "default": HEARTBEAT_TIMEOUT},
}

_settings_lock = threading.Lock()
_settings_cache: dict[str, Any] | None = None


def invalidate_settings_cache() -> None:
    """Clear the in-memory settings cache so the next read reloads from DB."""
    global _settings_cache
    with _settings_lock:
        _settings_cache = None


def _parse_setting_value(key: str, raw: Any) -> Any:
    """Validate and coerce a setting value against _SETTINGS_SCHEMA."""
    spec = _SETTINGS_SCHEMA.get(key)
    if spec is None:
        raise ValueError(f"Unknown setting key: {key}")
    kind = spec["type"]
    if kind == "int":
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be an integer")
        try:
            val = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        if val < spec["min"] or val > spec["max"]:
            raise ValueError(f"{key} must be between {spec['min']} and {spec['max']}")
        return val
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
        raise ValueError(f"{key} must be a boolean")
    if kind == "str":
        val_str = str(raw if raw is not None else "")
        if len(val_str) > spec["max"]:
            raise ValueError(f"{key} must be at most {spec['max']} characters")
        return val_str
    raise ValueError(f"Unsupported setting type for {key}")


def _serialize_setting_value(key: str, val: Any) -> str:
    spec = _SETTINGS_SCHEMA[key]
    if spec["type"] == "bool":
        return "true" if val else "false"
    return str(val)


def reload_settings_cache() -> dict[str, Any]:
    """Load settings from DB merged with config defaults into the in-memory cache."""
    global _settings_cache
    merged = {k: spec["default"] for k, spec in _SETTINGS_SCHEMA.items()}
    try:
        rows = _run_query("SELECT key, value FROM settings", fetch="all")
    except Exception:
        rows = []
    for row in rows:
        k = row["key"]
        if k in _SETTINGS_SCHEMA:
            try:
                merged[k] = _parse_setting_value(k, row["value"])
            except ValueError:
                pass
    with _settings_lock:
        _settings_cache = dict(merged)
    return dict(merged)


def get_runtime_settings() -> dict[str, Any]:
    """Return a copy of the cached runtime settings (reloading if needed)."""
    with _settings_lock:
        if _settings_cache is not None:
            return dict(_settings_cache)
    return reload_settings_cache()


def get_setting(key: str) -> Any:
    """Return a single runtime setting value from cache."""
    return get_runtime_settings()[key]


def update_settings(
    updates: dict[str, Any], updated_by: str
) -> tuple[dict[str, Any], dict[str, tuple[Any, Any]]]:
    """Validate, persist, and cache updated settings; return (new_settings, changes)."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("Settings payload must be a non-empty object")
    current = get_runtime_settings()
    validated: dict[str, Any] = {}
    for k, v in updates.items():
        if k not in _SETTINGS_SCHEMA:
            raise ValueError(f"Unknown or non-editable setting: {k}")
        validated[k] = _parse_setting_value(k, v)

    now = int(time.time())
    changes: dict[str, tuple[Any, Any]] = {}
    for k, new_val in validated.items():
        old_val = current[k]
        if old_val != new_val:
            changes[k] = (old_val, new_val)
            _run_query(
                """
                INSERT INTO settings (key, value, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                """,
                (k, _serialize_setting_value(k, new_val), updated_by, now),
            )
            current[k] = new_val

    with _settings_lock:
        _settings_cache = dict(current)
    return dict(current), changes


# --- File manager persistence (Phase 13 Part E) ---


def record_file(
    file_id: str, name: str, size: int, uploader: str, room: str, path: str
) -> dict[str, Any]:
    """Persist metadata for a completed file upload."""
    now = int(time.time())
    _run_query(
        """
        INSERT INTO files (id, name, size, uploader, room, ts, path)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = EXCLUDED.name,
            size = EXCLUDED.size,
            uploader = EXCLUDED.uploader,
            room = EXCLUDED.room,
            ts = EXCLUDED.ts,
            path = EXCLUDED.path
        """,
        (file_id, name, size, uploader, room, now, path),
    )
    return {
        "id": file_id,
        "name": name,
        "size": size,
        "uploader": uploader,
        "room": room,
        "ts": now,
        "path": path,
    }


def list_files() -> list[dict[str, Any]]:
    """Return uploaded files newest first."""
    return _run_query(
        "SELECT id, name, size, uploader, room, ts, path FROM files ORDER BY ts DESC",
        fetch="all",
    )


def get_file_record(file_id: str) -> dict[str, Any] | None:
    """Return a single file record by transfer id."""
    return _run_query(
        "SELECT id, name, size, uploader, room, ts, path FROM files WHERE id = ?",
        (file_id,),
        fetch="one",
    )


def delete_file_record(file_id: str) -> dict[str, Any] | None:
    """Delete a file record by id and return the deleted row."""
    row = get_file_record(file_id)
    if row is None:
        return None
    _run_query("DELETE FROM files WHERE id = ?", (file_id,))
    return row


def clear_all_messages() -> int:
    """Delete all stored chat messages (Danger Zone action)."""
    cnt = _run_query("DELETE FROM messages", fetch="rowcount")
    return int(cnt or 0)


def get_db_overview_stats(now_ts: int | None = None) -> dict[str, Any]:
    """Return 24h message metrics, top rooms, open reports, active bans/mutes, and DB mode."""
    now = int(now_ts if now_ts is not None else time.time())
    since_24h = now - 86400

    msg_rows = _run_query(
        "SELECT ts, room FROM messages WHERE deleted = 0 AND ts >= ?",
        (since_24h,),
        fetch="all",
    )
    current_hour_start = (now // 3600) * 3600
    hour_starts = [current_hour_start - (23 - i) * 3600 for i in range(24)]
    hour_counts: dict[int, int] = {h: 0 for h in hour_starts}
    room_counts: dict[str, int] = {}

    for r in msg_rows:
        ts_val = int(r["ts"])
        bucket = (ts_val // 3600) * 3600
        if bucket in hour_counts:
            hour_counts[bucket] += 1
        rm = r["room"]
        room_counts[rm] = room_counts.get(rm, 0) + 1

    messages_per_hour = [
        {
            "hour_ts": h,
            "label": datetime.fromtimestamp(h, tz=timezone.utc).strftime("%H:00"),
            "count": hour_counts[h],
        }
        for h in hour_starts
    ]
    top_rooms = [
        {"room": rm, "messages": cnt}
        for rm, cnt in sorted(room_counts.items(), key=lambda item: (-item[1], item[0]))[:5]
    ]

    rep_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM reports WHERE status = 'open'", fetch="one"
    )
    ban_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM bans WHERE expires_at IS NULL OR expires_at > ?",
        (now,),
        fetch="one",
    )
    mute_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM mutes WHERE until_ts > ?",
        (now,),
        fetch="one",
    )

    return {
        "messages_24h": len(msg_rows),
        "messages_per_hour": messages_per_hour,
        "top_rooms": top_rooms,
        "open_reports": int(rep_row["cnt"]) if rep_row else 0,
        "active_bans": int(ban_row["cnt"]) if ban_row else 0,
        "active_mutes": int(mute_row["cnt"]) if mute_row else 0,
        "deployment_mode": "Postgres" if _use_postgres() else "SQLite",
    }


# --- User accounts, passwords, sessions & privacy settings (Phase 14A) ---

_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_.]{2,19}$")
_RESERVED_USERNAMES = {
    "admin",
    "administrator",
    "root",
    "system",
    "support",
    "netchat",
    "moderator",
    "null",
}
_COMMON_PASSWORDS = {
    "12345678",
    "123456789",
    "1234567890",
    "password",
    "password123",
    "qwerty123",
    "letmein1",
    "admin123",
    "welcome1",
    "iloveyou",
    "abc12345",
    "monkey123",
}
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_ph = _Argon2Hasher() if _Argon2Hasher is not None else None


def hash_password(password: str) -> str:
    """Hash a password with argon2-cffi (or salted hashlib.scrypt fallback)."""
    if _ph is not None:
        return _ph.hash(password)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against an argon2 or scrypt hash."""
    if not password_hash:
        return False
    if password_hash.startswith("scrypt$"):
        try:
            _, salt_hex, dk_hex = password_hash.split("$", 2)
            dk = hashlib.scrypt(
                password.encode("utf-8"),
                salt=bytes.fromhex(salt_hex),
                n=16384,
                r=8,
                p=1,
                dklen=32,
            )
            return hmac.compare_digest(dk.hex(), dk_hex)
        except Exception:
            return False
    if _ph is not None:
        try:
            return bool(_ph.verify(password_hash, password))
        except (_Argon2Mismatch, Exception):
            return False
    return False


_DUMMY_HASH = hash_password("netchat-dummy-timing-check-99")


def clean_unicode_name(raw: str) -> str:
    """Strip control and zero-width characters while preserving Bangla/Unicode letters."""
    s = _ZERO_WIDTH_RE.sub("", str(raw or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")
    return " ".join(s.split()).strip()


def validate_username(raw: str) -> str:
    """Validate and return normalized username (3-20 chars, lowercase/digits/._)."""
    u = str(raw or "").strip()
    lower = u.lower()
    if not _USERNAME_RE.match(lower) or ".." in lower:
        raise ValueError(
            "Username must be 3-20 chars, start with a letter, use only letters, digits, _ or ., and have no '..'."
        )
    if lower in _RESERVED_USERNAMES:
        raise ValueError("This username is reserved.")
    return u


def validate_password(password: str, username: str = "") -> str:
    """Enforce password length (8-72), not equal to username, and not common."""
    pw = str(password or "")
    if len(pw) < 8 or len(pw) > 72:
        raise ValueError("Password must be between 8 and 72 characters.")
    if username and pw.lower() == username.strip().lower():
        raise ValueError("Password cannot be the same as your username.")
    if pw.lower() in _COMMON_PASSWORDS:
        raise ValueError("Password is too common. Please choose a stronger password.")
    return pw


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    """Return user dict without password_hash."""
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "display_name": row["display_name"],
        "full_name": row["full_name"],
        "about": row["about"],
        "avatar_color": int(row["avatar_color"]),
        "avatar_data": row["avatar_data"],
        "created_at": int(row["created_at"]),
        "last_seen_at": int(row["last_seen_at"]),
        "is_active": bool(row["is_active"]),
        "role": row["role"],
        "invite_code": row["invite_code"],
    }


def _gen_invite_code() -> str:
    return secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10]


def is_username_available(username: str) -> bool:
    """Return True if username is valid and not yet taken."""
    try:
        u = validate_username(username)
    except ValueError:
        return False
    row = _run_query(
        "SELECT id FROM users WHERE username_lower = ?",
        (u.lower(),),
        fetch="one",
    )
    return row is None


def create_user(
    username: str,
    full_name: str,
    display_name: str,
    password: str,
    role: str = "user",
) -> dict[str, Any]:
    """Validate and insert a new user + default user_settings."""
    u = validate_username(username)
    u_lower = u.lower()
    clean_full = clean_unicode_name(full_name)
    if len(clean_full) < 2 or len(clean_full) > 60:
        raise ValueError("Full name must be 2 to 60 characters.")
    clean_disp = clean_unicode_name(display_name or clean_full)
    if len(clean_disp) < 1 or len(clean_disp) > 30:
        raise ValueError("Display name must be 1 to 30 characters.")
    pw = validate_password(password, u)

    existing = _run_query(
        "SELECT id FROM users WHERE username_lower = ?",
        (u_lower,),
        fetch="one",
    )
    if existing is not None:
        raise ValueError("Username is already taken.")

    pw_hash = hash_password(pw)
    now = int(time.time())
    avatar_color = secrets.randbelow(10)
    invite = _gen_invite_code()

    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO users (
                username, username_lower, display_name, full_name, password_hash,
                about, avatar_color, avatar_data, created_at, last_seen_at,
                is_active, role, invite_code
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            RETURNING id
            """,
            (
                u,
                u_lower,
                clean_disp,
                clean_full,
                pw_hash,
                "Hey there! I am using NetChat",
                avatar_color,
                None,
                now,
                now,
                role,
                invite,
            ),
            fetch="one",
        )
        uid = int(row["id"])
    else:
        uid = int(
            _run_query(
                """
                INSERT INTO users (
                    username, username_lower, display_name, full_name, password_hash,
                    about, avatar_color, avatar_data, created_at, last_seen_at,
                    is_active, role, invite_code
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    u,
                    u_lower,
                    clean_disp,
                    clean_full,
                    pw_hash,
                    "Hey there! I am using NetChat",
                    avatar_color,
                    None,
                    now,
                    now,
                    role,
                    invite,
                ),
                fetch="lastrowid",
            )
            or 0
        )

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message)
        VALUES (?, 'everyone', 1, 1, 'everyone')
        ON CONFLICT(user_id) DO NOTHING
        """,
        (uid,),
    )
    user = get_user_by_id(uid)
    assert user is not None
    return user


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    """Return public user dict by id, or None."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    return _public_user(row) if row else None


def get_user_by_username(username: str) -> dict[str, Any] | None:
    """Return public user dict by case-insensitive username, or None."""
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ?",
        (str(username or "").strip().lower(),),
        fetch="one",
    )
    return _public_user(row) if row else None


def authenticate_user(username: str, password: str) -> tuple[dict[str, Any] | None, str | None]:
    """Verify credentials; returns (user, error_reason). Always runs hash check for timing."""
    u_lower = str(username or "").strip().lower()
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ?",
        (u_lower,),
        fetch="one",
    )
    if row is None:
        verify_password(password, _DUMMY_HASH)
        return None, "Invalid username or password"

    ok = verify_password(password, row["password_hash"])
    if not ok:
        return None, "Invalid username or password"

    if not bool(row["is_active"]):
        return None, "Account is inactive or deleted"

    if is_banned(row["username"]) or is_banned(f"uid:{row['id']}"):
        return None, "This account is banned"

    return _public_user(row), None


def update_user_profile(user_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Update allowed profile fields (display_name, full_name, about, avatar_color, avatar_data)."""
    user = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if user is None:
        raise ValueError("User not found")

    disp = user["display_name"]
    full = user["full_name"]
    about = user["about"]
    color = int(user["avatar_color"])
    av_data = user["avatar_data"]

    if "display_name" in updates and updates["display_name"] is not None:
        disp = clean_unicode_name(updates["display_name"])
        if len(disp) < 1 or len(disp) > 30:
            raise ValueError("Display name must be 1 to 30 characters.")
    if "full_name" in updates and updates["full_name"] is not None:
        full = clean_unicode_name(updates["full_name"])
        if len(full) < 2 or len(full) > 60:
            raise ValueError("Full name must be 2 to 60 characters.")
    if "about" in updates and updates["about"] is not None:
        about = clean_unicode_name(updates["about"])[:160]
    if "avatar_color" in updates and updates["avatar_color"] is not None:
        try:
            color = int(updates["avatar_color"])
        except (TypeError, ValueError) as exc:
            raise ValueError("avatar_color must be an integer 0..9") from exc
        if color < 0 or color > 9:
            raise ValueError("avatar_color must be between 0 and 9")
    if "avatar_data" in updates:
        raw_av = updates["avatar_data"]
        if raw_av is None or raw_av == "":
            av_data = None
        else:
            s = str(raw_av)
            if not s.startswith("data:image/jpeg;base64,") and not s.startswith("data:image/png;base64,"):
                raise ValueError("Avatar must be a JPEG or PNG data URL.")
            if len(s.encode("utf-8")) > 100 * 1024:
                raise ValueError("Avatar image exceeds 100 KB limit.")
            av_data = s

    _run_query(
        """
        UPDATE users
        SET display_name = ?, full_name = ?, about = ?, avatar_color = ?, avatar_data = ?
        WHERE id = ?
        """,
        (disp, full, about, color, av_data, user_id),
    )
    updated = get_user_by_id(user_id)
    assert updated is not None
    return updated


def change_user_password(
    user_id: int,
    old_password: str,
    new_password: str,
    keep_token_hash: str | None = None,
) -> None:
    """Verify old password, set new password, and revoke other sessions."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        raise ValueError("User not found")
    if not verify_password(old_password, row["password_hash"]):
        raise ValueError("Current password is incorrect.")
    pw = validate_password(new_password, row["username"])
    new_hash = hash_password(pw)
    _run_query("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
    delete_all_sessions(user_id, keep_token_hash=keep_token_hash)


def regenerate_invite_code(user_id: int) -> str:
    """Generate a new unique invite_code for the user."""
    code = _gen_invite_code()
    _run_query("UPDATE users SET invite_code = ? WHERE id = ?", (code, user_id))
    return code


def delete_user_account(user_id: int, password: str, typed_username: str) -> None:
    """Soft-delete and anonymize account after verifying password and typed username."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        raise ValueError("User not found")
    if not verify_password(password, row["password_hash"]):
        raise ValueError("Incorrect password.")
    if str(typed_username or "").strip().lower() != row["username_lower"]:
        raise ValueError("Typed username does not match.")

    anon_lower = f"deleted_{user_id}_{int(time.time())}"
    _run_query(
        """
        UPDATE users
        SET is_active = 0,
            username = ?,
            username_lower = ?,
            display_name = 'Deleted user',
            full_name = 'Deleted user',
            about = '',
            avatar_data = NULL
        WHERE id = ?
        """,
        (anon_lower, anon_lower, user_id),
    )
    delete_all_sessions(user_id)


def get_user_settings(user_id: int) -> dict[str, Any]:
    """Return privacy settings for user_id."""
    row = _run_query("SELECT * FROM user_settings WHERE user_id = ?", (user_id,), fetch="one")
    if row is None:
        return {
            "last_seen_visibility": "everyone",
            "read_receipts": True,
            "discoverable": True,
            "who_can_message": "everyone",
        }
    return {
        "last_seen_visibility": row["last_seen_visibility"],
        "read_receipts": bool(row["read_receipts"]),
        "discoverable": bool(row["discoverable"]),
        "who_can_message": row["who_can_message"],
    }


def update_user_settings(user_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate and persist privacy settings."""
    cur = get_user_settings(user_id)
    lsv = str(updates.get("last_seen_visibility", cur["last_seen_visibility"]))
    if lsv not in {"everyone", "contacts", "nobody"}:
        raise ValueError("Invalid last_seen_visibility")
    wcm = str(updates.get("who_can_message", cur["who_can_message"]))
    if wcm not in {"everyone", "contacts"}:
        raise ValueError("Invalid who_can_message")
    rr = 1 if bool(updates.get("read_receipts", cur["read_receipts"])) else 0
    disc = 1 if bool(updates.get("discoverable", cur["discoverable"])) else 0

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            last_seen_visibility = EXCLUDED.last_seen_visibility,
            read_receipts = EXCLUDED.read_receipts,
            discoverable = EXCLUDED.discoverable,
            who_can_message = EXCLUDED.who_can_message
        """,
        (user_id, lsv, rr, disc, wcm),
    )
    return get_user_settings(user_id)


def hash_session_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a session token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_session(user_id: int, device_label: str = "Browser", ip: str = "") -> tuple[str, dict[str, Any]]:
    """Create a 30-day session, storing only sha256(token)."""
    raw_token = secrets.token_urlsafe(32)
    t_hash = hash_session_token(raw_token)
    now = int(time.time())
    expires_at = now + 30 * 86400
    clean_dev = clean_unicode_name(device_label)[:40] or "Unknown"
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO sessions (user_id, token_hash, created_at, expires_at, last_used_at, device_label, ip)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (user_id, t_hash, now, expires_at, now, clean_dev, ip[:64]),
            fetch="one",
        )
        sid = int(row["id"])
    else:
        sid = int(
            _run_query(
                """
                INSERT INTO sessions (user_id, token_hash, created_at, expires_at, last_used_at, device_label, ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, t_hash, now, expires_at, now, clean_dev, ip[:64]),
                fetch="lastrowid",
            )
            or 0
        )
    return raw_token, {
        "id": sid,
        "user_id": user_id,
        "created_at": now,
        "expires_at": expires_at,
        "last_used_at": now,
        "device_label": clean_dev,
        "ip": ip[:64],
    }


def get_session_by_token(raw_token: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Validate token, check expiry, active user & ban; return (session, user) or None."""
    if not raw_token:
        return None
    t_hash = hash_session_token(raw_token)
    row = _run_query("SELECT * FROM sessions WHERE token_hash = ?", (t_hash,), fetch="one")
    if row is None:
        return None
    now = int(time.time())
    if int(row["expires_at"]) <= now:
        _run_query("DELETE FROM sessions WHERE id = ?", (row["id"],))
        return None
    u_row = _run_query("SELECT * FROM users WHERE id = ?", (row["user_id"],), fetch="one")
    if u_row is None or not bool(u_row["is_active"]):
        return None
    if is_banned(u_row["username"]) or is_banned(f"uid:{u_row['id']}"):
        return None
    _run_query("UPDATE sessions SET last_used_at = ? WHERE id = ?", (now, row["id"]))
    _run_query("UPDATE users SET last_seen_at = ? WHERE id = ?", (now, u_row["id"]))
    return dict(row), _public_user(u_row)


def list_user_sessions(user_id: int, current_token_hash: str | None = None) -> list[dict[str, Any]]:
    """Return active sessions for user_id."""
    now = int(time.time())
    rows = _run_query(
        """
        SELECT id, created_at, expires_at, last_used_at, device_label, ip, token_hash
        FROM sessions
        WHERE user_id = ? AND expires_at > ?
        ORDER BY last_used_at DESC
        """,
        (user_id, now),
        fetch="all",
    )
    out = []
    for r in rows:
        out.append(
            {
                "id": int(r["id"]),
                "created_at": int(r["created_at"]),
                "expires_at": int(r["expires_at"]),
                "last_used_at": int(r["last_used_at"]),
                "device_label": r["device_label"],
                "ip": r["ip"],
                "current": bool(current_token_hash and r["token_hash"] == current_token_hash),
            }
        )
    return out


def delete_session(user_id: int, session_id: int) -> bool:
    """Delete a specific session owned by user_id."""
    cnt = _run_query(
        "DELETE FROM sessions WHERE id = ? AND user_id = ?",
        (session_id, user_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def delete_session_by_token(raw_token: str) -> None:
    """Delete session matching raw_token."""
    if not raw_token:
        return
    _run_query("DELETE FROM sessions WHERE token_hash = ?", (hash_session_token(raw_token),))


def delete_all_sessions(user_id: int, keep_token_hash: str | None = None) -> None:
    """Delete all sessions for user_id, optionally keeping one session."""
    if keep_token_hash:
        _run_query(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user_id, keep_token_hash),
        )
    else:
        _run_query("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def touch_user_last_seen(user_id: int) -> None:
    """Update last_seen_at for user_id."""
    _run_query("UPDATE users SET last_seen_at = ? WHERE id = ?", (int(time.time()), user_id))

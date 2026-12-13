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
            CREATE TABLE IF NOT EXISTS conversations (
                id BIGSERIAL PRIMARY KEY,
                type TEXT NOT NULL,
                dm_key TEXT UNIQUE,
                name TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                avatar_color INTEGER NOT NULL DEFAULT 0,
                created_by BIGINT NOT NULL DEFAULT 0,
                created_at BIGINT NOT NULL,
                invite_code TEXT UNIQUE,
                last_message_id BIGINT
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS conversation_members (
                conversation_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                joined_at BIGINT NOT NULL,
                last_read_message_id BIGINT NOT NULL DEFAULT 0,
                muted_until BIGINT,
                pinned INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (conversation_id, user_id)
            )
            """
        )
        has_conv = _run_query(
            "SELECT 1 FROM information_schema.columns WHERE table_name = 'messages' AND column_name = 'conversation_id'",
            fetch="one",
        )
        has_msg_tbl = _run_query("SELECT to_regclass('public.messages') AS reg", fetch="one")
        if has_msg_tbl and has_msg_tbl.get("reg") and has_conv is None:
            _run_query("DROP TABLE IF EXISTS messages")
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id BIGSERIAL PRIMARY KEY,
                conversation_id BIGINT NOT NULL,
                sender_id BIGINT NOT NULL,
                client_msg_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'text',
                text TEXT NOT NULL,
                reply_to_id BIGINT,
                ts BIGINT NOT NULL,
                edited_at BIGINT,
                deleted_at BIGINT,
                deleted_by TEXT NOT NULL DEFAULT '',
                UNIQUE (sender_id, client_msg_id)
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS message_receipts (
                message_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                delivered_at BIGINT,
                read_at BIGINT,
                PRIMARY KEY (message_id, user_id)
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
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                dm_key TEXT UNIQUE,
                name TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                avatar_color INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                invite_code TEXT UNIQUE,
                last_message_id INTEGER
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS conversation_members (
                conversation_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                joined_at INTEGER NOT NULL,
                last_read_message_id INTEGER NOT NULL DEFAULT 0,
                muted_until INTEGER,
                pinned INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (conversation_id, user_id)
            )
            """
        )
        msg_cols = _run_query("PRAGMA table_info(messages)", fetch="all")
        if msg_cols and not any(c["name"] == "conversation_id" for c in msg_cols):
            _run_query("DROP TABLE IF EXISTS messages")
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                client_msg_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'text',
                text TEXT NOT NULL,
                reply_to_id INTEGER,
                ts INTEGER NOT NULL,
                edited_at INTEGER,
                deleted_at INTEGER,
                deleted_by TEXT NOT NULL DEFAULT '',
                UNIQUE (sender_id, client_msg_id)
            )
            """
        )
        _run_query(
            """
            CREATE TABLE IF NOT EXISTS message_receipts (
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                delivered_at INTEGER,
                read_at INTEGER,
                PRIMARY KEY (message_id, user_id)
            )
            """
        )
    _ensure_column("bans", "reason", "TEXT NOT NULL DEFAULT ''")
    _ensure_column("bans", "expires_at", int_type)
    _ensure_column("bans", "banned_by_role", "TEXT NOT NULL DEFAULT 'admin'")
    _ensure_column("conversations", "announce_only", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column("conversations", "admins_edit_only", "INTEGER NOT NULL DEFAULT 1")
    _run_query("CREATE INDEX IF NOT EXISTS idx_messages_conv_id ON messages (conversation_id, id)")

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
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS message_hidden (
            user_id {int_type} NOT NULL,
            message_id {int_type} NOT NULL,
            PRIMARY KEY (user_id, message_id)
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS message_edits (
            id {pk_type},
            message_id {int_type} NOT NULL,
            old_text TEXT NOT NULL,
            edited_at {int_type} NOT NULL
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS reactions (
            message_id {int_type} NOT NULL,
            user_id {int_type} NOT NULL,
            emoji TEXT NOT NULL,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (message_id, user_id)
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS contacts (
            owner_id {int_type} NOT NULL,
            contact_user_id {int_type} NOT NULL,
            nickname TEXT,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (owner_id, contact_user_id)
        )
        """
    )
    _run_query(
        f"""
        CREATE TABLE IF NOT EXISTS blocks (
            blocker_id {int_type} NOT NULL,
            blocked_id {int_type} NOT NULL,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (blocker_id, blocked_id)
        )
        """
    )
    invalidate_settings_cache()
    ensure_lobby_conversation()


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


def _resolve_conv_id_for_room(room: str) -> int:
    """Map a legacy room name ('general', 'Lobby', etc.) to a conversation_id."""
    clean = (room or "Lobby").strip()
    if clean.lower() in {"general", "lobby"}:
        return ensure_lobby_conversation()["id"]
    row = _run_query(
        "SELECT id FROM conversations WHERE type = 'group' AND LOWER(name) = LOWER(?)",
        (clean,),
        fetch="one",
    )
    if row is not None:
        return int(row["id"])
    now = int(time.time())
    inv = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10]
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
            VALUES ('group', ?, '', 0, 0, ?, ?) RETURNING id
            """,
            (clean, now, inv),
            fetch="one",
        )
        return int(r["id"])
    rid = _run_query(
        """
        INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
        VALUES ('group', ?, '', 0, 0, ?, ?)
        """,
        (clean, now, inv),
        fetch="lastrowid",
    )
    return int(rid or 0)


def save_message(ts: int, room: str, sender: str, text: str) -> int:
    """Persist one message verbatim (UTF-8) in the new messages table and return its id."""
    conv_id = _resolve_conv_id_for_room(room)
    u = get_user_by_username(sender)
    sender_id = int(u["id"]) if u else 0
    cid = f"legacy-{secrets.token_hex(8)}"
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, ts)
            VALUES (?, ?, ?, 'text', ?, ?) RETURNING id
            """,
            (conv_id, sender_id, cid, text, ts),
            fetch="one",
        )
        mid = int(row["id"])
    else:
        row_id = _run_query(
            """
            INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, ts)
            VALUES (?, ?, ?, 'text', ?, ?)
            """,
            (conv_id, sender_id, cid, text, ts),
            fetch="lastrowid",
        )
        mid = int(row_id or 0)
    _run_query("UPDATE conversations SET last_message_id = ? WHERE id = ?", (mid, conv_id))
    return mid


def get_history(room: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to `limit` most recent non-deleted messages for `room`, oldest first."""
    conv_id = _resolve_conv_id_for_room(room)
    rows = _run_query(
        """
        SELECT m.id, m.ts, COALESCE(c.name, 'Lobby') AS room, COALESCE(u.username, 'system') AS sender, m.text
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.conversation_id = ? AND m.deleted_at IS NULL
        ORDER BY m.id DESC
        LIMIT ?
        """,
        (conv_id, limit),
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
    """Return all rooms_meta rows (including groups & Lobby) with stored message counts."""
    groups = _run_query("SELECT name FROM conversations WHERE type = 'group' AND name != ''", fetch="all")
    for g in groups:
        ensure_room_meta(g["name"], "system")
    rows = _run_query(
        """
        SELECT r.name, r.topic, r.locked, r.read_only, r.max_users, r.created_by, r.created_at,
               (SELECT COUNT(*) FROM messages m LEFT JOIN conversations c ON c.id = m.conversation_id
                WHERE LOWER(COALESCE(c.name, '')) = LOWER(r.name) AND m.deleted_at IS NULL) AS message_count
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
    """Delete stored message history for a specific room/conversation."""
    conv_id = _resolve_conv_id_for_room(room)
    cnt = _run_query("DELETE FROM messages WHERE conversation_id = ?", (conv_id,), fetch="rowcount")
    return int(cnt or 0)


def soft_delete_message(msg_id: int, deleted_by: str) -> dict[str, Any] | None:
    """Soft-delete a message by id and return {id, room, conversation_id} if found."""
    row = _run_query(
        """
        SELECT m.id, m.conversation_id, COALESCE(c.name, 'Lobby') AS room
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        WHERE m.id = ?
        """,
        (msg_id,),
        fetch="one",
    )
    if row is None:
        return None
    _run_query(
        "UPDATE messages SET deleted_at = ?, deleted_by = ? WHERE id = ?",
        (int(time.time()), deleted_by, msg_id),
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
        clauses.append("LOWER(COALESCE(c.name, '')) = LOWER(?)")
        params.append(room.strip())
    if sender.strip():
        clauses.append("LOWER(COALESCE(u.username, '')) LIKE LOWER(?)")
        params.append(f"%{sender.strip()}%")
    if q.strip():
        clauses.append("LOWER(m.text) LIKE LOWER(?)")
        params.append(f"%{q.strip()}%")
    if date_from is not None:
        clauses.append("m.ts >= ?")
        params.append(date_from)
    if date_to is not None:
        clauses.append("m.ts <= ?")
        params.append(date_to)

    where_sql = " AND ".join(clauses)
    cnt_row = _run_query(
        f"""
        SELECT COUNT(*) AS cnt
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE {where_sql}
        """,
        tuple(params),
        fetch="one",
    )
    total = int(cnt_row["cnt"]) if cnt_row else 0
    offset = (page - 1) * page_size
    items = _run_query(
        f"""
        SELECT m.id, m.ts, COALESCE(c.name, 'dm') AS room, COALESCE(u.username, 'system') AS sender,
               m.text, (CASE WHEN m.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS deleted,
               m.deleted_by, m.deleted_at
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE {where_sql}
        ORDER BY m.id DESC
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
    "auto_join_lobby": {"type": "bool", "default": True},
    "edit_window_minutes": {"type": "int", "min": 1, "max": 2880, "default": 15},
    "delete_for_everyone_window_minutes": {"type": "int", "min": 1, "max": 2880, "default": 60},
    "max_group_members": {"type": "int", "min": 2, "max": 500, "default": 50},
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
        """
        SELECT m.ts, COALESCE(c.name, 'Lobby') AS room
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        WHERE m.deleted_at IS NULL AND m.ts >= ?
        """,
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
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz"
    return "".join(secrets.choice(alphabet) for _ in range(12))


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
    try:
        if get_setting("auto_join_lobby"):
            lobby = ensure_lobby_conversation()
            add_conversation_member(lobby["id"], uid, role="member")
    except Exception:
        pass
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
            if not s.startswith("data:image/jpeg;base64,"):
                raise ValueError("Avatar must be a JPEG data URL.")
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


# --- Conversations, messages, receipts & presence (Phase 14B) ---


def ensure_lobby_conversation() -> dict[str, Any]:
    """Return the default 'Lobby' group conversation, creating it if missing."""
    row = _run_query(
        "SELECT * FROM conversations WHERE type = 'group' AND LOWER(name) = 'lobby' ORDER BY id ASC LIMIT 1",
        fetch="one",
    )
    if row is not None:
        return dict(row)
    now = int(time.time())
    inv = _gen_invite_code()
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
            VALUES ('group', 'Lobby', 'Public NetChat lobby', 0, 0, ?, ?)
            RETURNING id
            """,
            (now, inv),
            fetch="one",
        )
        cid = int(r["id"])
    else:
        cid = int(
            _run_query(
                """
                INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
                VALUES ('group', 'Lobby', 'Public NetChat lobby', 0, 0, ?, ?)
                """,
                (now, inv),
                fetch="lastrowid",
            )
            or 0
        )
    row = _run_query("SELECT * FROM conversations WHERE id = ?", (cid,), fetch="one")
    return dict(row) if row else {"id": cid, "type": "group", "name": "Lobby"}


def add_conversation_member(conversation_id: int, user_id: int, role: str = "member") -> None:
    """Add user_id to conversation_id idempotently."""
    now = int(time.time())
    _run_query(
        """
        INSERT INTO conversation_members (conversation_id, user_id, role, joined_at, last_read_message_id, pinned, archived)
        VALUES (?, ?, ?, ?, 0, 0, 0)
        ON CONFLICT(conversation_id, user_id) DO NOTHING
        """,
        (conversation_id, user_id, role, now),
    )


def is_conversation_member(conversation_id: int, user_id: int) -> bool:
    """Return True if user_id is a member of conversation_id."""
    row = _run_query(
        "SELECT 1 FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
        fetch="one",
    )
    return row is not None


def get_conversation_for_user(conversation_id: int, user_id: int) -> dict[str, Any] | None:
    """Return conversation dict only if user_id is a member."""
    row = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until, cm.pinned, cm.archived
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE c.id = ? AND cm.user_id = ?
        """,
        (conversation_id, user_id),
        fetch="one",
    )
    if row is None:
        return None
    row["pinned"] = bool(row["pinned"])
    row["archived"] = bool(row["archived"])
    return row


def get_conversation_member_ids(conversation_id: int) -> list[int]:
    """Return all user_ids belonging to conversation_id."""
    rows = _run_query(
        "SELECT user_id FROM conversation_members WHERE conversation_id = ?",
        (conversation_id,),
        fetch="all",
    )
    return [int(r["user_id"]) for r in rows]


def _is_blocked_between(user_a: int, user_b: int) -> bool:
    """Check optional blocks table if present."""
    try:
        row = _run_query(
            """
            SELECT 1 FROM blocks
            WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)
            """,
            (user_a, user_b, user_b, user_a),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def _is_in_contacts(owner_id: int, target_id: int) -> bool:
    """Check optional contacts table if present."""
    try:
        row = _run_query(
            "SELECT 1 FROM contacts WHERE owner_id = ? AND contact_user_id = ?",
            (owner_id, target_id),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def get_or_create_dm(user_id: int, target_user_id: int) -> dict[str, Any]:
    """Return existing DM conversation or create it lazily after privacy/block checks."""
    if user_id == target_user_id:
        raise ValueError("Cannot start a direct message with yourself.")
    target = get_user_by_id(target_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("Cannot message this user.")
    if _is_blocked_between(user_id, target_user_id):
        raise ValueError("Cannot message this user.")
    t_settings = get_user_settings(target_user_id)
    if t_settings["who_can_message"] == "contacts" and not _is_in_contacts(target_user_id, user_id):
        raise ValueError("This user only accepts messages from contacts.")

    dm_key = f"{min(user_id, target_user_id)}:{max(user_id, target_user_id)}"
    existing = _run_query("SELECT * FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one")
    if existing is not None:
        add_conversation_member(int(existing["id"]), user_id)
        add_conversation_member(int(existing["id"]), target_user_id)
        return dict(existing)

    now = int(time.time())
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, dm_key, name, description, avatar_color, created_by, created_at)
            VALUES ('dm', ?, '', '', 0, ?, ?) RETURNING id
            """,
            (dm_key, user_id, now),
            fetch="one",
        )
        cid = int(r["id"])
    else:
        cid = int(
            _run_query(
                """
                INSERT INTO conversations (type, dm_key, name, description, avatar_color, created_by, created_at)
                VALUES ('dm', ?, '', '', 0, ?, ?)
                """,
                (dm_key, user_id, now),
                fetch="lastrowid",
            )
            or 0
        )
    add_conversation_member(cid, user_id)
    add_conversation_member(cid, target_user_id)
    row = _run_query("SELECT * FROM conversations WHERE id = ?", (cid,), fetch="one")
    return dict(row) if row else {"id": cid, "type": "dm", "dm_key": dm_key}


def save_conv_message(
    conversation_id: int,
    sender_id: int,
    client_msg_id: str,
    text: str,
    kind: str = "text",
    reply_to_id: int | None = None,
    ts: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Save message idempotently by (sender_id, client_msg_id). Returns (msg_dict, is_duplicate)."""
    existing = _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.sender_id = ? AND m.client_msg_id = ?
        """,
        (sender_id, client_msg_id),
        fetch="one",
    )
    if existing is not None:
        return dict(existing), True

    if reply_to_id is not None:
        r_check = _run_query(
            "SELECT id FROM messages WHERE id = ? AND conversation_id = ?",
            (reply_to_id, conversation_id),
            fetch="one",
        )
        if r_check is None:
            raise ValueError("Reply target must belong to the same conversation.")

    now = int(ts if ts is not None else time.time())
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, now),
            fetch="one",
        )
        mid = int(r["id"])
    else:
        mid = int(
            _run_query(
                """
                INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, now),
                fetch="lastrowid",
            )
            or 0
        )
    _run_query("UPDATE conversations SET last_message_id = ? WHERE id = ?", (mid, conversation_id))
    row = _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.id = ?
        """,
        (mid,),
        fetch="one",
    )
    return dict(row), False


def mark_message_delivered(message_id: int, user_id: int, ts: int | None = None) -> bool:
    """Record delivered_at for (message_id, user_id) if not already recorded."""
    now = int(ts if ts is not None else time.time())
    existing = _run_query(
        "SELECT delivered_at FROM message_receipts WHERE message_id = ? AND user_id = ?",
        (message_id, user_id),
        fetch="one",
    )
    if existing is not None and existing["delivered_at"] is not None:
        return False
    _run_query(
        """
        INSERT INTO message_receipts (message_id, user_id, delivered_at, read_at)
        VALUES (?, ?, ?, NULL)
        ON CONFLICT(message_id, user_id) DO UPDATE SET
            delivered_at = COALESCE(message_receipts.delivered_at, EXCLUDED.delivered_at)
        """,
        (message_id, user_id, now),
    )
    return True


def mark_messages_read(
    conversation_id: int, user_id: int, up_to_id: int, ts: int | None = None
) -> list[dict[str, Any]]:
    """Mark messages <= up_to_id as read by user_id; return newly read [{id, sender_id}]."""
    now = int(ts if ts is not None else time.time())
    _run_query(
        """
        UPDATE conversation_members
        SET last_read_message_id = CASE WHEN last_read_message_id < ? THEN ? ELSE last_read_message_id END
        WHERE conversation_id = ? AND user_id = ?
        """,
        (up_to_id, up_to_id, conversation_id, user_id),
    )
    unread_rows = _run_query(
        """
        SELECT m.id, m.sender_id
        FROM messages m
        LEFT JOIN message_receipts mr ON mr.message_id = m.id AND mr.user_id = ?
        WHERE m.conversation_id = ? AND m.id <= ? AND m.sender_id != ? AND m.deleted_at IS NULL
              AND (mr.read_at IS NULL)
        ORDER BY m.id ASC
        """,
        (user_id, conversation_id, up_to_id, user_id),
        fetch="all",
    )
    for r in unread_rows:
        _run_query(
            """
            INSERT INTO message_receipts (message_id, user_id, delivered_at, read_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id, user_id) DO UPDATE SET
                delivered_at = COALESCE(message_receipts.delivered_at, EXCLUDED.delivered_at),
                read_at = COALESCE(message_receipts.read_at, EXCLUDED.read_at)
            """,
            (int(r["id"]), user_id, now, now),
        )
    return [{"id": int(r["id"]), "sender_id": int(r["sender_id"])} for r in unread_rows]


def get_message_tick_status(
    message_id: int,
    sender_id: int,
    member_ids: list[int],
    allow_read_ticks: bool = True,
) -> str:
    """Compute 'sent', 'delivered', or 'read' for a message based on member receipts."""
    others = [uid for uid in member_ids if uid != sender_id]
    if not others:
        return "sent"
    rows = _run_query(
        "SELECT user_id, delivered_at, read_at FROM message_receipts WHERE message_id = ?",
        (message_id,),
        fetch="all",
    )
    rec_map = {int(r["user_id"]): r for r in rows}
    all_delivered = all(
        uid in rec_map and rec_map[uid]["delivered_at"] is not None for uid in others
    )
    if not all_delivered:
        return "sent"
    if allow_read_ticks:
        all_read = all(
            uid in rec_map and rec_map[uid]["read_at"] is not None for uid in others
        )
        if all_read:
            return "read"
    return "delivered"


def get_undelivered_messages_for_user(user_id: int, batch_size: int = 200) -> list[dict[str, Any]]:
    """Return undelivered messages for user_id across all their conversations (batch_size)."""
    return _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
        LEFT JOIN message_receipts mr ON mr.message_id = m.id AND mr.user_id = ?
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.sender_id != ? AND m.deleted_at IS NULL AND mr.delivered_at IS NULL
        ORDER BY m.id ASC
        LIMIT ?
        """,
        (user_id, user_id, user_id, batch_size),
        fetch="all",
    )


def can_see_presence(viewer_id: int, target_id: int) -> bool:
    """Mutual privacy check: if viewer hides last seen, viewer cannot see target's either."""
    if viewer_id == target_id:
        return True
    if _is_blocked_between(viewer_id, target_id):
        return False
    v_set = get_user_settings(viewer_id)
    if v_set["last_seen_visibility"] == "nobody":
        return False
    t_set = get_user_settings(target_id)
    if t_set["last_seen_visibility"] == "nobody":
        return False
    if t_set["last_seen_visibility"] == "contacts" and not _is_in_contacts(target_id, viewer_id):
        return False
    return True


def get_shared_conversation_user_ids(user_id: int) -> list[int]:
    """Return distinct user_ids sharing at least one conversation with user_id."""
    rows = _run_query(
        """
        SELECT DISTINCT cm2.user_id
        FROM conversation_members cm1
        JOIN conversation_members cm2 ON cm2.conversation_id = cm1.conversation_id
        WHERE cm1.user_id = ? AND cm2.user_id != ?
        """,
        (user_id, user_id),
        fetch="all",
    )
    return [int(r["user_id"]) for r in rows]


def list_user_conversations(user_id: int, online_user_ids: set[int] | None = None) -> list[dict[str, Any]]:
    """List conversations for user_id ordered pinned first then last_message_id desc."""
    online_set = online_user_ids or set()
    rows = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until, cm.pinned, cm.archived
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE cm.user_id = ?
        ORDER BY cm.pinned DESC, COALESCE(c.last_message_id, 0) DESC, c.id DESC
        """,
        (user_id,),
        fetch="all",
    )
    my_settings = get_user_settings(user_id)
    out = []
    for r in rows:
        cid = int(r["id"])
        member_ids = get_conversation_member_ids(cid)
        last_msg = None
        lm = _run_query(
            """
            SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name
            FROM messages m
            LEFT JOIN users u ON u.id = m.sender_id
            LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
            WHERE m.conversation_id = ? AND mh.message_id IS NULL
            ORDER BY m.id DESC
            LIMIT 1
            """,
            (user_id, cid),
            fetch="one",
        )
        if lm is not None:
            tick = None
            if int(lm["sender_id"]) == user_id:
                allow_read = bool(my_settings["read_receipts"])
                tick = get_message_tick_status(int(lm["id"]), user_id, member_ids, allow_read_ticks=allow_read)
            last_msg = {
                "id": int(lm["id"]),
                "sender_id": int(lm["sender_id"]),
                "sender_username": lm["sender_username"] or "system",
                "text": "This message was deleted" if lm["deleted_at"] is not None else lm["text"],
                "kind": lm["kind"],
                "ts": int(lm["ts"]),
                "tick": tick,
            }

        unread_row = _run_query(
            """
            SELECT COUNT(*) AS cnt
            FROM messages
            WHERE conversation_id = ? AND id > ? AND sender_id != ? AND deleted_at IS NULL
            """,
            (cid, int(r["last_read_message_id"] or 0), user_id),
            fetch="one",
        )
        other_user = None
        nick_map = get_contact_nickname_map(user_id)
        if last_msg is not None:
            sid = last_msg["sender_id"]
            last_msg["sender_display_label"] = (
                nick_map.get(sid)
                or last_msg.get("sender_display_name")
                or last_msg["sender_username"]
            )
        if r["type"] == "dm":
            other_ids = [uid for uid in member_ids if uid != user_id]
            if other_ids:
                ou = get_user_by_id(other_ids[0])
                if ou is not None:
                    vis = can_see_presence(user_id, ou["id"])
                    other_user = {
                        "id": ou["id"],
                        "username": ou["username"],
                        "display_name": ou["display_name"],
                        "display_label": nick_map.get(ou["id"]) or ou["display_name"] or f"@{ou['username']}",
                        "nickname": nick_map.get(ou["id"]) or "",
                        "about": ou["about"],
                        "avatar_color": ou["avatar_color"],
                        "avatar_data": ou["avatar_data"],
                        "online": (ou["id"] in online_set) if vis else False,
                        "last_seen_at": ou["last_seen_at"] if vis else None,
                        "is_blocked_by_me": is_blocked(user_id, ou["id"]),
                    }

        out.append(
            {
                "id": cid,
                "type": r["type"],
                "name": r["name"],
                "description": r["description"],
                "avatar_color": int(r["avatar_color"]),
                "invite_code": r["invite_code"],
                "pinned": bool(r["pinned"]),
                "archived": bool(r["archived"]),
                "muted_until": r["muted_until"],
                "last_read_message_id": int(r["last_read_message_id"] or 0),
                "unread_count": int(unread_row["cnt"]) if unread_row else 0,
                "last_message": last_msg,
                "other_user": other_user,
                "member_count": len(member_ids),
                "my_role": r["my_role"],
                "announce_only": bool(r.get("announce_only")),
                "admins_edit_only": bool(r.get("admins_edit_only", 1)),
            }
        )
    return out


def get_conversation_messages(
    conversation_id: int,
    user_id: int,
    before_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Cursor-paged messages (newest first) for a conversation, skipping hidden for user_id."""
    limit = max(1, min(100, limit))
    params: list[Any] = [user_id, conversation_id]
    before_sql = ""
    if before_id is not None:
        before_sql = "AND m.id < ?"
        params.append(before_id)
    params.append(limit)
    rows = _run_query(
        f"""
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id = ? AND mh.message_id IS NULL {before_sql}
        ORDER BY m.id DESC
        LIMIT ?
        """,
        tuple(params),
        fetch="all",
    )
    member_ids = get_conversation_member_ids(conversation_id)
    my_rr = get_user_settings(user_id)["read_receipts"]
    nick_map = get_contact_nickname_map(user_id)
    blocked_ids = get_blocked_user_ids(user_id)
    out = []
    for r in rows:
        mid = int(r["id"])
        sid = int(r["sender_id"])
        tick = None
        if sid == user_id:
            tick = get_message_tick_status(mid, user_id, member_ids, allow_read_ticks=my_rr)
        is_del = r["deleted_at"] is not None
        uname = r["sender_username"] or "system"
        dname = r["sender_display_name"] or uname
        out.append(
            {
                "id": mid,
                "conversation_id": int(r["conversation_id"]),
                "sender_id": sid,
                "sender_username": uname,
                "sender_display_name": dname,
                "sender_display_label": nick_map.get(sid) or dname or f"@{uname}",
                "sender_avatar_color": int(r["sender_avatar_color"] or 0),
                "sender_avatar_data": r["sender_avatar_data"],
                "client_msg_id": r["client_msg_id"],
                "kind": r["kind"],
                "text": "This message was deleted" if is_del else r["text"],
                "deleted": is_del,
                "blocked_sender": sid in blocked_ids,
                "reply_to_id": r["reply_to_id"],
                "reply_preview": get_reply_preview(r["reply_to_id"], conversation_id) if r["reply_to_id"] else None,
                "reactions": get_message_reactions(mid, viewer_id=user_id),
                "ts": int(r["ts"]),
                "edited_at": r["edited_at"],
                "tick": tick,
            }
        )
    return out


def update_conversation_member_prefs(
    conversation_id: int,
    user_id: int,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Update pinned, muted_until, archived for a conversation member."""
    cur = get_conversation_for_user(conversation_id, user_id)
    if cur is None:
        raise ValueError("Conversation not found")
    pinned = 1 if bool(updates.get("pinned", cur["pinned"])) else 0
    archived = 1 if bool(updates.get("archived", cur["archived"])) else 0
    muted_until = updates.get("muted_until", cur["muted_until"])
    _run_query(
        """
        UPDATE conversation_members
        SET pinned = ?, archived = ?, muted_until = ?
        WHERE conversation_id = ? AND user_id = ?
        """,
        (pinned, archived, muted_until, conversation_id, user_id),
    )
    updated = get_conversation_for_user(conversation_id, user_id)
    assert updated is not None
    return updated


def search_discoverable_users(query: str, exclude_user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """Search active, discoverable users (min 2 chars, prefix match, exact username first, excludes blockers)."""
    q = query.strip()
    if len(q) < 2:
        return []
    prefix = f"{q}%"
    exact = q.lower()
    rows = _run_query(
        """
        SELECT u.id, u.username, u.display_name, u.avatar_color, u.avatar_data,
               (CASE WHEN ct.contact_user_id IS NOT NULL THEN 1 ELSE 0 END) AS is_contact
        FROM users u
        LEFT JOIN user_settings s ON s.user_id = u.id
        LEFT JOIN contacts ct ON ct.owner_id = ? AND ct.contact_user_id = u.id
        WHERE u.is_active = 1
              AND u.id != ?
              AND COALESCE(s.discoverable, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.blocker_id = u.id AND b.blocked_id = ?)
              AND (LOWER(u.username) LIKE LOWER(?) OR LOWER(u.display_name) LIKE LOWER(?))
        ORDER BY (CASE WHEN u.username_lower = ? THEN 0 ELSE 1 END), u.username_lower ASC
        LIMIT ?
        """,
        (exclude_user_id, exclude_user_id, exclude_user_id, prefix, prefix, exact, limit),
        fetch="all",
    )
    for r in rows:
        r["is_contact"] = bool(r["is_contact"])
    return rows


# --- Phase 14D: Contacts, Nicknames, Blocking & Invite Resolution ---


def is_blocked(blocker_id: int, blocked_id: int) -> bool:
    """Return True if blocker_id has blocked blocked_id."""
    row = _run_query(
        "SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
        (blocker_id, blocked_id),
        fetch="one",
    )
    return row is not None


def get_blocked_user_ids(blocker_id: int) -> set[int]:
    """Return set of user_ids blocked by blocker_id."""
    rows = _run_query(
        "SELECT blocked_id FROM blocks WHERE blocker_id = ?",
        (blocker_id,),
        fetch="all",
    )
    return {int(r["blocked_id"]) for r in rows}


def get_contact_nickname_map(owner_id: int) -> dict[int, str]:
    """Return {contact_user_id: nickname} for contacts that have a non-empty private nickname."""
    rows = _run_query(
        "SELECT contact_user_id, nickname FROM contacts WHERE owner_id = ? AND nickname IS NOT NULL AND nickname != ''",
        (owner_id,),
        fetch="all",
    )
    return {int(r["contact_user_id"]): str(r["nickname"]) for r in rows}


def list_contacts(owner_id: int) -> list[dict[str, Any]]:
    """Return contacts for owner_id sorted by display_label."""
    rows = _run_query(
        """
        SELECT ct.contact_user_id AS user_id, ct.nickname, ct.created_at,
               u.username, u.display_name, u.about, u.avatar_color, u.avatar_data
        FROM contacts ct
        JOIN users u ON u.id = ct.contact_user_id
        WHERE ct.owner_id = ? AND u.is_active = 1
        """,
        (owner_id,),
        fetch="all",
    )
    out = []
    for r in rows:
        nick = r["nickname"] or ""
        label = nick or r["display_name"] or f"@{r['username']}"
        out.append(
            {
                "user_id": int(r["user_id"]),
                "username": r["username"],
                "display_name": r["display_name"],
                "nickname": nick,
                "display_label": label,
                "about": r["about"],
                "avatar_color": int(r["avatar_color"]),
                "avatar_data": r["avatar_data"],
                "created_at": int(r["created_at"]),
            }
        )
    out.sort(key=lambda x: x["display_label"].lower())
    return out


def add_contact(owner_id: int, contact_user_id: int) -> dict[str, Any]:
    """Add contact_user_id to owner_id's contacts."""
    if owner_id == contact_user_id:
        raise ValueError("Cannot add yourself as a contact.")
    target = get_user_by_id(contact_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("User not found.")
    _run_query(
        """
        INSERT INTO contacts (owner_id, contact_user_id, nickname, created_at)
        VALUES (?, ?, NULL, ?)
        ON CONFLICT(owner_id, contact_user_id) DO NOTHING
        """,
        (owner_id, contact_user_id, int(time.time())),
    )
    return {
        "user_id": target["id"],
        "username": target["username"],
        "display_name": target["display_name"],
        "nickname": "",
        "display_label": target["display_name"] or f"@{target['username']}",
    }


def update_contact_nickname(owner_id: int, contact_user_id: int, nickname: str) -> dict[str, Any]:
    """Set or clear (empty string) a private contact nickname (max 30 chars)."""
    clean = clean_unicode_name(nickname)
    if len(clean) > 30:
        raise ValueError("Nickname must be at most 30 characters.")
    val = clean if clean else None
    cnt = _run_query(
        "UPDATE contacts SET nickname = ? WHERE owner_id = ? AND contact_user_id = ?",
        (val, owner_id, contact_user_id),
        fetch="rowcount",
    )
    if not cnt:
        raise ValueError("Contact not found.")
    target = get_user_by_id(contact_user_id)
    assert target is not None
    return {
        "user_id": contact_user_id,
        "nickname": clean,
        "display_label": clean or target["display_name"] or f"@{target['username']}",
    }


def remove_contact(owner_id: int, contact_user_id: int) -> bool:
    """Remove a contact."""
    cnt = _run_query(
        "DELETE FROM contacts WHERE owner_id = ? AND contact_user_id = ?",
        (owner_id, contact_user_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def add_block(blocker_id: int, blocked_id: int) -> None:
    """Block a user (keeps contacts & chat history intact)."""
    if blocker_id == blocked_id:
        raise ValueError("Cannot block yourself.")
    target = get_user_by_id(blocked_id)
    if target is None:
        raise ValueError("User not found.")
    _run_query(
        """
        INSERT INTO blocks (blocker_id, blocked_id, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(blocker_id, blocked_id) DO NOTHING
        """,
        (blocker_id, blocked_id, int(time.time())),
    )


def remove_block(blocker_id: int, blocked_id: int) -> bool:
    """Unblock a user."""
    cnt = _run_query(
        "DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
        (blocker_id, blocked_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def list_blocks(blocker_id: int) -> list[dict[str, Any]]:
    """List users blocked by blocker_id."""
    return _run_query(
        """
        SELECT b.blocked_id AS user_id, b.created_at, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM blocks b
        JOIN users u ON u.id = b.blocked_id
        WHERE b.blocker_id = ?
        ORDER BY b.created_at DESC
        """,
        (blocker_id,),
        fetch="all",
    )


def _profile_card(row: dict[str, Any], viewer_id: int) -> dict[str, Any]:
    uid = int(row["id"])
    nick_map = get_contact_nickname_map(viewer_id)
    is_ct = _is_in_contacts(viewer_id, uid)
    return {
        "id": uid,
        "username": row["username"],
        "display_name": row["display_name"],
        "display_label": nick_map.get(uid) or row["display_name"] or f"@{row['username']}",
        "about": row["about"],
        "avatar_color": int(row["avatar_color"]),
        "avatar_data": row["avatar_data"],
        "is_contact": is_ct,
        "is_blocked": is_blocked(viewer_id, uid),
    }


def get_public_profile_by_username(username: str, viewer_id: int) -> dict[str, Any] | None:
    """Resolve username to public profile card, respecting discoverable and blocks."""
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ? AND is_active = 1",
        (username.strip().lower(),),
        fetch="one",
    )
    if row is None:
        return None
    uid = int(row["id"])
    if is_blocked(uid, viewer_id):
        return None
    if not get_user_settings(uid)["discoverable"] and not _is_in_contacts(viewer_id, uid):
        return None
    return _profile_card(row, viewer_id)


def resolve_invite_code(code: str, viewer_id: int) -> dict[str, Any] | None:
    """Resolve a user invite code to a public profile card (never reveals full_name or secrets)."""
    row = _run_query(
        "SELECT * FROM users WHERE invite_code = ? AND is_active = 1",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        return None
    uid = int(row["id"])
    if is_blocked(uid, viewer_id):
        return None
    return _profile_card(row, viewer_id)


# --- Phase 14C: Edit, Delete, Reply, Reactions & Message Info ---

ALLOWED_REACTION_EMOJIS = ("👍", "❤️", "😂", "😮", "😢", "🙏")


def get_message_by_id(message_id: int) -> dict[str, Any] | None:
    """Return raw message row by id."""
    return _run_query("SELECT * FROM messages WHERE id = ?", (message_id,), fetch="one")


def get_reply_preview(reply_to_id: int | None, conversation_id: int) -> dict[str, Any] | None:
    """Return a compact reply preview (100-char snippet or deleted tombstone)."""
    if not reply_to_id:
        return None
    row = _run_query(
        """
        SELECT m.id, m.text, m.deleted_at, COALESCE(u.display_name, u.username, 'system') AS sender
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.id = ? AND m.conversation_id = ?
        """,
        (int(reply_to_id), conversation_id),
        fetch="one",
    )
    if row is None:
        return None
    is_del = row["deleted_at"] is not None
    return {
        "id": int(row["id"]),
        "sender": row["sender"],
        "text": "This message was deleted" if is_del else str(row["text"])[:100],
        "deleted": is_del,
    }


def edit_conv_message(
    message_id: int,
    user_id: int,
    new_text: str,
    window_minutes: int,
) -> dict[str, Any]:
    """Edit a text message within edit_window_minutes and archive old_text in message_edits."""
    row = get_message_by_id(message_id)
    if row is None:
        raise ValueError("Message not found.")
    if int(row["sender_id"]) != user_id:
        raise ValueError("You can only edit your own messages.")
    if row["kind"] != "text":
        raise ValueError("Only text messages can be edited.")
    if row["deleted_at"] is not None:
        raise ValueError("Cannot edit a deleted message.")
    now = int(time.time())
    if now - int(row["ts"]) > window_minutes * 60:
        raise ValueError("Edit time is over.")
    _run_query(
        "INSERT INTO message_edits (message_id, old_text, edited_at) VALUES (?, ?, ?)",
        (message_id, row["text"], now),
    )
    _run_query(
        "UPDATE messages SET text = ?, edited_at = ? WHERE id = ?",
        (new_text, now, message_id),
    )
    return {
        "id": int(row["id"]),
        "conversation_id": int(row["conversation_id"]),
        "text": new_text,
        "edited_at": now,
    }


def hide_message_for_user(message_id: int, user_id: int) -> int:
    """Hide a message for user_id only ('delete for me'). Returns conversation_id."""
    row = get_message_by_id(message_id)
    if row is None or not is_conversation_member(int(row["conversation_id"]), user_id):
        raise ValueError("Message not found.")
    _run_query(
        """
        INSERT INTO message_hidden (user_id, message_id)
        VALUES (?, ?)
        ON CONFLICT(user_id, message_id) DO NOTHING
        """,
        (user_id, message_id),
    )
    return int(row["conversation_id"])


def delete_message_for_everyone(
    message_id: int,
    actor_user_id: int,
    actor_username: str,
    is_admin_or_mod: bool,
    window_minutes: int,
) -> int:
    """Soft-delete a message for everyone. Returns conversation_id."""
    row = get_message_by_id(message_id)
    if row is None:
        raise ValueError("Message not found.")
    conv_id = int(row["conversation_id"])
    if not is_admin_or_mod:
        if int(row["sender_id"]) != actor_user_id:
            raise ValueError("You can only delete your own messages for everyone.")
        if int(time.time()) - int(row["ts"]) > window_minutes * 60:
            raise ValueError("Delete for everyone time limit has expired.")
    _run_query(
        "UPDATE messages SET deleted_at = ?, deleted_by = ? WHERE id = ?",
        (int(time.time()), actor_username, message_id),
    )
    return conv_id


def get_message_reactions(message_id: int, viewer_id: int | None = None) -> dict[str, Any]:
    """Return {counts: {emoji: count}, mine: emoji|None} for message_id."""
    rows = _run_query(
        "SELECT user_id, emoji FROM reactions WHERE message_id = ?",
        (message_id,),
        fetch="all",
    )
    counts: dict[str, int] = {}
    mine: str | None = None
    for r in rows:
        em = r["emoji"]
        counts[em] = counts.get(em, 0) + 1
        if viewer_id is not None and int(r["user_id"]) == viewer_id:
            mine = em
    return {"counts": counts, "mine": mine}


def toggle_message_reaction(message_id: int, user_id: int, emoji: str) -> tuple[int, dict[str, int]]:
    """Toggle or replace a reaction emoji on message_id. Returns (conversation_id, counts)."""
    if emoji not in ALLOWED_REACTION_EMOJIS:
        raise ValueError("Unsupported reaction emoji.")
    row = get_message_by_id(message_id)
    if row is None or not is_conversation_member(int(row["conversation_id"]), user_id):
        raise ValueError("Message not found.")
    if row["deleted_at"] is not None:
        raise ValueError("Cannot react to a deleted message.")
    existing = _run_query(
        "SELECT emoji FROM reactions WHERE message_id = ? AND user_id = ?",
        (message_id, user_id),
        fetch="one",
    )
    if existing is not None and existing["emoji"] == emoji:
        _run_query(
            "DELETE FROM reactions WHERE message_id = ? AND user_id = ?",
            (message_id, user_id),
        )
    else:
        _run_query(
            """
            INSERT INTO reactions (message_id, user_id, emoji, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id, user_id) DO UPDATE SET
                emoji = EXCLUDED.emoji,
                created_at = EXCLUDED.created_at
            """,
            (message_id, user_id, emoji, int(time.time())),
        )
    info = get_message_reactions(message_id)
    return int(row["conversation_id"]), info["counts"]


def get_message_delivery_info(message_id: int, requester_id: int) -> dict[str, Any] | None:
    """Return sent/delivered/read info for sender only."""
    row = get_message_by_id(message_id)
    if row is None or int(row["sender_id"]) != requester_id:
        return None
    conv = _run_query("SELECT type FROM conversations WHERE id = ?", (int(row["conversation_id"]),), fetch="one")
    conv_type = conv["type"] if conv else "group"
    members = _run_query(
        """
        SELECT cm.user_id, u.username, u.display_name, mr.delivered_at, mr.read_at
        FROM conversation_members cm
        JOIN users u ON u.id = cm.user_id
        LEFT JOIN message_receipts mr ON mr.message_id = ? AND mr.user_id = cm.user_id
        WHERE cm.conversation_id = ? AND cm.user_id != ?
        ORDER BY u.username_lower ASC
        """,
        (message_id, int(row["conversation_id"]), requester_id),
        fetch="all",
    )
    member_list = [
        {
            "user_id": int(m["user_id"]),
            "username": m["username"],
            "display_name": m["display_name"],
            "delivered_at": m["delivered_at"],
            "read_at": m["read_at"],
        }
        for m in members
    ]
    delivered_at = member_list[0]["delivered_at"] if (conv_type == "dm" and member_list) else None
    read_at = member_list[0]["read_at"] if (conv_type == "dm" and member_list) else None
    return {
        "id": int(row["id"]),
        "type": conv_type,
        "sent_at": int(row["ts"]),
        "edited_at": row["edited_at"],
        "delivered_at": delivered_at,
        "read_at": read_at,
        "members": member_list,
    }


# --- Phase 14E: Groups ---


def _can_invite_user(actor_id: int, target_id: int) -> bool:
    if actor_id == target_id:
        return False
    target = get_user_by_id(target_id)
    if target is None or not target["is_active"]:
        return False
    if _is_blocked_between(actor_id, target_id):
        return False
    t_set = get_user_settings(target_id)
    if t_set["who_can_message"] == "contacts" and not _is_in_contacts(target_id, actor_id):
        return False
    return True


def create_group_conversation(
    creator_id: int,
    name: str,
    description: str = "",
    member_ids: list[int] | None = None,
    avatar_color: int = 0,
) -> dict[str, Any]:
    """Create a group conversation, add eligible members, and save creation system message."""
    clean_name = clean_unicode_name(name)
    if len(clean_name) < 1 or len(clean_name) > 40:
        raise ValueError("Group name must be 1 to 40 characters.")
    clean_desc = clean_unicode_name(description)[:200]
    color = max(0, min(9, int(avatar_color or 0)))
    max_members = int(get_setting("max_group_members"))

    now = int(time.time())
    inv = _gen_invite_code()
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code, announce_only, admins_edit_only)
            VALUES ('group', ?, ?, ?, ?, ?, ?, 0, 1)
            RETURNING id
            """,
            (clean_name, clean_desc, color, creator_id, now, inv),
            fetch="one",
        )
        gid = int(r["id"])
    else:
        gid = int(
            _run_query(
                """
                INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code, announce_only, admins_edit_only)
                VALUES ('group', ?, ?, ?, ?, ?, ?, 0, 1)
                """,
                (clean_name, clean_desc, color, creator_id, now, inv),
                fetch="lastrowid",
            )
            or 0
        )

    add_conversation_member(gid, creator_id, role="admin")
    added = [creator_id]
    skipped: list[int] = []
    for mid in member_ids or []:
        if mid == creator_id or mid in added:
            continue
        if len(added) >= max_members or not _can_invite_user(creator_id, int(mid)):
            skipped.append(int(mid))
            continue
        add_conversation_member(gid, int(mid), role="member")
        added.append(int(mid))

    creator = get_user_by_id(creator_id)
    cname = creator["display_name"] if creator else "Someone"
    save_conv_message(
        gid,
        creator_id,
        f"sys-create-{gid}-{now}",
        f"{cname} created the group",
        kind="system",
        ts=now,
    )
    ensure_room_meta(clean_name, creator["username"] if creator else "system")
    return {"group": get_group_details(gid, creator_id), "added": added, "skipped": skipped}


def get_group_details(
    group_id: int, viewer_id: int, online_user_ids: set[int] | None = None
) -> dict[str, Any] | None:
    """Return group metadata and member list if viewer_id is a member."""
    conv = get_conversation_for_user(group_id, viewer_id)
    if conv is None or conv["type"] != "group":
        return None
    online_set = online_user_ids or set()
    nick_map = get_contact_nickname_map(viewer_id)
    rows = _run_query(
        """
        SELECT cm.user_id, cm.role, cm.joined_at, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM conversation_members cm
        JOIN users u ON u.id = cm.user_id
        WHERE cm.conversation_id = ? AND u.is_active = 1
        ORDER BY (CASE WHEN cm.role = 'admin' THEN 0 ELSE 1 END), cm.joined_at ASC
        """,
        (group_id,),
        fetch="all",
    )
    members = []
    for r in rows:
        uid = int(r["user_id"])
        vis = can_see_presence(viewer_id, uid)
        members.append(
            {
                "user_id": uid,
                "username": r["username"],
                "display_name": r["display_name"],
                "display_label": nick_map.get(uid) or r["display_name"] or f"@{r['username']}",
                "role": r["role"],
                "avatar_color": int(r["avatar_color"]),
                "avatar_data": r["avatar_data"],
                "online": (uid in online_set) if vis else False,
            }
        )
    return {
        "id": int(conv["id"]),
        "type": "group",
        "name": conv["name"],
        "description": conv["description"],
        "avatar_color": int(conv["avatar_color"]),
        "invite_code": conv["invite_code"],
        "my_role": conv["my_role"],
        "announce_only": bool(conv.get("announce_only")),
        "admins_edit_only": bool(conv.get("admins_edit_only", 1)),
        "members": members,
    }


def update_group_info(group_id: int, actor_id: int, updates: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Update group name, description, avatar_color, announce_only, admins_edit_only."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    is_g_admin = conv["my_role"] == "admin"
    admins_edit_only = bool(conv.get("admins_edit_only", 1))
    if admins_edit_only and not is_g_admin:
        raise ValueError("Only group admins can edit group info.")

    new_name = conv["name"]
    new_desc = conv["description"]
    new_color = int(conv["avatar_color"])
    new_ann = 1 if bool(conv.get("announce_only")) else 0
    new_aeo = 1 if admins_edit_only else 0
    sys_text = None

    if "name" in updates and updates["name"] is not None:
        clean = clean_unicode_name(updates["name"])
        if len(clean) < 1 or len(clean) > 40:
            raise ValueError("Group name must be 1 to 40 characters.")
        if clean != new_name:
            new_name = clean
            actor = get_user_by_id(actor_id)
            aname = actor["display_name"] if actor else "Someone"
            sys_text = f"{aname} changed the group name to {new_name}"
    if "description" in updates and updates["description"] is not None:
        new_desc = clean_unicode_name(updates["description"])[:200]
    if "avatar_color" in updates and updates["avatar_color"] is not None:
        new_color = max(0, min(9, int(updates["avatar_color"])))
    if "announce_only" in updates and updates["announce_only"] is not None:
        if not is_g_admin:
            raise ValueError("Only group admins can change announcement mode.")
        new_ann = 1 if bool(updates["announce_only"]) else 0
    if "admins_edit_only" in updates and updates["admins_edit_only"] is not None:
        if not is_g_admin:
            raise ValueError("Only group admins can change edit permissions.")
        new_aeo = 1 if bool(updates["admins_edit_only"]) else 0

    _run_query(
        """
        UPDATE conversations
        SET name = ?, description = ?, avatar_color = ?, announce_only = ?, admins_edit_only = ?
        WHERE id = ?
        """,
        (new_name, new_desc, new_color, new_ann, new_aeo, group_id),
    )
    if sys_text:
        save_conv_message(
            group_id,
            actor_id,
            f"sys-rename-{group_id}-{int(time.time())}-{secrets.token_hex(3)}",
            sys_text,
            kind="system",
        )
    return get_group_details(group_id, actor_id) or {}, sys_text


def add_group_members(group_id: int, actor_id: int, user_ids: list[int]) -> tuple[list[int], list[int], list[str]]:
    """Add members to a group (group admins only). Returns (added_ids, skipped_ids, sys_texts)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can add members.")

    max_members = int(get_setting("max_group_members"))
    current = set(get_conversation_member_ids(group_id))
    actor = get_user_by_id(actor_id)
    aname = actor["display_name"] if actor else "Someone"

    added: list[int] = []
    skipped: list[int] = []
    sys_texts: list[str] = []
    for raw_uid in user_ids:
        uid = int(raw_uid)
        if uid in current:
            continue
        if len(current) + len(added) >= max_members or not _can_invite_user(actor_id, uid):
            skipped.append(uid)
            continue
        add_conversation_member(group_id, uid, role="member")
        added.append(uid)
        tu = get_user_by_id(uid)
        tname = tu["display_name"] if tu else "someone"
        st = f"{aname} added {tname}"
        sys_texts.append(st)
        save_conv_message(
            group_id,
            actor_id,
            f"sys-add-{group_id}-{uid}-{int(time.time())}-{secrets.token_hex(2)}",
            st,
            kind="system",
        )
    return added, skipped, sys_texts


def remove_group_member(group_id: int, actor_id: int, target_user_id: int) -> tuple[str, int | None]:
    """Remove a member or leave a group. Auto-promotes longest member if last admin leaves."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if actor_id != target_user_id and conv["my_role"] != "admin":
        raise ValueError("Only group admins can remove other members.")
    if not is_conversation_member(group_id, target_user_id):
        raise ValueError("User is not a member of this group.")

    _run_query(
        "DELETE FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (group_id, target_user_id),
    )

    promoted_id: int | None = None
    remaining_admins = _run_query(
        "SELECT user_id FROM conversation_members WHERE conversation_id = ? AND role = 'admin'",
        (group_id,),
        fetch="all",
    )
    if not remaining_admins:
        oldest = _run_query(
            "SELECT user_id FROM conversation_members WHERE conversation_id = ? ORDER BY joined_at ASC LIMIT 1",
            (group_id,),
            fetch="one",
        )
        if oldest is not None:
            promoted_id = int(oldest["user_id"])
            _run_query(
                "UPDATE conversation_members SET role = 'admin' WHERE conversation_id = ? AND user_id = ?",
                (group_id, promoted_id),
            )

    target_u = get_user_by_id(target_user_id)
    tname = target_u["display_name"] if target_u else "Someone"
    if actor_id == target_user_id:
        sys_text = f"{tname} left"
    else:
        actor_u = get_user_by_id(actor_id)
        aname = actor_u["display_name"] if actor_u else "Admin"
        sys_text = f"{aname} removed {tname}"
    save_conv_message(
        group_id,
        actor_id,
        f"sys-rem-{group_id}-{target_user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        sys_text,
        kind="system",
    )
    return sys_text, promoted_id


def set_group_member_role(group_id: int, actor_id: int, target_user_id: int, role: str) -> None:
    """Promote or demote a group member (group admins only; keeps at least one admin)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can change member roles.")
    if not is_conversation_member(group_id, target_user_id):
        raise ValueError("User is not a member of this group.")
    if role not in {"admin", "member"}:
        raise ValueError("Invalid role.")
    if role == "member":
        admins = _run_query(
            "SELECT user_id FROM conversation_members WHERE conversation_id = ? AND role = 'admin'",
            (group_id,),
            fetch="all",
        )
        if len(admins) <= 1 and any(int(a["user_id"]) == target_user_id for a in admins):
            raise ValueError("Group must keep at least one admin.")
    _run_query(
        "UPDATE conversation_members SET role = ? WHERE conversation_id = ? AND user_id = ?",
        (role, group_id, target_user_id),
    )


def regenerate_group_invite(group_id: int, actor_id: int) -> str:
    """Regenerate invite_code for a group (group admins only)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can regenerate the invite link.")
    code = _gen_invite_code()
    _run_query("UPDATE conversations SET invite_code = ? WHERE id = ?", (code, group_id))
    return code


def get_group_by_invite(code: str) -> dict[str, Any] | None:
    """Return public group preview for an invite code."""
    row = _run_query(
        "SELECT id, name, description, avatar_color, invite_code FROM conversations WHERE type = 'group' AND invite_code = ?",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        return None
    members = get_conversation_member_ids(int(row["id"]))
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "avatar_color": int(row["avatar_color"]),
        "invite_code": row["invite_code"],
        "member_count": len(members),
    }


def join_group_by_invite(code: str, user_id: int) -> tuple[dict[str, Any], bool]:
    """Join a group via invite code. Returns (group_details, newly_joined)."""
    row = _run_query(
        "SELECT id, name FROM conversations WHERE type = 'group' AND invite_code = ?",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        raise ValueError("Invalid group invite link.")
    gid = int(row["id"])
    if is_conversation_member(gid, user_id):
        return get_group_details(gid, user_id) or {}, False

    meta = get_room_meta(row["name"])
    if meta and meta["locked"]:
        raise ValueError("This group is locked by site admin.")
    max_members = int(get_setting("max_group_members"))
    if meta and meta["max_users"] > 0:
        max_members = min(max_members, int(meta["max_users"]))
    members = get_conversation_member_ids(gid)
    if len(members) >= max_members:
        raise ValueError("This group is full.")

    add_conversation_member(gid, user_id, role="member")
    u = get_user_by_id(user_id)
    uname = u["display_name"] if u else "Someone"
    save_conv_message(
        gid,
        user_id,
        f"sys-join-{gid}-{user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        f"{uname} joined via invite link",
        kind="system",
    )
    return get_group_details(gid, user_id) or {}, True


def list_registered_users(q: str = "", online_user_ids: set[int] | None = None) -> list[dict[str, Any]]:
    """List registered user accounts for the Admin Panel."""
    online_set = online_user_ids or set()
    clean_q = q.strip()
    if clean_q:
        like = f"%{clean_q}%"
        rows = _run_query(
            """
            SELECT id, username, display_name, full_name, role, is_active, created_at, last_seen_at
            FROM users
            WHERE LOWER(username) LIKE LOWER(?) OR LOWER(display_name) LIKE LOWER(?)
            ORDER BY id DESC
            LIMIT 200
            """,
            (like, like),
            fetch="all",
        )
    else:
        rows = _run_query(
            """
            SELECT id, username, display_name, full_name, role, is_active, created_at, last_seen_at
            FROM users
            ORDER BY id DESC
            LIMIT 200
            """,
            fetch="all",
        )
    out = []
    for r in rows:
        uid = int(r["id"])
        out.append(
            {
                "id": uid,
                "username": r["username"],
                "display_name": r["display_name"],
                "full_name": r["full_name"],
                "role": r["role"],
                "is_active": bool(r["is_active"]),
                "is_banned": is_banned(r["username"]) or is_banned(f"uid:{uid}"),
                "created_at": int(r["created_at"]),
                "last_seen_at": int(r["last_seen_at"]),
                "online": uid in online_set,
            }
        )
    return out


def admin_delete_user_account(user_id: int) -> dict[str, Any] | None:
    """Admin-initiated soft-delete & anonymization of a user account."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        return None
    old_username = row["username"]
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
    return {"id": user_id, "username": old_username}


def create_report(message_id: int, reporter: str, reason: str) -> dict[str, Any]:
    """Create a message report enforcing duplicate and 5/hour rate limits."""
    msg = _run_query(
        """
        SELECT m.id, COALESCE(u.username, 'system') AS sender, m.text
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.id = ?
        """,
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
    "auto_join_lobby": {"type": "bool", "default": True},
    "edit_window_minutes": {"type": "int", "min": 1, "max": 2880, "default": 15},
    "delete_for_everyone_window_minutes": {"type": "int", "min": 1, "max": 2880, "default": 60},
    "max_group_members": {"type": "int", "min": 2, "max": 500, "default": 50},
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
        """
        SELECT m.ts, COALESCE(c.name, 'Lobby') AS room
        FROM messages m
        LEFT JOIN conversations c ON c.id = m.conversation_id
        WHERE m.deleted_at IS NULL AND m.ts >= ?
        """,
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
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz"
    return "".join(secrets.choice(alphabet) for _ in range(12))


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
    try:
        if get_setting("auto_join_lobby"):
            lobby = ensure_lobby_conversation()
            add_conversation_member(lobby["id"], uid, role="member")
    except Exception:
        pass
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
            if not s.startswith("data:image/jpeg;base64,"):
                raise ValueError("Avatar must be a JPEG data URL.")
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


# --- Conversations, messages, receipts & presence (Phase 14B) ---


def ensure_lobby_conversation() -> dict[str, Any]:
    """Return the default 'Lobby' group conversation, creating it if missing."""
    row = _run_query(
        "SELECT * FROM conversations WHERE type = 'group' AND LOWER(name) = 'lobby' ORDER BY id ASC LIMIT 1",
        fetch="one",
    )
    if row is not None:
        return dict(row)
    now = int(time.time())
    inv = _gen_invite_code()
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
            VALUES ('group', 'Lobby', 'Public NetChat lobby', 0, 0, ?, ?)
            RETURNING id
            """,
            (now, inv),
            fetch="one",
        )
        cid = int(r["id"])
    else:
        cid = int(
            _run_query(
                """
                INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code)
                VALUES ('group', 'Lobby', 'Public NetChat lobby', 0, 0, ?, ?)
                """,
                (now, inv),
                fetch="lastrowid",
            )
            or 0
        )
    row = _run_query("SELECT * FROM conversations WHERE id = ?", (cid,), fetch="one")
    return dict(row) if row else {"id": cid, "type": "group", "name": "Lobby"}


def add_conversation_member(conversation_id: int, user_id: int, role: str = "member") -> None:
    """Add user_id to conversation_id idempotently."""
    now = int(time.time())
    _run_query(
        """
        INSERT INTO conversation_members (conversation_id, user_id, role, joined_at, last_read_message_id, pinned, archived)
        VALUES (?, ?, ?, ?, 0, 0, 0)
        ON CONFLICT(conversation_id, user_id) DO NOTHING
        """,
        (conversation_id, user_id, role, now),
    )


def is_conversation_member(conversation_id: int, user_id: int) -> bool:
    """Return True if user_id is a member of conversation_id."""
    row = _run_query(
        "SELECT 1 FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
        fetch="one",
    )
    return row is not None


def get_conversation_for_user(conversation_id: int, user_id: int) -> dict[str, Any] | None:
    """Return conversation dict only if user_id is a member."""
    row = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until, cm.pinned, cm.archived
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE c.id = ? AND cm.user_id = ?
        """,
        (conversation_id, user_id),
        fetch="one",
    )
    if row is None:
        return None
    row["pinned"] = bool(row["pinned"])
    row["archived"] = bool(row["archived"])
    return row


def get_conversation_member_ids(conversation_id: int) -> list[int]:
    """Return all user_ids belonging to conversation_id."""
    rows = _run_query(
        "SELECT user_id FROM conversation_members WHERE conversation_id = ?",
        (conversation_id,),
        fetch="all",
    )
    return [int(r["user_id"]) for r in rows]


def _is_blocked_between(user_a: int, user_b: int) -> bool:
    """Check optional blocks table if present."""
    try:
        row = _run_query(
            """
            SELECT 1 FROM blocks
            WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)
            """,
            (user_a, user_b, user_b, user_a),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def _is_in_contacts(owner_id: int, target_id: int) -> bool:
    """Check optional contacts table if present."""
    try:
        row = _run_query(
            "SELECT 1 FROM contacts WHERE owner_id = ? AND contact_user_id = ?",
            (owner_id, target_id),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def get_or_create_dm(user_id: int, target_user_id: int) -> dict[str, Any]:
    """Return existing DM conversation or create it lazily after privacy/block checks."""
    if user_id == target_user_id:
        raise ValueError("Cannot start a direct message with yourself.")
    target = get_user_by_id(target_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("Cannot message this user.")
    if _is_blocked_between(user_id, target_user_id):
        raise ValueError("Cannot message this user.")
    t_settings = get_user_settings(target_user_id)
    if t_settings["who_can_message"] == "contacts" and not _is_in_contacts(target_user_id, user_id):
        raise ValueError("This user only accepts messages from contacts.")

    dm_key = f"{min(user_id, target_user_id)}:{max(user_id, target_user_id)}"
    existing = _run_query("SELECT * FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one")
    if existing is not None:
        add_conversation_member(int(existing["id"]), user_id)
        add_conversation_member(int(existing["id"]), target_user_id)
        return dict(existing)

    now = int(time.time())
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, dm_key, name, description, avatar_color, created_by, created_at)
            VALUES ('dm', ?, '', '', 0, ?, ?) RETURNING id
            """,
            (dm_key, user_id, now),
            fetch="one",
        )
        cid = int(r["id"])
    else:
        cid = int(
            _run_query(
                """
                INSERT INTO conversations (type, dm_key, name, description, avatar_color, created_by, created_at)
                VALUES ('dm', ?, '', '', 0, ?, ?)
                """,
                (dm_key, user_id, now),
                fetch="lastrowid",
            )
            or 0
        )
    add_conversation_member(cid, user_id)
    add_conversation_member(cid, target_user_id)
    row = _run_query("SELECT * FROM conversations WHERE id = ?", (cid,), fetch="one")
    return dict(row) if row else {"id": cid, "type": "dm", "dm_key": dm_key}


def save_conv_message(
    conversation_id: int,
    sender_id: int,
    client_msg_id: str,
    text: str,
    kind: str = "text",
    reply_to_id: int | None = None,
    ts: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Save message idempotently by (sender_id, client_msg_id). Returns (msg_dict, is_duplicate)."""
    existing = _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.sender_id = ? AND m.client_msg_id = ?
        """,
        (sender_id, client_msg_id),
        fetch="one",
    )
    if existing is not None:
        return dict(existing), True

    if reply_to_id is not None:
        r_check = _run_query(
            "SELECT id FROM messages WHERE id = ? AND conversation_id = ?",
            (reply_to_id, conversation_id),
            fetch="one",
        )
        if r_check is None:
            raise ValueError("Reply target must belong to the same conversation.")

    now = int(ts if ts is not None else time.time())
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, now),
            fetch="one",
        )
        mid = int(r["id"])
    else:
        mid = int(
            _run_query(
                """
                INSERT INTO messages (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, now),
                fetch="lastrowid",
            )
            or 0
        )
    _run_query("UPDATE conversations SET last_message_id = ? WHERE id = ?", (mid, conversation_id))
    row = _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.id = ?
        """,
        (mid,),
        fetch="one",
    )
    return dict(row), False


def mark_message_delivered(message_id: int, user_id: int, ts: int | None = None) -> bool:
    """Record delivered_at for (message_id, user_id) if not already recorded."""
    now = int(ts if ts is not None else time.time())
    existing = _run_query(
        "SELECT delivered_at FROM message_receipts WHERE message_id = ? AND user_id = ?",
        (message_id, user_id),
        fetch="one",
    )
    if existing is not None and existing["delivered_at"] is not None:
        return False
    _run_query(
        """
        INSERT INTO message_receipts (message_id, user_id, delivered_at, read_at)
        VALUES (?, ?, ?, NULL)
        ON CONFLICT(message_id, user_id) DO UPDATE SET
            delivered_at = COALESCE(message_receipts.delivered_at, EXCLUDED.delivered_at)
        """,
        (message_id, user_id, now),
    )
    return True


def mark_messages_read(
    conversation_id: int, user_id: int, up_to_id: int, ts: int | None = None
) -> list[dict[str, Any]]:
    """Mark messages <= up_to_id as read by user_id; return newly read [{id, sender_id}]."""
    now = int(ts if ts is not None else time.time())
    _run_query(
        """
        UPDATE conversation_members
        SET last_read_message_id = CASE WHEN last_read_message_id < ? THEN ? ELSE last_read_message_id END
        WHERE conversation_id = ? AND user_id = ?
        """,
        (up_to_id, up_to_id, conversation_id, user_id),
    )
    unread_rows = _run_query(
        """
        SELECT m.id, m.sender_id
        FROM messages m
        LEFT JOIN message_receipts mr ON mr.message_id = m.id AND mr.user_id = ?
        WHERE m.conversation_id = ? AND m.id <= ? AND m.sender_id != ? AND m.deleted_at IS NULL
              AND (mr.read_at IS NULL)
        ORDER BY m.id ASC
        """,
        (user_id, conversation_id, up_to_id, user_id),
        fetch="all",
    )
    for r in unread_rows:
        _run_query(
            """
            INSERT INTO message_receipts (message_id, user_id, delivered_at, read_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id, user_id) DO UPDATE SET
                delivered_at = COALESCE(message_receipts.delivered_at, EXCLUDED.delivered_at),
                read_at = COALESCE(message_receipts.read_at, EXCLUDED.read_at)
            """,
            (int(r["id"]), user_id, now, now),
        )
    return [{"id": int(r["id"]), "sender_id": int(r["sender_id"])} for r in unread_rows]


def get_message_tick_status(
    message_id: int,
    sender_id: int,
    member_ids: list[int],
    allow_read_ticks: bool = True,
) -> str:
    """Compute 'sent', 'delivered', or 'read' for a message based on member receipts."""
    others = [uid for uid in member_ids if uid != sender_id]
    if not others:
        return "sent"
    rows = _run_query(
        "SELECT user_id, delivered_at, read_at FROM message_receipts WHERE message_id = ?",
        (message_id,),
        fetch="all",
    )
    rec_map = {int(r["user_id"]): r for r in rows}
    all_delivered = all(
        uid in rec_map and rec_map[uid]["delivered_at"] is not None for uid in others
    )
    if not all_delivered:
        return "sent"
    if allow_read_ticks:
        all_read = all(
            uid in rec_map and rec_map[uid]["read_at"] is not None for uid in others
        )
        if all_read:
            return "read"
    return "delivered"


def get_undelivered_messages_for_user(user_id: int, batch_size: int = 200) -> list[dict[str, Any]]:
    """Return undelivered messages for user_id across all their conversations (batch_size)."""
    return _run_query(
        """
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
        LEFT JOIN message_receipts mr ON mr.message_id = m.id AND mr.user_id = ?
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.sender_id != ? AND m.deleted_at IS NULL AND mr.delivered_at IS NULL
        ORDER BY m.id ASC
        LIMIT ?
        """,
        (user_id, user_id, user_id, batch_size),
        fetch="all",
    )


def can_see_presence(viewer_id: int, target_id: int) -> bool:
    """Mutual privacy check: if viewer hides last seen, viewer cannot see target's either."""
    if viewer_id == target_id:
        return True
    if _is_blocked_between(viewer_id, target_id):
        return False
    v_set = get_user_settings(viewer_id)
    if v_set["last_seen_visibility"] == "nobody":
        return False
    t_set = get_user_settings(target_id)
    if t_set["last_seen_visibility"] == "nobody":
        return False
    if t_set["last_seen_visibility"] == "contacts" and not _is_in_contacts(target_id, viewer_id):
        return False
    return True


def get_shared_conversation_user_ids(user_id: int) -> list[int]:
    """Return distinct user_ids sharing at least one conversation with user_id."""
    rows = _run_query(
        """
        SELECT DISTINCT cm2.user_id
        FROM conversation_members cm1
        JOIN conversation_members cm2 ON cm2.conversation_id = cm1.conversation_id
        WHERE cm1.user_id = ? AND cm2.user_id != ?
        """,
        (user_id, user_id),
        fetch="all",
    )
    return [int(r["user_id"]) for r in rows]


def list_user_conversations(user_id: int, online_user_ids: set[int] | None = None) -> list[dict[str, Any]]:
    """List conversations for user_id ordered pinned first then last_message_id desc."""
    online_set = online_user_ids or set()
    rows = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until, cm.pinned, cm.archived
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE cm.user_id = ?
        ORDER BY cm.pinned DESC, COALESCE(c.last_message_id, 0) DESC, c.id DESC
        """,
        (user_id,),
        fetch="all",
    )
    my_settings = get_user_settings(user_id)
    out = []
    for r in rows:
        cid = int(r["id"])
        member_ids = get_conversation_member_ids(cid)
        last_msg = None
        lm = _run_query(
            """
            SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name
            FROM messages m
            LEFT JOIN users u ON u.id = m.sender_id
            LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
            WHERE m.conversation_id = ? AND mh.message_id IS NULL
            ORDER BY m.id DESC
            LIMIT 1
            """,
            (user_id, cid),
            fetch="one",
        )
        if lm is not None:
            tick = None
            if int(lm["sender_id"]) == user_id:
                allow_read = bool(my_settings["read_receipts"])
                tick = get_message_tick_status(int(lm["id"]), user_id, member_ids, allow_read_ticks=allow_read)
            last_msg = {
                "id": int(lm["id"]),
                "sender_id": int(lm["sender_id"]),
                "sender_username": lm["sender_username"] or "system",
                "text": "This message was deleted" if lm["deleted_at"] is not None else lm["text"],
                "kind": lm["kind"],
                "ts": int(lm["ts"]),
                "tick": tick,
            }

        unread_row = _run_query(
            """
            SELECT COUNT(*) AS cnt
            FROM messages
            WHERE conversation_id = ? AND id > ? AND sender_id != ? AND deleted_at IS NULL
            """,
            (cid, int(r["last_read_message_id"] or 0), user_id),
            fetch="one",
        )
        other_user = None
        nick_map = get_contact_nickname_map(user_id)
        if last_msg is not None:
            sid = last_msg["sender_id"]
            last_msg["sender_display_label"] = (
                nick_map.get(sid)
                or last_msg.get("sender_display_name")
                or last_msg["sender_username"]
            )
        if r["type"] == "dm":
            other_ids = [uid for uid in member_ids if uid != user_id]
            if other_ids:
                ou = get_user_by_id(other_ids[0])
                if ou is not None:
                    vis = can_see_presence(user_id, ou["id"])
                    other_user = {
                        "id": ou["id"],
                        "username": ou["username"],
                        "display_name": ou["display_name"],
                        "display_label": nick_map.get(ou["id"]) or ou["display_name"] or f"@{ou['username']}",
                        "nickname": nick_map.get(ou["id"]) or "",
                        "about": ou["about"],
                        "avatar_color": ou["avatar_color"],
                        "avatar_data": ou["avatar_data"],
                        "online": (ou["id"] in online_set) if vis else False,
                        "last_seen_at": ou["last_seen_at"] if vis else None,
                        "is_blocked_by_me": is_blocked(user_id, ou["id"]),
                    }

        out.append(
            {
                "id": cid,
                "type": r["type"],
                "name": r["name"],
                "description": r["description"],
                "avatar_color": int(r["avatar_color"]),
                "invite_code": r["invite_code"],
                "pinned": bool(r["pinned"]),
                "archived": bool(r["archived"]),
                "muted_until": r["muted_until"],
                "last_read_message_id": int(r["last_read_message_id"] or 0),
                "unread_count": int(unread_row["cnt"]) if unread_row else 0,
                "last_message": last_msg,
                "other_user": other_user,
                "member_count": len(member_ids),
                "my_role": r["my_role"],
                "announce_only": bool(r.get("announce_only")),
                "admins_edit_only": bool(r.get("admins_edit_only", 1)),
            }
        )
    return out


def get_conversation_messages(
    conversation_id: int,
    user_id: int,
    before_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Cursor-paged messages (newest first) for a conversation, skipping hidden for user_id."""
    limit = max(1, min(100, limit))
    params: list[Any] = [user_id, conversation_id]
    before_sql = ""
    if before_id is not None:
        before_sql = "AND m.id < ?"
        params.append(before_id)
    params.append(limit)
    rows = _run_query(
        f"""
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name,
               u.avatar_color AS sender_avatar_color, u.avatar_data AS sender_avatar_data
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id = ? AND mh.message_id IS NULL {before_sql}
        ORDER BY m.id DESC
        LIMIT ?
        """,
        tuple(params),
        fetch="all",
    )
    member_ids = get_conversation_member_ids(conversation_id)
    my_rr = get_user_settings(user_id)["read_receipts"]
    nick_map = get_contact_nickname_map(user_id)
    blocked_ids = get_blocked_user_ids(user_id)
    out = []
    for r in rows:
        mid = int(r["id"])
        sid = int(r["sender_id"])
        tick = None
        if sid == user_id:
            tick = get_message_tick_status(mid, user_id, member_ids, allow_read_ticks=my_rr)
        is_del = r["deleted_at"] is not None
        uname = r["sender_username"] or "system"
        dname = r["sender_display_name"] or uname
        out.append(
            {
                "id": mid,
                "conversation_id": int(r["conversation_id"]),
                "sender_id": sid,
                "sender_username": uname,
                "sender_display_name": dname,
                "sender_display_label": nick_map.get(sid) or dname or f"@{uname}",
                "sender_avatar_color": int(r["sender_avatar_color"] or 0),
                "sender_avatar_data": r["sender_avatar_data"],
                "client_msg_id": r["client_msg_id"],
                "kind": r["kind"],
                "text": "This message was deleted" if is_del else r["text"],
                "deleted": is_del,
                "blocked_sender": sid in blocked_ids,
                "reply_to_id": r["reply_to_id"],
                "reply_preview": get_reply_preview(r["reply_to_id"], conversation_id) if r["reply_to_id"] else None,
                "reactions": get_message_reactions(mid, viewer_id=user_id),
                "ts": int(r["ts"]),
                "edited_at": r["edited_at"],
                "tick": tick,
            }
        )
    return out


def update_conversation_member_prefs(
    conversation_id: int,
    user_id: int,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Update pinned, muted_until, archived for a conversation member."""
    cur = get_conversation_for_user(conversation_id, user_id)
    if cur is None:
        raise ValueError("Conversation not found")
    pinned = 1 if bool(updates.get("pinned", cur["pinned"])) else 0
    archived = 1 if bool(updates.get("archived", cur["archived"])) else 0
    muted_until = updates.get("muted_until", cur["muted_until"])
    _run_query(
        """
        UPDATE conversation_members
        SET pinned = ?, archived = ?, muted_until = ?
        WHERE conversation_id = ? AND user_id = ?
        """,
        (pinned, archived, muted_until, conversation_id, user_id),
    )
    updated = get_conversation_for_user(conversation_id, user_id)
    assert updated is not None
    return updated


def search_discoverable_users(query: str, exclude_user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """Search active, discoverable users (min 2 chars, prefix match, exact username first, excludes blockers)."""
    q = query.strip()
    if len(q) < 2:
        return []
    prefix = f"{q}%"
    exact = q.lower()
    rows = _run_query(
        """
        SELECT u.id, u.username, u.display_name, u.avatar_color, u.avatar_data,
               (CASE WHEN ct.contact_user_id IS NOT NULL THEN 1 ELSE 0 END) AS is_contact
        FROM users u
        LEFT JOIN user_settings s ON s.user_id = u.id
        LEFT JOIN contacts ct ON ct.owner_id = ? AND ct.contact_user_id = u.id
        WHERE u.is_active = 1
              AND u.id != ?
              AND COALESCE(s.discoverable, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.blocker_id = u.id AND b.blocked_id = ?)
              AND (LOWER(u.username) LIKE LOWER(?) OR LOWER(u.display_name) LIKE LOWER(?))
        ORDER BY (CASE WHEN u.username_lower = ? THEN 0 ELSE 1 END), u.username_lower ASC
        LIMIT ?
        """,
        (exclude_user_id, exclude_user_id, exclude_user_id, prefix, prefix, exact, limit),
        fetch="all",
    )
    for r in rows:
        r["is_contact"] = bool(r["is_contact"])
    return rows


# --- Phase 14D: Contacts, Nicknames, Blocking & Invite Resolution ---


def is_blocked(blocker_id: int, blocked_id: int) -> bool:
    """Return True if blocker_id has blocked blocked_id."""
    row = _run_query(
        "SELECT 1 FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
        (blocker_id, blocked_id),
        fetch="one",
    )
    return row is not None


def get_blocked_user_ids(blocker_id: int) -> set[int]:
    """Return set of user_ids blocked by blocker_id."""
    rows = _run_query(
        "SELECT blocked_id FROM blocks WHERE blocker_id = ?",
        (blocker_id,),
        fetch="all",
    )
    return {int(r["blocked_id"]) for r in rows}


def get_contact_nickname_map(owner_id: int) -> dict[int, str]:
    """Return {contact_user_id: nickname} for contacts that have a non-empty private nickname."""
    rows = _run_query(
        "SELECT contact_user_id, nickname FROM contacts WHERE owner_id = ? AND nickname IS NOT NULL AND nickname != ''",
        (owner_id,),
        fetch="all",
    )
    return {int(r["contact_user_id"]): str(r["nickname"]) for r in rows}


def list_contacts(owner_id: int) -> list[dict[str, Any]]:
    """Return contacts for owner_id sorted by display_label."""
    rows = _run_query(
        """
        SELECT ct.contact_user_id AS user_id, ct.nickname, ct.created_at,
               u.username, u.display_name, u.about, u.avatar_color, u.avatar_data
        FROM contacts ct
        JOIN users u ON u.id = ct.contact_user_id
        WHERE ct.owner_id = ? AND u.is_active = 1
        """,
        (owner_id,),
        fetch="all",
    )
    out = []
    for r in rows:
        nick = r["nickname"] or ""
        label = nick or r["display_name"] or f"@{r['username']}"
        out.append(
            {
                "user_id": int(r["user_id"]),
                "username": r["username"],
                "display_name": r["display_name"],
                "nickname": nick,
                "display_label": label,
                "about": r["about"],
                "avatar_color": int(r["avatar_color"]),
                "avatar_data": r["avatar_data"],
                "created_at": int(r["created_at"]),
            }
        )
    out.sort(key=lambda x: x["display_label"].lower())
    return out


def add_contact(owner_id: int, contact_user_id: int) -> dict[str, Any]:
    """Add contact_user_id to owner_id's contacts."""
    if owner_id == contact_user_id:
        raise ValueError("Cannot add yourself as a contact.")
    target = get_user_by_id(contact_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("User not found.")
    _run_query(
        """
        INSERT INTO contacts (owner_id, contact_user_id, nickname, created_at)
        VALUES (?, ?, NULL, ?)
        ON CONFLICT(owner_id, contact_user_id) DO NOTHING
        """,
        (owner_id, contact_user_id, int(time.time())),
    )
    return {
        "user_id": target["id"],
        "username": target["username"],
        "display_name": target["display_name"],
        "nickname": "",
        "display_label": target["display_name"] or f"@{target['username']}",
    }


def update_contact_nickname(owner_id: int, contact_user_id: int, nickname: str) -> dict[str, Any]:
    """Set or clear (empty string) a private contact nickname (max 30 chars)."""
    clean = clean_unicode_name(nickname)
    if len(clean) > 30:
        raise ValueError("Nickname must be at most 30 characters.")
    val = clean if clean else None
    cnt = _run_query(
        "UPDATE contacts SET nickname = ? WHERE owner_id = ? AND contact_user_id = ?",
        (val, owner_id, contact_user_id),
        fetch="rowcount",
    )
    if not cnt:
        raise ValueError("Contact not found.")
    target = get_user_by_id(contact_user_id)
    assert target is not None
    return {
        "user_id": contact_user_id,
        "nickname": clean,
        "display_label": clean or target["display_name"] or f"@{target['username']}",
    }


def remove_contact(owner_id: int, contact_user_id: int) -> bool:
    """Remove a contact."""
    cnt = _run_query(
        "DELETE FROM contacts WHERE owner_id = ? AND contact_user_id = ?",
        (owner_id, contact_user_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def add_block(blocker_id: int, blocked_id: int) -> None:
    """Block a user (keeps contacts & chat history intact)."""
    if blocker_id == blocked_id:
        raise ValueError("Cannot block yourself.")
    target = get_user_by_id(blocked_id)
    if target is None:
        raise ValueError("User not found.")
    _run_query(
        """
        INSERT INTO blocks (blocker_id, blocked_id, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT(blocker_id, blocked_id) DO NOTHING
        """,
        (blocker_id, blocked_id, int(time.time())),
    )


def remove_block(blocker_id: int, blocked_id: int) -> bool:
    """Unblock a user."""
    cnt = _run_query(
        "DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
        (blocker_id, blocked_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def list_blocks(blocker_id: int) -> list[dict[str, Any]]:
    """List users blocked by blocker_id."""
    return _run_query(
        """
        SELECT b.blocked_id AS user_id, b.created_at, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM blocks b
        JOIN users u ON u.id = b.blocked_id
        WHERE b.blocker_id = ?
        ORDER BY b.created_at DESC
        """,
        (blocker_id,),
        fetch="all",
    )


def _profile_card(row: dict[str, Any], viewer_id: int) -> dict[str, Any]:
    uid = int(row["id"])
    nick_map = get_contact_nickname_map(viewer_id)
    is_ct = _is_in_contacts(viewer_id, uid)
    return {
        "id": uid,
        "username": row["username"],
        "display_name": row["display_name"],
        "display_label": nick_map.get(uid) or row["display_name"] or f"@{row['username']}",
        "about": row["about"],
        "avatar_color": int(row["avatar_color"]),
        "avatar_data": row["avatar_data"],
        "is_contact": is_ct,
        "is_blocked": is_blocked(viewer_id, uid),
    }


def get_public_profile_by_username(username: str, viewer_id: int) -> dict[str, Any] | None:
    """Resolve username to public profile card, respecting discoverable and blocks."""
    row = _run_query(
        "SELECT * FROM users WHERE username_lower = ? AND is_active = 1",
        (username.strip().lower(),),
        fetch="one",
    )
    if row is None:
        return None
    uid = int(row["id"])
    if is_blocked(uid, viewer_id):
        return None
    if not get_user_settings(uid)["discoverable"] and not _is_in_contacts(viewer_id, uid):
        return None
    return _profile_card(row, viewer_id)


def resolve_invite_code(code: str, viewer_id: int) -> dict[str, Any] | None:
    """Resolve a user invite code to a public profile card (never reveals full_name or secrets)."""
    row = _run_query(
        "SELECT * FROM users WHERE invite_code = ? AND is_active = 1",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        return None
    uid = int(row["id"])
    if is_blocked(uid, viewer_id):
        return None
    return _profile_card(row, viewer_id)


# --- Phase 14C: Edit, Delete, Reply, Reactions & Message Info ---

ALLOWED_REACTION_EMOJIS = ("👍", "❤️", "😂", "😮", "😢", "🙏")


def get_message_by_id(message_id: int) -> dict[str, Any] | None:
    """Return raw message row by id."""
    return _run_query("SELECT * FROM messages WHERE id = ?", (message_id,), fetch="one")


def get_reply_preview(reply_to_id: int | None, conversation_id: int) -> dict[str, Any] | None:
    """Return a compact reply preview (100-char snippet or deleted tombstone)."""
    if not reply_to_id:
        return None
    row = _run_query(
        """
        SELECT m.id, m.text, m.deleted_at, COALESCE(u.display_name, u.username, 'system') AS sender
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        WHERE m.id = ? AND m.conversation_id = ?
        """,
        (int(reply_to_id), conversation_id),
        fetch="one",
    )
    if row is None:
        return None
    is_del = row["deleted_at"] is not None
    return {
        "id": int(row["id"]),
        "sender": row["sender"],
        "text": "This message was deleted" if is_del else str(row["text"])[:100],
        "deleted": is_del,
    }


def edit_conv_message(
    message_id: int,
    user_id: int,
    new_text: str,
    window_minutes: int,
) -> dict[str, Any]:
    """Edit a text message within edit_window_minutes and archive old_text in message_edits."""
    row = get_message_by_id(message_id)
    if row is None:
        raise ValueError("Message not found.")
    if int(row["sender_id"]) != user_id:
        raise ValueError("You can only edit your own messages.")
    if row["kind"] != "text":
        raise ValueError("Only text messages can be edited.")
    if row["deleted_at"] is not None:
        raise ValueError("Cannot edit a deleted message.")
    now = int(time.time())
    if now - int(row["ts"]) > window_minutes * 60:
        raise ValueError("Edit time is over.")
    _run_query(
        "INSERT INTO message_edits (message_id, old_text, edited_at) VALUES (?, ?, ?)",
        (message_id, row["text"], now),
    )
    _run_query(
        "UPDATE messages SET text = ?, edited_at = ? WHERE id = ?",
        (new_text, now, message_id),
    )
    return {
        "id": int(row["id"]),
        "conversation_id": int(row["conversation_id"]),
        "text": new_text,
        "edited_at": now,
    }


def hide_message_for_user(message_id: int, user_id: int) -> int:
    """Hide a message for user_id only ('delete for me'). Returns conversation_id."""
    row = get_message_by_id(message_id)
    if row is None or not is_conversation_member(int(row["conversation_id"]), user_id):
        raise ValueError("Message not found.")
    _run_query(
        """
        INSERT INTO message_hidden (user_id, message_id)
        VALUES (?, ?)
        ON CONFLICT(user_id, message_id) DO NOTHING
        """,
        (user_id, message_id),
    )
    return int(row["conversation_id"])


def delete_message_for_everyone(
    message_id: int,
    actor_user_id: int,
    actor_username: str,
    is_admin_or_mod: bool,
    window_minutes: int,
) -> int:
    """Soft-delete a message for everyone. Returns conversation_id."""
    row = get_message_by_id(message_id)
    if row is None:
        raise ValueError("Message not found.")
    conv_id = int(row["conversation_id"])
    if not is_admin_or_mod:
        if int(row["sender_id"]) != actor_user_id:
            raise ValueError("You can only delete your own messages for everyone.")
        if int(time.time()) - int(row["ts"]) > window_minutes * 60:
            raise ValueError("Delete for everyone time limit has expired.")
    _run_query(
        "UPDATE messages SET deleted_at = ?, deleted_by = ? WHERE id = ?",
        (int(time.time()), actor_username, message_id),
    )
    return conv_id


def get_message_reactions(message_id: int, viewer_id: int | None = None) -> dict[str, Any]:
    """Return {counts: {emoji: count}, mine: emoji|None} for message_id."""
    rows = _run_query(
        "SELECT user_id, emoji FROM reactions WHERE message_id = ?",
        (message_id,),
        fetch="all",
    )
    counts: dict[str, int] = {}
    mine: str | None = None
    for r in rows:
        em = r["emoji"]
        counts[em] = counts.get(em, 0) + 1
        if viewer_id is not None and int(r["user_id"]) == viewer_id:
            mine = em
    return {"counts": counts, "mine": mine}


def toggle_message_reaction(message_id: int, user_id: int, emoji: str) -> tuple[int, dict[str, int]]:
    """Toggle or replace a reaction emoji on message_id. Returns (conversation_id, counts)."""
    if emoji not in ALLOWED_REACTION_EMOJIS:
        raise ValueError("Unsupported reaction emoji.")
    row = get_message_by_id(message_id)
    if row is None or not is_conversation_member(int(row["conversation_id"]), user_id):
        raise ValueError("Message not found.")
    if row["deleted_at"] is not None:
        raise ValueError("Cannot react to a deleted message.")
    existing = _run_query(
        "SELECT emoji FROM reactions WHERE message_id = ? AND user_id = ?",
        (message_id, user_id),
        fetch="one",
    )
    if existing is not None and existing["emoji"] == emoji:
        _run_query(
            "DELETE FROM reactions WHERE message_id = ? AND user_id = ?",
            (message_id, user_id),
        )
    else:
        _run_query(
            """
            INSERT INTO reactions (message_id, user_id, emoji, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(message_id, user_id) DO UPDATE SET
                emoji = EXCLUDED.emoji,
                created_at = EXCLUDED.created_at
            """,
            (message_id, user_id, emoji, int(time.time())),
        )
    info = get_message_reactions(message_id)
    return int(row["conversation_id"]), info["counts"]


def get_message_delivery_info(message_id: int, requester_id: int) -> dict[str, Any] | None:
    """Return sent/delivered/read info for sender only."""
    row = get_message_by_id(message_id)
    if row is None or int(row["sender_id"]) != requester_id:
        return None
    conv = _run_query("SELECT type FROM conversations WHERE id = ?", (int(row["conversation_id"]),), fetch="one")
    conv_type = conv["type"] if conv else "group"
    members = _run_query(
        """
        SELECT cm.user_id, u.username, u.display_name, mr.delivered_at, mr.read_at
        FROM conversation_members cm
        JOIN users u ON u.id = cm.user_id
        LEFT JOIN message_receipts mr ON mr.message_id = ? AND mr.user_id = cm.user_id
        WHERE cm.conversation_id = ? AND cm.user_id != ?
        ORDER BY u.username_lower ASC
        """,
        (message_id, int(row["conversation_id"]), requester_id),
        fetch="all",
    )
    member_list = [
        {
            "user_id": int(m["user_id"]),
            "username": m["username"],
            "display_name": m["display_name"],
            "delivered_at": m["delivered_at"],
            "read_at": m["read_at"],
        }
        for m in members
    ]
    delivered_at = member_list[0]["delivered_at"] if (conv_type == "dm" and member_list) else None
    read_at = member_list[0]["read_at"] if (conv_type == "dm" and member_list) else None
    return {
        "id": int(row["id"]),
        "type": conv_type,
        "sent_at": int(row["ts"]),
        "edited_at": row["edited_at"],
        "delivered_at": delivered_at,
        "read_at": read_at,
        "members": member_list,
    }


# --- Phase 14E: Groups ---


def _can_invite_user(actor_id: int, target_id: int) -> bool:
    if actor_id == target_id:
        return False
    target = get_user_by_id(target_id)
    if target is None or not target["is_active"]:
        return False
    if _is_blocked_between(actor_id, target_id):
        return False
    t_set = get_user_settings(target_id)
    if t_set["who_can_message"] == "contacts" and not _is_in_contacts(target_id, actor_id):
        return False
    return True


def create_group_conversation(
    creator_id: int,
    name: str,
    description: str = "",
    member_ids: list[int] | None = None,
    avatar_color: int = 0,
) -> dict[str, Any]:
    """Create a group conversation, add eligible members, and save creation system message."""
    clean_name = clean_unicode_name(name)
    if len(clean_name) < 1 or len(clean_name) > 40:
        raise ValueError("Group name must be 1 to 40 characters.")
    clean_desc = clean_unicode_name(description)[:200]
    color = max(0, min(9, int(avatar_color or 0)))
    max_members = int(get_setting("max_group_members"))

    now = int(time.time())
    inv = _gen_invite_code()
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code, announce_only, admins_edit_only)
            VALUES ('group', ?, ?, ?, ?, ?, ?, 0, 1)
            RETURNING id
            """,
            (clean_name, clean_desc, color, creator_id, now, inv),
            fetch="one",
        )
        gid = int(r["id"])
    else:
        gid = int(
            _run_query(
                """
                INSERT INTO conversations (type, name, description, avatar_color, created_by, created_at, invite_code, announce_only, admins_edit_only)
                VALUES ('group', ?, ?, ?, ?, ?, ?, 0, 1)
                """,
                (clean_name, clean_desc, color, creator_id, now, inv),
                fetch="lastrowid",
            )
            or 0
        )

    add_conversation_member(gid, creator_id, role="admin")
    added = [creator_id]
    skipped: list[int] = []
    for mid in member_ids or []:
        if mid == creator_id or mid in added:
            continue
        if len(added) >= max_members or not _can_invite_user(creator_id, int(mid)):
            skipped.append(int(mid))
            continue
        add_conversation_member(gid, int(mid), role="member")
        added.append(int(mid))

    creator = get_user_by_id(creator_id)
    cname = creator["display_name"] if creator else "Someone"
    save_conv_message(
        gid,
        creator_id,
        f"sys-create-{gid}-{now}",
        f"{cname} created the group",
        kind="system",
        ts=now,
    )
    ensure_room_meta(clean_name, creator["username"] if creator else "system")
    return {"group": get_group_details(gid, creator_id), "added": added, "skipped": skipped}


def get_group_details(
    group_id: int, viewer_id: int, online_user_ids: set[int] | None = None
) -> dict[str, Any] | None:
    """Return group metadata and member list if viewer_id is a member."""
    conv = get_conversation_for_user(group_id, viewer_id)
    if conv is None or conv["type"] != "group":
        return None
    online_set = online_user_ids or set()
    nick_map = get_contact_nickname_map(viewer_id)
    rows = _run_query(
        """
        SELECT cm.user_id, cm.role, cm.joined_at, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM conversation_members cm
        JOIN users u ON u.id = cm.user_id
        WHERE cm.conversation_id = ? AND u.is_active = 1
        ORDER BY (CASE WHEN cm.role = 'admin' THEN 0 ELSE 1 END), cm.joined_at ASC
        """,
        (group_id,),
        fetch="all",
    )
    members = []
    for r in rows:
        uid = int(r["user_id"])
        vis = can_see_presence(viewer_id, uid)
        members.append(
            {
                "user_id": uid,
                "username": r["username"],
                "display_name": r["display_name"],
                "display_label": nick_map.get(uid) or r["display_name"] or f"@{r['username']}",
                "role": r["role"],
                "avatar_color": int(r["avatar_color"]),
                "avatar_data": r["avatar_data"],
                "online": (uid in online_set) if vis else False,
            }
        )
    return {
        "id": int(conv["id"]),
        "type": "group",
        "name": conv["name"],
        "description": conv["description"],
        "avatar_color": int(conv["avatar_color"]),
        "invite_code": conv["invite_code"],
        "my_role": conv["my_role"],
        "announce_only": bool(conv.get("announce_only")),
        "admins_edit_only": bool(conv.get("admins_edit_only", 1)),
        "members": members,
    }


def update_group_info(group_id: int, actor_id: int, updates: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Update group name, description, avatar_color, announce_only, admins_edit_only."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    is_g_admin = conv["my_role"] == "admin"
    admins_edit_only = bool(conv.get("admins_edit_only", 1))
    if admins_edit_only and not is_g_admin:
        raise ValueError("Only group admins can edit group info.")

    new_name = conv["name"]
    new_desc = conv["description"]
    new_color = int(conv["avatar_color"])
    new_ann = 1 if bool(conv.get("announce_only")) else 0
    new_aeo = 1 if admins_edit_only else 0
    sys_text = None

    if "name" in updates and updates["name"] is not None:
        clean = clean_unicode_name(updates["name"])
        if len(clean) < 1 or len(clean) > 40:
            raise ValueError("Group name must be 1 to 40 characters.")
        if clean != new_name:
            new_name = clean
            actor = get_user_by_id(actor_id)
            aname = actor["display_name"] if actor else "Someone"
            sys_text = f"{aname} changed the group name to {new_name}"
    if "description" in updates and updates["description"] is not None:
        new_desc = clean_unicode_name(updates["description"])[:200]
    if "avatar_color" in updates and updates["avatar_color"] is not None:
        new_color = max(0, min(9, int(updates["avatar_color"])))
    if "announce_only" in updates and updates["announce_only"] is not None:
        if not is_g_admin:
            raise ValueError("Only group admins can change announcement mode.")
        new_ann = 1 if bool(updates["announce_only"]) else 0
    if "admins_edit_only" in updates and updates["admins_edit_only"] is not None:
        if not is_g_admin:
            raise ValueError("Only group admins can change edit permissions.")
        new_aeo = 1 if bool(updates["admins_edit_only"]) else 0

    _run_query(
        """
        UPDATE conversations
        SET name = ?, description = ?, avatar_color = ?, announce_only = ?, admins_edit_only = ?
        WHERE id = ?
        """,
        (new_name, new_desc, new_color, new_ann, new_aeo, group_id),
    )
    if sys_text:
        save_conv_message(
            group_id,
            actor_id,
            f"sys-rename-{group_id}-{int(time.time())}-{secrets.token_hex(3)}",
            sys_text,
            kind="system",
        )
    return get_group_details(group_id, actor_id) or {}, sys_text


def add_group_members(group_id: int, actor_id: int, user_ids: list[int]) -> tuple[list[int], list[int], list[str]]:
    """Add members to a group (group admins only). Returns (added_ids, skipped_ids, sys_texts)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can add members.")

    max_members = int(get_setting("max_group_members"))
    current = set(get_conversation_member_ids(group_id))
    actor = get_user_by_id(actor_id)
    aname = actor["display_name"] if actor else "Someone"

    added: list[int] = []
    skipped: list[int] = []
    sys_texts: list[str] = []
    for raw_uid in user_ids:
        uid = int(raw_uid)
        if uid in current:
            continue
        if len(current) + len(added) >= max_members or not _can_invite_user(actor_id, uid):
            skipped.append(uid)
            continue
        add_conversation_member(group_id, uid, role="member")
        added.append(uid)
        tu = get_user_by_id(uid)
        tname = tu["display_name"] if tu else "someone"
        st = f"{aname} added {tname}"
        sys_texts.append(st)
        save_conv_message(
            group_id,
            actor_id,
            f"sys-add-{group_id}-{uid}-{int(time.time())}-{secrets.token_hex(2)}",
            st,
            kind="system",
        )
    return added, skipped, sys_texts


def remove_group_member(group_id: int, actor_id: int, target_user_id: int) -> tuple[str, int | None]:
    """Remove a member or leave a group. Auto-promotes longest member if last admin leaves."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if actor_id != target_user_id and conv["my_role"] != "admin":
        raise ValueError("Only group admins can remove other members.")
    if not is_conversation_member(group_id, target_user_id):
        raise ValueError("User is not a member of this group.")

    _run_query(
        "DELETE FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (group_id, target_user_id),
    )

    promoted_id: int | None = None
    remaining_admins = _run_query(
        "SELECT user_id FROM conversation_members WHERE conversation_id = ? AND role = 'admin'",
        (group_id,),
        fetch="all",
    )
    if not remaining_admins:
        oldest = _run_query(
            "SELECT user_id FROM conversation_members WHERE conversation_id = ? ORDER BY joined_at ASC LIMIT 1",
            (group_id,),
            fetch="one",
        )
        if oldest is not None:
            promoted_id = int(oldest["user_id"])
            _run_query(
                "UPDATE conversation_members SET role = 'admin' WHERE conversation_id = ? AND user_id = ?",
                (group_id, promoted_id),
            )

    target_u = get_user_by_id(target_user_id)
    tname = target_u["display_name"] if target_u else "Someone"
    if actor_id == target_user_id:
        sys_text = f"{tname} left"
    else:
        actor_u = get_user_by_id(actor_id)
        aname = actor_u["display_name"] if actor_u else "Admin"
        sys_text = f"{aname} removed {tname}"
    save_conv_message(
        group_id,
        actor_id,
        f"sys-rem-{group_id}-{target_user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        sys_text,
        kind="system",
    )
    return sys_text, promoted_id


def set_group_member_role(group_id: int, actor_id: int, target_user_id: int, role: str) -> None:
    """Promote or demote a group member (group admins only; keeps at least one admin)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can change member roles.")
    if not is_conversation_member(group_id, target_user_id):
        raise ValueError("User is not a member of this group.")
    if role not in {"admin", "member"}:
        raise ValueError("Invalid role.")
    if role == "member":
        admins = _run_query(
            "SELECT user_id FROM conversation_members WHERE conversation_id = ? AND role = 'admin'",
            (group_id,),
            fetch="all",
        )
        if len(admins) <= 1 and any(int(a["user_id"]) == target_user_id for a in admins):
            raise ValueError("Group must keep at least one admin.")
    _run_query(
        "UPDATE conversation_members SET role = ? WHERE conversation_id = ? AND user_id = ?",
        (role, group_id, target_user_id),
    )


def regenerate_group_invite(group_id: int, actor_id: int) -> str:
    """Regenerate invite_code for a group (group admins only)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if conv["my_role"] != "admin":
        raise ValueError("Only group admins can regenerate the invite link.")
    code = _gen_invite_code()
    _run_query("UPDATE conversations SET invite_code = ? WHERE id = ?", (code, group_id))
    return code


def get_group_by_invite(code: str) -> dict[str, Any] | None:
    """Return public group preview for an invite code."""
    row = _run_query(
        "SELECT id, name, description, avatar_color, invite_code FROM conversations WHERE type = 'group' AND invite_code = ?",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        return None
    members = get_conversation_member_ids(int(row["id"]))
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "avatar_color": int(row["avatar_color"]),
        "invite_code": row["invite_code"],
        "member_count": len(members),
    }


def join_group_by_invite(code: str, user_id: int) -> tuple[dict[str, Any], bool]:
    """Join a group via invite code. Returns (group_details, newly_joined)."""
    row = _run_query(
        "SELECT id, name FROM conversations WHERE type = 'group' AND invite_code = ?",
        (code.strip(),),
        fetch="one",
    )
    if row is None:
        raise ValueError("Invalid group invite link.")
    gid = int(row["id"])
    if is_conversation_member(gid, user_id):
        return get_group_details(gid, user_id) or {}, False

    meta = get_room_meta(row["name"])
    if meta and meta["locked"]:
        raise ValueError("This group is locked by site admin.")
    max_members = int(get_setting("max_group_members"))
    if meta and meta["max_users"] > 0:
        max_members = min(max_members, int(meta["max_users"]))
    members = get_conversation_member_ids(gid)
    if len(members) >= max_members:
        raise ValueError("This group is full.")

    add_conversation_member(gid, user_id, role="member")
    u = get_user_by_id(user_id)
    uname = u["display_name"] if u else "Someone"
    save_conv_message(
        gid,
        user_id,
        f"sys-join-{gid}-{user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        f"{uname} joined via invite link",
        kind="system",
    )
    return get_group_details(gid, user_id) or {}, True


def list_registered_users(q: str = "", online_user_ids: set[int] | None = None) -> list[dict[str, Any]]:
    """List registered user accounts for the Admin Panel."""
    online_set = online_user_ids or set()
    clean_q = q.strip()
    if clean_q:
        like = f"%{clean_q}%"
        rows = _run_query(
            """
            SELECT id, username, display_name, full_name, role, is_active, created_at, last_seen_at
            FROM users
            WHERE LOWER(username) LIKE LOWER(?) OR LOWER(display_name) LIKE LOWER(?)
            ORDER BY id DESC
            LIMIT 200
            """,
            (like, like),
            fetch="all",
        )
    else:
        rows = _run_query(
            """
            SELECT id, username, display_name, full_name, role, is_active, created_at, last_seen_at
            FROM users
            ORDER BY id DESC
            LIMIT 200
            """,
            fetch="all",
        )
    out = []
    for r in rows:
        uid = int(r["id"])
        out.append(
            {
                "id": uid,
                "username": r["username"],
                "display_name": r["display_name"],
                "full_name": r["full_name"],
                "role": r["role"],
                "is_active": bool(r["is_active"]),
                "is_banned": is_banned(r["username"]) or is_banned(f"uid:{uid}"),
                "created_at": int(r["created_at"]),
                "last_seen_at": int(r["last_seen_at"]),
                "online": uid in online_set,
            }
        )
    return out


def admin_delete_user_account(user_id: int) -> dict[str, Any] | None:
    """Admin-initiated soft-delete & anonymization of a user account."""
    row = _run_query("SELECT * FROM users WHERE id = ?", (user_id,), fetch="one")
    if row is None:
        return None
    old_username = row["username"]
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
    return {"id": user_id, "username": old_username}

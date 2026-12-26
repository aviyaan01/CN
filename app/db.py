"""Database persistence for NetChat (Turso/libSQL, Postgres, and local SQLite fallback).

Uses libsql_client when TURSO_DATABASE_URL is configured, psycopg_pool.ConnectionPool
when DATABASE_URL starts with "postgres", and otherwise falls back to local SQLite
(DB_PATH). Never logs connection URLs or auth tokens.
"""

import atexit
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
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
    MAX_UPLOAD_MB,
    RATE_BURST,
    RATE_LIMIT_PER_SEC,
    REQUIRE_E2EE_FOR_DM,
    TURSO_AUTH_TOKEN,
    TURSO_DATABASE_URL,
)

_db_lock = threading.Lock()
_pg_pool: Any = None
_pg_pool_url: str | None = None
_pg_pool_lock = threading.Lock()
_turso_client: Any = None
_turso_config_key: tuple[str, str] | None = None
_turso_lock = threading.Lock()


def _use_turso() -> bool:
    """Return True when configured with a Turso/libSQL TURSO_DATABASE_URL."""
    return bool(TURSO_DATABASE_URL.strip())


def _use_postgres() -> bool:
    """Return True when configured with a PostgreSQL DATABASE_URL (and not Turso)."""
    return (not _use_turso()) and DATABASE_URL.startswith("postgres")


def _sql(query: str) -> str:
    """Adapt SQLite '?' placeholders to '%s' when running on PostgreSQL."""
    return query.replace("?", "%s") if _use_postgres() else query


def _get_pg_pool():
    """Lazily create and return the psycopg ConnectionPool for external Postgres."""
    global _pg_pool, _pg_pool_url
    url = DATABASE_URL.strip()
    with _pg_pool_lock:
        if _pg_pool is not None and _pg_pool_url == url:
            return _pg_pool
        if _pg_pool is not None:
            try:
                _pg_pool.close()
            except Exception:
                pass
            _pg_pool = None
            _pg_pool_url = None
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        conn_kwargs: dict[str, Any] = {"row_factory": dict_row}
        url_lower = url.lower()
        if "sslmode=" not in url_lower:
            conn_kwargs["sslmode"] = "require"
        if "connect_timeout=" not in url_lower:
            conn_kwargs["connect_timeout"] = 10

        _pg_pool = ConnectionPool(
            conninfo=url,
            min_size=1,
            max_size=5,
            timeout=10.0,
            max_idle=300.0,
            max_lifetime=1800.0,
            reconnect_timeout=15.0,
            open=True,
            check=ConnectionPool.check_connection,
            kwargs=conn_kwargs,
        )
        _pg_pool_url = url
        return _pg_pool


def _reset_pg_pool() -> None:
    """Close and clear the Postgres connection pool safely."""
    global _pg_pool, _pg_pool_url
    with _pg_pool_lock:
        if _pg_pool is not None:
            try:
                _pg_pool.close()
            except Exception:
                pass
            _pg_pool = None
        _pg_pool_url = None


@atexit.register
def _close_pg_pool() -> None:
    """Close the Postgres connection pool cleanly before interpreter shutdown."""
    _reset_pg_pool()


def _close_client_safely(client: Any) -> None:
    """Close a libsql_client ClientSync instance without raising."""
    if client is None:
        return
    try:
        client.close()
    except Exception:
        pass


def _get_turso_client():
    """Lazily create and return a synchronous libsql_client ClientSync for Turso."""
    global _turso_client, _turso_config_key
    url = TURSO_DATABASE_URL.strip()
    token = TURSO_AUTH_TOKEN.strip()
    key = (url, token)
    with _turso_lock:
        if (
            _turso_client is not None
            and _turso_config_key == key
            and not getattr(_turso_client, "closed", False)
        ):
            return _turso_client
        if _turso_client is not None:
            _close_client_safely(_turso_client)
            _turso_client = None
        import libsql_client

        _turso_client = libsql_client.create_client_sync(
            url,
            auth_token=token or None,
        )
        _turso_config_key = key
        return _turso_client


def _reset_turso_client(expected_client: Any = None) -> None:
    """Close and clear the cached Turso client so the next query reconnects."""
    global _turso_client, _turso_config_key
    with _turso_lock:
        if expected_client is not None and _turso_client is not expected_client:
            return
        _close_client_safely(_turso_client)
        _turso_client = None
        _turso_config_key = None


@atexit.register
def _close_turso_client() -> None:
    """Close the Turso client cleanly before interpreter shutdown."""
    _reset_turso_client()


def _is_retryable_turso_error(exc: BaseException) -> bool:
    """Return True for transient Turso/libSQL transport or closed-client errors."""
    code = str(getattr(exc, "code", "") or "")
    if code.startswith(("SQLITE", "SQL_")):
        return False
    if code in {"CLIENT_CLOSED", "HRANA_CLOSED_ERROR"} or "WS" in code:
        return True
    if isinstance(exc, (OSError, TimeoutError)):
        return True
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    return "ClientError" in mro_names


def _turso_result_to_value(res: Any, fetch: str) -> Any:
    """Convert a libsql_client ResultSet to the dict/scalar shape expected by callers."""
    if fetch == "one":
        if not res.rows:
            return None
        return dict(zip(res.columns, res.rows[0].astuple()))
    if fetch == "all":
        cols = res.columns
        return [dict(zip(cols, row.astuple())) for row in res.rows]
    if fetch == "rowcount":
        return res.rows_affected
    if fetch == "lastrowid":
        return res.last_insert_rowid
    return None


_sqlite_conn: sqlite3.Connection | None = None
_sqlite_conn_path: str | None = None


def _connect_sqlite() -> sqlite3.Connection:
    """Open a SQLite connection tuned for WAL concurrency and row dict access."""
    conn = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA temp_store=MEMORY")
    except sqlite3.Error:
        pass
    return conn


def _get_sqlite_conn() -> sqlite3.Connection:
    """Return a reusable singleton SQLite connection keyed by resolved DB_PATH.

    Caller must hold `_db_lock`. Automatically swaps and closes the previous
    connection when DB_PATH changes (e.g. during isolated pytest runs).
    """
    global _sqlite_conn, _sqlite_conn_path
    resolved = str(Path(DB_PATH).resolve()) if DB_PATH and DB_PATH != ":memory:" else DB_PATH
    if _sqlite_conn is not None and _sqlite_conn_path == resolved:
        return _sqlite_conn
    if _sqlite_conn is not None:
        try:
            _sqlite_conn.close()
        except Exception:
            pass
        _sqlite_conn = None
        _sqlite_conn_path = None
    _sqlite_conn = _connect_sqlite()
    _sqlite_conn_path = resolved
    return _sqlite_conn


def _reset_sqlite_conn() -> None:
    """Close and clear the cached SQLite connection safely."""
    global _sqlite_conn, _sqlite_conn_path
    with _db_lock:
        if _sqlite_conn is not None:
            try:
                _sqlite_conn.close()
            except Exception:
                pass
            _sqlite_conn = None
        _sqlite_conn_path = None


@atexit.register
def _close_sqlite_conn() -> None:
    """Close the singleton SQLite connection cleanly before shutdown."""
    _reset_sqlite_conn()


def close_connections() -> None:
    """Gracefully close all active DB pools/clients (called in FastAPI lifespan shutdown)."""
    _reset_pg_pool()
    _reset_turso_client()
    _reset_sqlite_conn()


def _run_query(
    query: str,
    params: tuple[Any, ...] = (),
    *,
    fetch: str = "none",
) -> Any:
    """Execute a query on Turso/libSQL, Postgres (with retry), or local SQLite."""
    sql = _sql(query)
    if _use_turso():
        arg_list = list(params)
        for attempt in range(2):
            client = _get_turso_client()
            try:
                res = client.execute(sql, arg_list)
                return _turso_result_to_value(res, fetch)
            except Exception as exc:
                if attempt == 0 and _is_retryable_turso_error(exc):
                    _reset_turso_client(client)
                    continue
                raise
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
            for attempt in range(2):
                conn = _get_sqlite_conn()
                try:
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
                except sqlite3.ProgrammingError as exc:
                    if attempt == 0 and "closed" in str(exc).lower():
                        global _sqlite_conn, _sqlite_conn_path
                        try:
                            conn.close()
                        except Exception:
                            pass
                        _sqlite_conn = None
                        _sqlite_conn_path = None
                        continue
                    raise


def _init_schema(exec_fn: Any, *, is_postgres: bool) -> None:
    """Execute idempotent schema creation and column migrations via `exec_fn`."""
    int_type = "BIGINT" if is_postgres else "INTEGER"
    pk_type = "BIGSERIAL PRIMARY KEY" if is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"

    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS bans (
            nickname TEXT PRIMARY KEY,
            banned_at {int_type} NOT NULL,
            banned_by TEXT NOT NULL,
            last_addr TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            expires_at {int_type},
            banned_by_role TEXT NOT NULL DEFAULT 'admin'
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS mutes (
            nickname TEXT PRIMARY KEY,
            until_ts {int_type} NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            muted_by TEXT NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS conversations (
            id {pk_type},
            type TEXT NOT NULL,
            dm_key TEXT UNIQUE,
            name TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            avatar_color INTEGER NOT NULL DEFAULT 0,
            created_by {int_type} NOT NULL DEFAULT 0,
            created_at {int_type} NOT NULL,
            invite_code TEXT UNIQUE,
            last_message_id {int_type}
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS conversation_members (
            conversation_id {int_type} NOT NULL,
            user_id {int_type} NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            joined_at {int_type} NOT NULL,
            last_read_message_id {int_type} NOT NULL DEFAULT 0,
            muted_until {int_type},
            pinned INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (conversation_id, user_id)
        )
        """
    )

    if is_postgres:
        has_msg_tbl = exec_fn("SELECT to_regclass('messages') AS reg", fetch="one")
        has_conv = exec_fn(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'messages' AND column_name = 'conversation_id'",
            fetch="one",
        )
        if has_msg_tbl and has_msg_tbl.get("reg") and has_conv is None:
            exec_fn("DROP TABLE IF EXISTS messages")
    else:
        msg_cols = exec_fn("PRAGMA table_info(messages)", fetch="all")
        if msg_cols and not any(c["name"] == "conversation_id" for c in msg_cols):
            exec_fn("DROP TABLE IF EXISTS messages")

    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS messages (
            id {pk_type},
            conversation_id {int_type} NOT NULL,
            sender_id {int_type} NOT NULL,
            client_msg_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'text',
            text TEXT,
            reply_to_id {int_type},
            ts {int_type} NOT NULL,
            edited_at {int_type},
            deleted_at {int_type},
            deleted_by TEXT NOT NULL DEFAULT '',
            UNIQUE (sender_id, client_msg_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS message_receipts (
            message_id {int_type} NOT NULL,
            user_id {int_type} NOT NULL,
            delivered_at {int_type},
            read_at {int_type},
            PRIMARY KEY (message_id, user_id)
        )
        """
    )
    exec_fn(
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
    exec_fn(
        """
        INSERT INTO rooms_meta (name, topic, locked, read_only, max_users, created_by, created_at)
        VALUES (?, '', 0, 0, 0, 'system', ?)
        ON CONFLICT(name) DO NOTHING
        """,
        ("general", int(time.time())),
    )
    exec_fn(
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
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS word_filter (
            word TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            added_by TEXT NOT NULL,
            ts {int_type} NOT NULL
        )
        """
    )
    exec_fn(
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
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS audit_log (
            id {pk_type},
            ts {int_type} NOT NULL,
            actor_role TEXT NOT NULL,
            actor_label TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT NOT NULL,
            detail TEXT NOT NULL,
            ip TEXT NOT NULL
        )
        """
    )
    exec_fn("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (ts DESC)")
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            updated_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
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
    exec_fn(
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
    exec_fn(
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
    exec_fn(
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
    exec_fn("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_sessions_token_hash ON sessions (token_hash)")
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS message_hidden (
            user_id {int_type} NOT NULL,
            message_id {int_type} NOT NULL,
            PRIMARY KEY (user_id, message_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS message_edits (
            id {pk_type},
            message_id {int_type} NOT NULL,
            old_text TEXT NOT NULL,
            edited_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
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
    exec_fn(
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
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS blocks (
            blocker_id {int_type} NOT NULL,
            blocked_id {int_type} NOT NULL,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (blocker_id, blocked_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS relationships (
            user_id {int_type} NOT NULL,
            target_user_id {int_type} NOT NULL,
            status TEXT NOT NULL,
            created_at {int_type} NOT NULL,
            updated_at {int_type} NOT NULL,
            PRIMARY KEY (user_id, target_user_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS restricted_users (
            owner_id {int_type} NOT NULL,
            target_user_id {int_type} NOT NULL,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (owner_id, target_user_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_reports (
            id {pk_type},
            reporter_id {int_type} NOT NULL,
            target_user_id {int_type},
            conversation_id {int_type},
            message_id {int_type},
            reason TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at {int_type} NOT NULL,
            reviewed_by TEXT,
            reviewed_at {int_type}
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_keys (
            id {pk_type},
            user_id {int_type} NOT NULL,
            device_id TEXT NOT NULL DEFAULT 'primary',
            public_key TEXT NOT NULL,
            key_id TEXT NOT NULL,
            created_at {int_type} NOT NULL,
            revoked_at {int_type},
            backup_blob TEXT,
            backup_salt TEXT,
            backup_iterations INTEGER
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS server_secrets (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS message_attachments (
            id {pk_type},
            conversation_id {int_type} NOT NULL,
            message_id {int_type},
            file_id TEXT NOT NULL UNIQUE,
            uploader_id {int_type},
            media_type TEXT NOT NULL DEFAULT 'file',
            is_hd INTEGER NOT NULL DEFAULT 0,
            duration_ms {int_type},
            waveform_json TEXT,
            album_name TEXT,
            width INTEGER,
            height INTEGER,
            thumb TEXT,
            name TEXT NOT NULL DEFAULT '',
            mime TEXT NOT NULL DEFAULT 'application/octet-stream',
            size {int_type} NOT NULL DEFAULT 0,
            created_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS shared_albums (
            id {pk_type},
            conversation_id {int_type} NOT NULL,
            album_name TEXT NOT NULL,
            created_by {int_type} NOT NULL,
            created_at {int_type} NOT NULL,
            UNIQUE (conversation_id, album_name)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS shared_album_items (
            album_id {int_type} NOT NULL,
            attachment_id TEXT NOT NULL,
            added_by {int_type} NOT NULL,
            added_at {int_type} NOT NULL,
            PRIMARY KEY (album_id, attachment_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS polls (
            id {pk_type},
            conversation_id {int_type} NOT NULL,
            message_id {int_type},
            creator_id {int_type} NOT NULL,
            question TEXT NOT NULL,
            allow_multiple INTEGER NOT NULL DEFAULT 0,
            created_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS poll_options (
            id {pk_type},
            poll_id {int_type} NOT NULL,
            label TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS poll_votes (
            poll_id {int_type} NOT NULL,
            option_id {int_type} NOT NULL,
            user_id {int_type} NOT NULL,
            created_at {int_type} NOT NULL,
            PRIMARY KEY (poll_id, option_id, user_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS link_previews (
            url_hash TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            image_url TEXT,
            domain TEXT NOT NULL DEFAULT '',
            fetched_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS calls (
            id {pk_type},
            conversation_id {int_type} NOT NULL,
            initiator_id {int_type} NOT NULL,
            call_type TEXT NOT NULL DEFAULT 'audio',
            status TEXT NOT NULL DEFAULT 'ringing',
            started_at {int_type} NOT NULL,
            answered_at {int_type},
            ended_at {int_type},
            duration_sec {int_type} NOT NULL DEFAULT 0
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS stories (
            id {pk_type},
            author_id {int_type} NOT NULL,
            media_type TEXT NOT NULL DEFAULT 'text',
            media_url TEXT,
            caption TEXT NOT NULL DEFAULT '',
            bg_style TEXT NOT NULL DEFAULT 'gradient_blue',
            music_label TEXT NOT NULL DEFAULT '',
            created_at {int_type} NOT NULL,
            expires_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS story_views (
            story_id {int_type} NOT NULL,
            viewer_id {int_type} NOT NULL,
            viewed_at {int_type} NOT NULL,
            PRIMARY KEY (story_id, viewer_id)
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_notes (
            user_id {int_type} PRIMARY KEY,
            content TEXT NOT NULL,
            created_at {int_type} NOT NULL,
            expires_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_key_backups (
            user_id {int_type} PRIMARY KEY,
            backup_version INTEGER NOT NULL DEFAULT 1,
            kdf_salt_b64 TEXT NOT NULL,
            kdf_iterations {int_type} NOT NULL,
            iv_b64 TEXT NOT NULL,
            ciphertext_b64 TEXT NOT NULL,
            key_fingerprint TEXT NOT NULL DEFAULT '',
            backup_type TEXT NOT NULL DEFAULT 'pin',
            updated_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_devices (
            id {pk_type},
            user_id {int_type} NOT NULL,
            platform TEXT NOT NULL DEFAULT 'web',
            device_name TEXT NOT NULL DEFAULT 'Web Browser',
            push_token TEXT,
            identity_pub_key TEXT,
            is_revoked INTEGER NOT NULL DEFAULT 0,
            last_active_at {int_type} NOT NULL,
            created_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_totp (
            user_id {int_type} PRIMARY KEY,
            secret TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            created_at {int_type} NOT NULL,
            enabled_at {int_type}
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS user_recovery_codes (
            id {pk_type},
            user_id {int_type} NOT NULL,
            code_hash TEXT NOT NULL,
            used_at {int_type},
            created_at {int_type} NOT NULL
        )
        """
    )
    exec_fn(
        f"""
        CREATE TABLE IF NOT EXISTS totp_challenges (
            token_hash TEXT PRIMARY KEY,
            user_id {int_type} NOT NULL,
            expires_at {int_type} NOT NULL,
            used_at {int_type}
        )
        """
    )

    existing_cols: set[tuple[str, str]] | None = None
    if is_postgres:
        col_rows = exec_fn(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()",
            fetch="all",
        )
        existing_cols = {(r["table_name"], r["column_name"]) for r in col_rows}

    def _migrate_col(table: str, column: str, col_def: str) -> None:
        _ensure_column(table, column, col_def, existing_cols=existing_cols, exec_fn=exec_fn)

    _migrate_col("bans", "reason", "TEXT NOT NULL DEFAULT ''")
    _migrate_col("bans", "expires_at", int_type)
    _migrate_col("bans", "banned_by_role", "TEXT NOT NULL DEFAULT 'admin'")
    _migrate_col("conversations", "announce_only", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("conversations", "admins_edit_only", "INTEGER NOT NULL DEFAULT 1")
    _migrate_col("conversations", "theme_id", "TEXT NOT NULL DEFAULT 'default_blue'")
    _migrate_col("conversations", "quick_emoji", "TEXT NOT NULL DEFAULT '👍'")
    _migrate_col("conversations", "avatar_url", "TEXT")
    _migrate_col("conversations", "vanish_mode", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("conversations", "disappearing_sec", int_type)
    _migrate_col("conversation_members", "nickname", "TEXT")
    _migrate_col("conversation_members", "is_unread_marked", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("conversation_members", "is_request", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("conversation_members", "deleted_before_id", int_type)
    _migrate_col("conversation_members", "thread_deleted_at", int_type)
    # Phase A: idempotent migrations for conversation-aware files & attachments
    _migrate_col("files", "conversation_id", int_type)
    _migrate_col("files", "message_id", int_type)
    _migrate_col("files", "uploader_id", int_type)
    _migrate_col("files", "mime", "TEXT NOT NULL DEFAULT 'application/octet-stream'")
    _migrate_col("files", "sha256", "TEXT NOT NULL DEFAULT ''")
    _migrate_col("files", "kind", "TEXT NOT NULL DEFAULT 'file'")
    _migrate_col("files", "duration", "REAL")
    _migrate_col("files", "width", "INTEGER")
    _migrate_col("files", "height", "INTEGER")
    _migrate_col("files", "thumb", "TEXT")
    _migrate_col("files", "created_at", int_type)
    _migrate_col("files", "deleted_at", int_type)
    _migrate_col("messages", "attachment_json", "TEXT")
    # Phase B: E2EE user keys, message envelope columns, and report evidence
    _migrate_col("messages", "e2ee", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("messages", "envelope", "TEXT")
    _migrate_col("messages", "key_id", "TEXT")
    _migrate_col("messages", "forwarded_from_id", int_type)
    _migrate_col("messages", "pinned_at", int_type)
    _migrate_col("messages", "pinned_by", int_type)
    _migrate_col("messages", "deleted_for_all_at", int_type)
    _migrate_col("messages", "mentions_json", "TEXT")
    _migrate_col("messages", "metadata_json", "TEXT")
    _migrate_col("messages", "is_vanish", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("messages", "expires_at", int_type)
    _migrate_col("files", "is_hd", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("files", "duration_ms", int_type)
    _migrate_col("files", "waveform_json", "TEXT")
    _migrate_col("user_settings", "show_active", "INTEGER NOT NULL DEFAULT 1")
    _migrate_col("user_settings", "app_lock_hash", "TEXT")
    _migrate_col("user_settings", "app_lock_timeout_sec", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("reports", "is_e2ee", "INTEGER NOT NULL DEFAULT 0")
    _migrate_col("reports", "evidence", "TEXT")

    if is_postgres:
        nullable_row = exec_fn(
            "SELECT is_nullable FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'messages' AND column_name = 'text'",
            fetch="one",
        )
        if nullable_row and nullable_row.get("is_nullable") == "NO":
            exec_fn("ALTER TABLE messages ALTER COLUMN text DROP NOT NULL")

    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_conv_id ON messages (conversation_id, id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_conv_ts ON messages (conversation_id, ts DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_sender_id ON messages (sender_id, id DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_pinned ON messages (conversation_id, pinned_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_expires ON messages (expires_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_messages_vanish ON messages (conversation_id, is_vanish)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_conv_members_user_conv ON conversation_members (user_id, archived, pinned)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_conv_members_user_req ON conversation_members (user_id, is_request)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_msg_receipts_user ON message_receipts (user_id, read_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_reactions_user ON reactions (user_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_message_edits_msg ON message_edits (message_id, edited_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_message_hidden_msg ON message_hidden (message_id, user_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_users_display_name ON users (display_name)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_contacts_contact_uid ON contacts (contact_user_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_relationships_user ON relationships (user_id, status)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_relationships_target ON relationships (target_user_id, status)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_blocks_blocked ON blocks (blocked_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_restricted_target ON restricted_users (target_user_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_user_reports_status ON user_reports (status, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_user_reports_reporter ON user_reports (reporter_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_user_keys_uid ON user_keys (user_id, revoked_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_files_conv ON files (conversation_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_files_msg ON files (message_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_files_uploader_created ON files (uploader_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_msg_att_conv ON message_attachments (conversation_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_shared_albums_conv ON shared_albums (conversation_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_shared_album_items_att ON shared_album_items (attachment_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_polls_conv ON polls (conversation_id, created_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_poll_opts_poll ON poll_options (poll_id, sort_order)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_poll_votes_poll ON poll_votes (poll_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_poll_votes_user ON poll_votes (poll_id, user_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_calls_conv_started ON calls (conversation_id, started_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_calls_initiator_started ON calls (initiator_id, started_at DESC)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_stories_expires ON stories (expires_at, author_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_story_views_viewer ON story_views (viewer_id, story_id)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_notes_expires ON user_notes (expires_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions (expires_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_user_devices_uid ON user_devices (user_id, is_revoked)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_recovery_codes_uid ON user_recovery_codes (user_id, used_at)")
    exec_fn("CREATE INDEX IF NOT EXISTS idx_totp_challenges_exp ON totp_challenges (expires_at)")


def init_db() -> None:
    """Create all tables, indexes, and idempotent column migrations."""
    if _use_postgres():
        pool = _get_pg_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                def _pg_exec(query: str, params: tuple[Any, ...] = (), *, fetch: str = "none") -> Any:
                    cur.execute(_sql(query), params)
                    if fetch == "one":
                        return cur.fetchone()
                    if fetch == "all":
                        return cur.fetchall()
                    return None

                _init_schema(_pg_exec, is_postgres=True)
            conn.commit()
    else:
        _init_schema(_run_query, is_postgres=False)

    invalidate_settings_cache()
    ensure_lobby_conversation()


def _ensure_column(
    table: str,
    column: str,
    col_def: str,
    *,
    existing_cols: set[tuple[str, str]] | None = None,
    exec_fn: Any = None,
) -> None:
    """Idempotently add a column to a table on SQLite, Turso, and Postgres."""
    runner = exec_fn or _run_query
    if _use_postgres():
        if existing_cols is not None:
            if (table, column) in existing_cols:
                return
        else:
            exists = runner(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?",
                (table, column),
                fetch="one",
            )
            if exists is not None:
                return
        runner(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {col_def}")
    else:
        cols = runner(f"PRAGMA table_info({table})", fetch="all")
        if not any(c["name"] == column for c in cols):
            runner(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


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
               m.text, m.e2ee, (CASE WHEN m.deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS deleted,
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
        it["e2ee"] = bool(it.get("e2ee"))
        if it["e2ee"]:
            # Never expose ciphertext as text in admin views
            it["text"] = "Encrypted, content not available"
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def create_report(
    message_id: int, reporter: str, reason: str, evidence: str | None = None
) -> dict[str, Any]:
    """Create a message report enforcing duplicate and 5/hour rate limits."""
    msg = _run_query(
        """
        SELECT m.id, COALESCE(u.username, 'system') AS sender, m.text, m.e2ee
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
    is_e2ee = 1 if bool(msg.get("e2ee")) else 0
    clean_evidence = str(evidence).strip()[:2000] if evidence else None
    if is_e2ee:
        snapshot = clean_evidence or "Encrypted message (no evidence attached)"
    else:
        snapshot = str(msg.get("text") or "")[:500]
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO reports (ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, is_e2ee, evidence)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
            RETURNING id
            """,
            (now, message_id, msg["sender"], snapshot[:500], reporter, clean_reason, is_e2ee, clean_evidence),
            fetch="one",
        )
        rid = int(row["id"])
    else:
        rid = int(
            _run_query(
                """
                INSERT INTO reports (ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, is_e2ee, evidence)
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (now, message_id, msg["sender"], snapshot[:500], reporter, clean_reason, is_e2ee, clean_evidence),
                fetch="lastrowid",
            )
            or 0
        )
    return {
        "id": rid,
        "ts": now,
        "message_id": message_id,
        "reported_nick": msg["sender"],
        "message_text_snapshot": snapshot[:500],
        "reporter": reporter,
        "reason": clean_reason,
        "status": "open",
        "is_e2ee": bool(is_e2ee),
        "evidence": clean_evidence,
    }


def list_reports(status: str = "") -> list[dict[str, Any]]:
    """Return reports filtered optionally by status ('open', 'resolved', 'dismissed')."""
    if status.strip():
        rows = _run_query(
            """
            SELECT id, ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, resolved_by, resolved_at, is_e2ee, evidence
            FROM reports
            WHERE status = ?
            ORDER BY id DESC
            """,
            (status.strip(),),
            fetch="all",
        )
    else:
        rows = _run_query(
            """
            SELECT id, ts, message_id, reported_nick, message_text_snapshot, reporter, reason, status, resolved_by, resolved_at, is_e2ee, evidence
            FROM reports
            ORDER BY id DESC
            """,
            fetch="all",
        )
    for r in rows:
        r["is_e2ee"] = bool(r.get("is_e2ee"))
    return rows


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
    "max_file_size_mb": {"type": "int", "min": 1, "max": max(100, int(MAX_UPLOAD_MB)), "default": MAX_FILE_SIZE_MB},
    "maintenance_mode": {"type": "bool", "default": False},
    "global_read_only": {"type": "bool", "default": False},
    "require_encryption": {"type": "bool", "default": False},
    "require_e2ee_for_dm": {"type": "bool", "default": REQUIRE_E2EE_FOR_DM},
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


def get_server_secret(key: str) -> str | None:
    """Return a stored server secret value by key, or None if not present."""
    row = _run_query(
        "SELECT value FROM server_secrets WHERE key = ?",
        (key,),
        fetch="one",
    )
    return str(row["value"]) if row is not None else None


def set_server_secret(key: str, value: str) -> None:
    """Insert or update a persistent server secret in the database."""
    _run_query(
        """
        INSERT INTO server_secrets (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = EXCLUDED.value,
            updated_at = EXCLUDED.updated_at
        """,
        (key, value, int(time.time())),
    )


# --- File manager persistence (Phase 13 Part E) ---


def _parse_attachment(raw: Any) -> dict[str, Any] | None:
    """Parse stored attachment_json safely."""
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def record_file(
    file_id: str,
    name: str,
    size: int,
    uploader: str,
    room: str,
    path: str,
    conversation_id: int | None = None,
    message_id: int | None = None,
    uploader_id: int | None = None,
    mime: str = "application/octet-stream",
    sha256: str = "",
    kind: str = "file",
    duration: float | None = None,
    width: int | None = None,
    height: int | None = None,
    thumb: str | None = None,
    is_hd: bool = False,
    duration_ms: int | None = None,
    waveform_json: str | None = None,
    album_name: str | None = None,
) -> dict[str, Any]:
    """Persist metadata for a completed file upload."""
    now = int(time.time())
    hd_int = 1 if is_hd else 0
    dur_ms_val = int(duration_ms) if duration_ms is not None else (int(round(duration * 1000)) if duration is not None else None)
    _run_query(
        """
        INSERT INTO files (
            id, name, size, uploader, room, ts, path,
            conversation_id, message_id, uploader_id, mime, sha256,
            kind, duration, width, height, thumb, is_hd, duration_ms, waveform_json,
            created_at, deleted_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT(id) DO UPDATE SET
            name = EXCLUDED.name,
            size = EXCLUDED.size,
            uploader = EXCLUDED.uploader,
            room = EXCLUDED.room,
            ts = EXCLUDED.ts,
            path = EXCLUDED.path,
            conversation_id = EXCLUDED.conversation_id,
            message_id = EXCLUDED.message_id,
            uploader_id = EXCLUDED.uploader_id,
            mime = EXCLUDED.mime,
            sha256 = EXCLUDED.sha256,
            kind = EXCLUDED.kind,
            duration = EXCLUDED.duration,
            width = EXCLUDED.width,
            height = EXCLUDED.height,
            thumb = EXCLUDED.thumb,
            is_hd = EXCLUDED.is_hd,
            duration_ms = EXCLUDED.duration_ms,
            waveform_json = EXCLUDED.waveform_json,
            created_at = EXCLUDED.created_at,
            deleted_at = NULL
        """,
        (
            file_id,
            name,
            size,
            uploader,
            room,
            now,
            path,
            conversation_id,
            message_id,
            uploader_id,
            mime,
            sha256,
            kind,
            duration,
            width,
            height,
            thumb,
            hd_int,
            dur_ms_val,
            waveform_json,
            now,
        ),
    )
    if conversation_id is not None:
        media_type = "audio" if kind in {"audio", "voice"} else (kind if kind in {"image", "video", "file"} else "file")
        _run_query(
            """
            INSERT INTO message_attachments (
                conversation_id, message_id, file_id, uploader_id, media_type,
                is_hd, duration_ms, waveform_json, album_name, width, height, thumb,
                name, mime, size, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET
                message_id = COALESCE(EXCLUDED.message_id, message_attachments.message_id),
                media_type = EXCLUDED.media_type,
                is_hd = EXCLUDED.is_hd,
                duration_ms = EXCLUDED.duration_ms,
                waveform_json = EXCLUDED.waveform_json,
                album_name = COALESCE(EXCLUDED.album_name, message_attachments.album_name),
                width = EXCLUDED.width,
                height = EXCLUDED.height,
                thumb = EXCLUDED.thumb,
                name = EXCLUDED.name,
                mime = EXCLUDED.mime,
                size = EXCLUDED.size
            """,
            (
                conversation_id,
                message_id,
                file_id,
                uploader_id,
                media_type,
                hd_int,
                dur_ms_val,
                waveform_json,
                album_name,
                width,
                height,
                thumb,
                name,
                mime,
                size,
                now,
            ),
        )
    return {
        "id": file_id,
        "name": name,
        "size": size,
        "uploader": uploader,
        "room": room,
        "ts": now,
        "created_at": now,
        "path": path,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "uploader_id": uploader_id,
        "mime": mime,
        "sha256": sha256,
        "kind": kind,
        "duration": duration,
        "duration_ms": dur_ms_val,
        "waveform_json": waveform_json,
        "is_hd": bool(is_hd),
        "width": width,
        "height": height,
        "thumb": thumb,
        "deleted_at": None,
    }


def link_file_to_message(file_id: str, message_id: int) -> None:
    """Associate a recorded file row and message_attachments row with its created message_id."""
    _run_query("UPDATE files SET message_id = ? WHERE id = ?", (message_id, file_id))
    _run_query("UPDATE message_attachments SET message_id = ? WHERE file_id = ?", (message_id, file_id))


def list_files() -> list[dict[str, Any]]:
    """Return active (non-deleted) uploaded files newest first."""
    return _run_query(
        """
        SELECT id, name, size, uploader, room, ts, path,
               conversation_id, message_id, uploader_id, mime, sha256, kind, created_at
        FROM files
        WHERE deleted_at IS NULL
        ORDER BY ts DESC
        """,
        fetch="all",
    )


def get_file_record(file_id: str) -> dict[str, Any] | None:
    """Return a single file record by transfer id."""
    return _run_query(
        """
        SELECT id, name, size, uploader, room, ts, path,
               conversation_id, message_id, uploader_id, mime, sha256,
               kind, duration, width, height, thumb, created_at, deleted_at
        FROM files
        WHERE id = ?
        """,
        (file_id,),
        fetch="one",
    )


def mark_file_deleted(file_id: str) -> dict[str, Any] | None:
    """Soft-delete a file record (sets deleted_at) and return the row."""
    row = get_file_record(file_id)
    if row is None:
        return None
    _run_query("UPDATE files SET deleted_at = ? WHERE id = ?", (int(time.time()), file_id))
    return row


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
        "deployment_mode": "Turso" if _use_turso() else ("Postgres" if _use_postgres() else "SQLite"),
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
            "show_active": True,
        }
    return {
        "last_seen_visibility": row["last_seen_visibility"],
        "read_receipts": bool(row["read_receipts"]),
        "discoverable": bool(row["discoverable"]),
        "who_can_message": row["who_can_message"],
        "show_active": bool(row.get("show_active", 1)),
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
    sa_raw = updates.get("show_active", cur["show_active"])
    sa = 1 if bool(sa_raw) else 0

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message, show_active)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            last_seen_visibility = EXCLUDED.last_seen_visibility,
            read_receipts = EXCLUDED.read_receipts,
            discoverable = EXCLUDED.discoverable,
            who_can_message = EXCLUDED.who_can_message,
            show_active = EXCLUDED.show_active
        """,
        (user_id, lsv, rr, disc, wcm, sa),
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


def add_conversation_member(
    conversation_id: int,
    user_id: int,
    role: str = "member",
    *,
    is_request: bool = False,
) -> None:
    """Add user_id to conversation_id idempotently."""
    now = int(time.time())
    _run_query(
        """
        INSERT INTO conversation_members (conversation_id, user_id, role, joined_at, last_read_message_id, pinned, archived, is_request)
        VALUES (?, ?, ?, ?, 0, 0, 0, ?)
        ON CONFLICT(conversation_id, user_id) DO NOTHING
        """,
        (conversation_id, user_id, role, now, 1 if is_request else 0),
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
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until,
               cm.pinned, cm.archived, cm.nickname AS my_nickname,
               cm.is_unread_marked, cm.is_request, cm.deleted_before_id, cm.thread_deleted_at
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
    row["is_unread_marked"] = bool(row.get("is_unread_marked"))
    row["is_request"] = bool(row.get("is_request"))
    row["theme_id"] = str(row.get("theme_id") or "default_blue")
    row["quick_emoji"] = str(row.get("quick_emoji") or "👍")
    row["vanish_mode"] = bool(row.get("vanish_mode"))
    row["disappearing_sec"] = int(row["disappearing_sec"]) if row.get("disappearing_sec") is not None else None
    return row


def get_conversation_member_nicknames(conversation_id: int) -> dict[int, str]:
    """Return {user_id: nickname} for members with an explicit conversation nickname."""
    rows = _run_query(
        """
        SELECT user_id, nickname
        FROM conversation_members
        WHERE conversation_id = ? AND nickname IS NOT NULL AND nickname != ''
        """,
        (conversation_id,),
        fetch="all",
    )
    return {int(r["user_id"]): str(r["nickname"]) for r in rows}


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


def _parse_json_list(raw: Any) -> list[Any]:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, list) else []
    except Exception:
        return []


def is_restricted(owner_id: int, target_user_id: int) -> bool:
    """Return True if owner_id has restricted target_user_id."""
    try:
        row = _run_query(
            "SELECT 1 FROM restricted_users WHERE owner_id = ? AND target_user_id = ?",
            (owner_id, target_user_id),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def are_friends(user_a: int, user_b: int) -> bool:
    """Return True if user_a and user_b have an accepted 'friend' relationship."""
    try:
        row = _run_query(
            "SELECT 1 FROM relationships WHERE user_id = ? AND target_user_id = ? AND status = 'friend'",
            (user_a, user_b),
            fetch="one",
        )
        return row is not None
    except Exception:
        return False


def save_conv_message(
    conversation_id: int,
    sender_id: int,
    client_msg_id: str,
    text: str | None,
    kind: str = "text",
    reply_to_id: int | None = None,
    ts: int | None = None,
    attachment: dict[str, Any] | None = None,
    e2ee: bool = False,
    envelope: dict[str, Any] | None = None,
    key_id: str | None = None,
    forwarded_from_id: int | None = None,
    mentions: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    is_vanish: bool = False,
    expires_at: int | None = None,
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
    att_json = json.dumps(attachment, ensure_ascii=False) if attachment is not None else None
    env_json = json.dumps(envelope, ensure_ascii=False) if envelope is not None else None
    ment_json = json.dumps(mentions, ensure_ascii=False) if mentions else None
    meta_json = json.dumps(metadata, ensure_ascii=False) if metadata is not None else None
    stored_text = None if e2ee else (text if text is not None else "")
    e2ee_flag = 1 if e2ee else 0
    vanish_flag = 1 if is_vanish else 0
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO messages (
                conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts,
                attachment_json, e2ee, envelope, key_id, forwarded_from_id, mentions_json,
                metadata_json, is_vanish, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (
                conversation_id,
                sender_id,
                client_msg_id,
                kind,
                stored_text,
                reply_to_id,
                now,
                att_json,
                e2ee_flag,
                env_json,
                key_id,
                forwarded_from_id,
                ment_json,
                meta_json,
                vanish_flag,
                expires_at,
            ),
            fetch="one",
        )
        mid = int(r["id"])
    else:
        mid = int(
            _run_query(
                """
                INSERT INTO messages (
                    conversation_id, sender_id, client_msg_id, kind, text, reply_to_id, ts,
                    attachment_json, e2ee, envelope, key_id, forwarded_from_id, mentions_json,
                    metadata_json, is_vanish, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    sender_id,
                    client_msg_id,
                    kind,
                    stored_text,
                    reply_to_id,
                    now,
                    att_json,
                    e2ee_flag,
                    env_json,
                    key_id,
                    forwarded_from_id,
                    ment_json,
                    meta_json,
                    vanish_flag,
                    expires_at,
                ),
                fetch="lastrowid",
            )
            or 0
        )
    _run_query("UPDATE conversations SET last_message_id = ? WHERE id = ?", (mid, conversation_id))
    # Auto-unarchive for other members unless currently muted
    _run_query(
        """
        UPDATE conversation_members
        SET archived = 0
        WHERE conversation_id = ? AND user_id != ? AND archived = 1
              AND (muted_until IS NULL OR (muted_until > 0 AND muted_until <= ?))
        """,
        (conversation_id, sender_id, now),
    )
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
    cm_row = _run_query(
        "SELECT is_request FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
        fetch="one",
    )
    if cm_row and bool(cm_row.get("is_request")):
        # Unaccepted message requests never mark messages read or send Seen receipts
        return []
    _run_query(
        """
        UPDATE conversation_members
        SET last_read_message_id = CASE WHEN last_read_message_id < ? THEN ? ELSE last_read_message_id END,
            is_unread_marked = 0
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
    """Mutual privacy check + asymmetric Restrict check: hide active status when blocked, hidden, or restricted."""
    if viewer_id == target_id:
        return True
    if _is_blocked_between(viewer_id, target_id):
        return False
    if is_restricted(target_id, viewer_id):
        return False
    v_set = get_user_settings(viewer_id)
    if not v_set.get("show_active", True) or v_set["last_seen_visibility"] == "nobody":
        return False
    t_set = get_user_settings(target_id)
    if not t_set.get("show_active", True) or t_set["last_seen_visibility"] == "nobody":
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


def create_or_get_direct_conversation(user_id: int, target_user_id: int) -> dict[str, Any]:
    """V1 direct conversation creation/lookup with block/privacy checks and Message Requests routing."""
    if user_id == target_user_id:
        raise ValueError("Cannot start a direct message with yourself.")
    target = get_user_by_id(target_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("User not found.")
    if _is_blocked_between(user_id, target_user_id):
        raise PermissionError("Cannot message a blocked user.")
    t_settings = get_user_settings(target_user_id)
    if t_settings["who_can_message"] == "contacts" and not _is_in_contacts(target_user_id, user_id) and not are_friends(user_id, target_user_id):
        raise PermissionError("This user only accepts messages from friends or contacts.")

    target_is_req = is_restricted(target_user_id, user_id) or (
        not are_friends(user_id, target_user_id) and not _is_in_contacts(target_user_id, user_id)
    )
    dm_key = f"{min(user_id, target_user_id)}:{max(user_id, target_user_id)}"
    existing = _run_query("SELECT * FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one")
    if existing is not None:
        cid = int(existing["id"])
        add_conversation_member(cid, user_id, is_request=False)
        add_conversation_member(cid, target_user_id, is_request=target_is_req)
        # Re-open thread on initiator's side if previously deleted
        _run_query(
            "UPDATE conversation_members SET thread_deleted_at = NULL, is_request = 0 WHERE conversation_id = ? AND user_id = ?",
            (cid, user_id),
        )
        return get_conversation_for_user(cid, user_id) or dict(existing)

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
    add_conversation_member(cid, user_id, is_request=False)
    add_conversation_member(cid, target_user_id, is_request=target_is_req)
    return get_conversation_for_user(cid, user_id) or {"id": cid, "type": "dm", "dm_key": dm_key}


def _sql_placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


_DEFAULT_USER_SETTINGS: dict[str, Any] = {
    "last_seen_visibility": "everyone",
    "read_receipts": True,
    "discoverable": True,
    "who_can_message": "everyone",
    "show_active": True,
}


def _row_to_user_settings(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return dict(_DEFAULT_USER_SETTINGS)
    return {
        "last_seen_visibility": row["last_seen_visibility"],
        "read_receipts": bool(row["read_receipts"]),
        "discoverable": bool(row["discoverable"]),
        "who_can_message": row["who_can_message"],
        "show_active": bool(row.get("show_active", 1)),
    }


def _batch_users_map(user_ids: list[int]) -> dict[int, dict[str, Any]]:
    uids = sorted({int(uid) for uid in user_ids if uid is not None})
    if not uids:
        return {}
    ph = _sql_placeholders(len(uids))
    rows = _run_query(f"SELECT * FROM users WHERE id IN ({ph})", tuple(uids), fetch="all")
    return {int(r["id"]): r for r in rows}


def _batch_settings_map(user_ids: list[int]) -> dict[int, dict[str, Any]]:
    uids = sorted({int(uid) for uid in user_ids if uid is not None})
    if not uids:
        return {}
    ph = _sql_placeholders(len(uids))
    rows = _run_query(f"SELECT * FROM user_settings WHERE user_id IN ({ph})", tuple(uids), fetch="all")
    out = {uid: dict(_DEFAULT_USER_SETTINGS) for uid in uids}
    for r in rows:
        out[int(r["user_id"])] = _row_to_user_settings(r)
    return out


def _compute_tick_from_rec_map(
    rec_map: dict[int, dict[str, Any]],
    sender_id: int,
    member_ids: list[int],
    allow_read_ticks: bool = True,
) -> str:
    others = [uid for uid in member_ids if uid != sender_id]
    if not others:
        return "sent"
    if not all(uid in rec_map and rec_map[uid]["delivered_at"] is not None for uid in others):
        return "sent"
    if allow_read_ticks and all(uid in rec_map and rec_map[uid]["read_at"] is not None for uid in others):
        return "read"
    return "delivered"


def _can_see_presence_cached(
    viewer_id: int,
    target_id: int,
    blocked_any: set[int],
    restricted_by_target: set[int],
    settings_map: dict[int, dict[str, Any]],
    in_target_contacts: set[int],
) -> bool:
    if viewer_id == target_id:
        return True
    if target_id in blocked_any or target_id in restricted_by_target:
        return False
    v_set = settings_map.get(viewer_id, _DEFAULT_USER_SETTINGS)
    if not v_set.get("show_active", True) or v_set["last_seen_visibility"] == "nobody":
        return False
    t_set = settings_map.get(target_id, _DEFAULT_USER_SETTINGS)
    if not t_set.get("show_active", True) or t_set["last_seen_visibility"] == "nobody":
        return False
    if t_set["last_seen_visibility"] == "contacts" and target_id not in in_target_contacts:
        return False
    return True


def _hydrate_conversation_rows(
    user_id: int,
    rows: list[dict[str, Any]],
    online_user_ids: set[int] | None = None,
) -> list[dict[str, Any]]:
    if not rows:
        return []
    online_set = online_user_ids or set()
    cids = [int(r["id"]) for r in rows]
    cid_ph = _sql_placeholders(len(cids))

    # 1. Batch conversation members + nicknames + read cursors
    cm_rows = _run_query(
        f"""
        SELECT conversation_id, user_id, nickname, last_read_message_id, is_request
        FROM conversation_members
        WHERE conversation_id IN ({cid_ph})
        ORDER BY joined_at ASC, user_id ASC
        """,
        tuple(cids),
        fetch="all",
    )
    members_by_cid: dict[int, list[int]] = {cid: [] for cid in cids}
    nicks_by_cid: dict[int, dict[int, str]] = {cid: {} for cid in cids}
    member_reads_raw: dict[int, list[dict[str, Any]]] = {cid: [] for cid in cids}
    all_member_uids: set[int] = {user_id}
    for cm in cm_rows:
        cid = int(cm["conversation_id"])
        muid = int(cm["user_id"])
        members_by_cid.setdefault(cid, []).append(muid)
        all_member_uids.add(muid)
        nick = (cm.get("nickname") or "").strip()
        if nick:
            nicks_by_cid.setdefault(cid, {})[muid] = nick
        if muid != user_id and int(cm.get("last_read_message_id") or 0) > 0:
            member_reads_raw.setdefault(cid, []).append(cm)

    # 2. Batch user profiles & privacy settings
    uid_list = sorted(all_member_uids)
    users_map = _batch_users_map(uid_list)
    settings_map = _batch_settings_map(uid_list)
    my_settings = settings_map.get(user_id, _DEFAULT_USER_SETTINGS)

    # 3. Batch blocks, restricts, contacts/nicknames, relationships, active E2EE keys
    blk_rows = _run_query(
        "SELECT blocker_id, blocked_id FROM blocks WHERE blocker_id = ? OR blocked_id = ?",
        (user_id, user_id),
        fetch="all",
    )
    blocked_by_me: set[int] = set()
    blocked_any: set[int] = set()
    for b in blk_rows:
        b1, b2 = int(b["blocker_id"]), int(b["blocked_id"])
        if b1 == user_id:
            blocked_by_me.add(b2)
            blocked_any.add(b2)
        elif b2 == user_id:
            blocked_any.add(b1)

    res_rows = _run_query(
        "SELECT owner_id, target_user_id FROM restricted_users WHERE owner_id = ? OR target_user_id = ?",
        (user_id, user_id),
        fetch="all",
    )
    restricted_by_me: set[int] = set()
    restricted_by_other: set[int] = set()
    for rr in res_rows:
        o_id, t_id = int(rr["owner_id"]), int(rr["target_user_id"])
        if o_id == user_id:
            restricted_by_me.add(t_id)
        if t_id == user_id:
            restricted_by_other.add(o_id)

    ct_rows = _run_query(
        "SELECT owner_id, contact_user_id, nickname FROM contacts WHERE owner_id = ? OR contact_user_id = ?",
        (user_id, user_id),
        fetch="all",
    )
    contact_nick_map: dict[int, str] = {}
    in_target_contacts: set[int] = set()
    for ct in ct_rows:
        o_id, c_id = int(ct["owner_id"]), int(ct["contact_user_id"])
        if o_id == user_id and ct.get("nickname"):
            contact_nick_map[c_id] = str(ct["nickname"])
        if c_id == user_id:
            in_target_contacts.add(o_id)

    rel_rows = _run_query(
        "SELECT target_user_id, status FROM relationships WHERE user_id = ? AND status = 'friend'",
        (user_id,),
        fetch="all",
    )
    friends_set = {int(rl["target_user_id"]) for rl in rel_rows}

    key_uid_list = sorted(all_member_uids)
    key_ph = _sql_placeholders(len(key_uid_list))
    key_rows = _run_query(
        f"SELECT DISTINCT user_id FROM user_keys WHERE revoked_at IS NULL AND user_id IN ({key_ph})",
        tuple(key_uid_list),
        fetch="all",
    )
    active_key_uids = {int(kr["user_id"]) for kr in key_rows}

    # 4. Batch latest visible non-expired message per conversation
    now_ts = int(time.time())
    lm_rows = _run_query(
        f"""
        SELECT m.*, u.username AS sender_username, u.display_name AS sender_display_name
        FROM messages m
        JOIN (
            SELECT m2.conversation_id, MAX(m2.id) AS max_id
            FROM messages m2
            JOIN conversation_members cm ON cm.conversation_id = m2.conversation_id AND cm.user_id = ?
            LEFT JOIN message_hidden mh ON mh.message_id = m2.id AND mh.user_id = ?
            WHERE m2.conversation_id IN ({cid_ph})
              AND m2.id > COALESCE(cm.deleted_before_id, 0)
              AND (m2.expires_at IS NULL OR m2.expires_at > ?)
              AND mh.message_id IS NULL
            GROUP BY m2.conversation_id
        ) latest ON latest.max_id = m.id
        LEFT JOIN users u ON u.id = m.sender_id
        """,
        (user_id, user_id, *cids, now_ts),
        fetch="all",
    )
    lm_by_cid = {int(lr["conversation_id"]): lr for lr in lm_rows}

    # 5. Batch message receipts for latest messages sent by user_id
    lm_sent_ids = [int(lr["id"]) for lr in lm_rows if int(lr["sender_id"]) == user_id]
    lm_rec_map: dict[int, dict[int, dict[str, Any]]] = {}
    if lm_sent_ids:
        rec_ph = _sql_placeholders(len(lm_sent_ids))
        rec_rows = _run_query(
            f"SELECT message_id, user_id, delivered_at, read_at FROM message_receipts WHERE message_id IN ({rec_ph})",
            tuple(lm_sent_ids),
            fetch="all",
        )
        for rr in rec_rows:
            lm_rec_map.setdefault(int(rr["message_id"]), {})[int(rr["user_id"])] = rr

    # 6. Batch unread counts per conversation
    unread_rows = _run_query(
        f"""
        SELECT m.conversation_id, COUNT(*) AS cnt
        FROM messages m
        JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id IN ({cid_ph})
          AND m.id > (CASE WHEN COALESCE(cm.last_read_message_id, 0) > COALESCE(cm.deleted_before_id, 0)
                           THEN COALESCE(cm.last_read_message_id, 0)
                           ELSE COALESCE(cm.deleted_before_id, 0) END)
          AND m.sender_id != ?
          AND m.deleted_at IS NULL
          AND (m.expires_at IS NULL OR m.expires_at > ?)
          AND mh.message_id IS NULL
        GROUP BY m.conversation_id
        """,
        (user_id, user_id, *cids, user_id, now_ts),
        fetch="all",
    )
    unread_by_cid = {int(ur["conversation_id"]): int(ur["cnt"]) for ur in unread_rows}

    # 7. Batch pinned messages across all conversations
    pin_rows = _run_query(
        f"""
        SELECT m.id, m.conversation_id, m.sender_id, m.kind, m.text, m.e2ee, m.ts,
               m.pinned_at, m.pinned_by, m.attachment_json,
               u.username AS sender_username, u.display_name AS sender_display_name
        FROM messages m
        JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
        LEFT JOIN users u ON u.id = m.sender_id
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id IN ({cid_ph})
          AND m.id > COALESCE(cm.deleted_before_id, 0)
          AND m.pinned_at IS NOT NULL
          AND m.deleted_at IS NULL
          AND mh.message_id IS NULL
        ORDER BY m.pinned_at DESC, m.id DESC
        """,
        (user_id, user_id, *cids),
        fetch="all",
    )
    pins_by_cid: dict[int, list[dict[str, Any]]] = {cid: [] for cid in cids}
    for pr in pin_rows:
        pcid = int(pr["conversation_id"])
        is_e2ee_pin = bool(pr.get("e2ee"))
        att_pin = _parse_attachment(pr.get("attachment_json"))
        preview_pin = "🔒 Encrypted message" if is_e2ee_pin else (pr["text"] or "")
        if not preview_pin and pr["kind"] == "file" and att_pin:
            preview_pin = f"📎 {att_pin.get('name') or att_pin.get('kind') or 'Attachment'}"
        pins_by_cid.setdefault(pcid, []).append(
            {
                "id": int(pr["id"]),
                "conversation_id": pcid,
                "sender_id": int(pr["sender_id"]),
                "sender_username": pr["sender_username"] or "system",
                "sender_display_name": pr["sender_display_name"] or pr["sender_username"] or "system",
                "kind": pr["kind"],
                "e2ee": is_e2ee_pin,
                "text": preview_pin[:140],
                "ts": int(pr["ts"]),
                "pinned_at": int(pr["pinned_at"]),
                "pinned_by": int(pr["pinned_by"]) if pr.get("pinned_by") is not None else None,
            }
        )

    out = []
    for r in rows:
        cid = int(r["id"])
        thread_deleted = r.get("thread_deleted_at") is not None
        member_ids = members_by_cid.get(cid, [])
        nick_map = {**contact_nick_map, **nicks_by_cid.get(cid, {})}

        lm = lm_by_cid.get(cid)
        if thread_deleted and lm is None:
            # User deleted this thread and no newer messages arrived since
            continue

        last_msg = None
        if lm is not None:
            tick = None
            if int(lm["sender_id"]) == user_id:
                allow_read = bool(my_settings["read_receipts"])
                if r["type"] == "dm":
                    other_ids_chk = [uid for uid in member_ids if uid != user_id]
                    if other_ids_chk and other_ids_chk[0] in restricted_by_other:
                        allow_read = False
                tick = _compute_tick_from_rec_map(
                    lm_rec_map.get(int(lm["id"]), {}),
                    user_id,
                    member_ids,
                    allow_read_ticks=allow_read,
                )
            att = _parse_attachment(lm.get("attachment_json")) if lm["deleted_at"] is None else None
            is_e2ee_msg = bool(lm.get("e2ee"))
            preview_text = "This message was deleted" if lm["deleted_at"] is not None else (
                "🔒" if is_e2ee_msg else (lm["text"] or "")
            )
            if lm["deleted_at"] is None and lm["kind"] == "file" and att:
                kind_lbl = {
                    "image": "📷 Photo",
                    "video": "🎬 Video",
                    "voice": "🎤 Voice message",
                    "audio": "🎵 Audio",
                }.get(str(att.get("kind") or "file"), f"📎 {att.get('name') or 'File'}")
                preview_text = f"{kind_lbl} {preview_text}".strip() if preview_text else kind_lbl
            last_msg = {
                "id": int(lm["id"]),
                "sender_id": int(lm["sender_id"]),
                "sender_username": lm["sender_username"] or "system",
                "sender_display_name": lm["sender_display_name"] or lm["sender_username"] or "system",
                "text": preview_text,
                "kind": lm["kind"],
                "e2ee": is_e2ee_msg,
                "deleted": lm["deleted_at"] is not None,
                "mentions": _parse_json_list(lm.get("mentions_json")),
                "envelope": None if lm["deleted_at"] is not None else _parse_attachment(lm.get("envelope")),
                "attachment": att,
                "ts": int(lm["ts"]),
                "tick": tick,
            }

        raw_unread = unread_by_cid.get(cid, 0)
        is_unread_marked = bool(r.get("is_unread_marked"))
        unread_count = max(raw_unread, 1) if is_unread_marked else raw_unread

        other_user = None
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
                ou = users_map.get(other_ids[0])
                if ou is not None:
                    ou_id = int(ou["id"])
                    vis = _can_see_presence_cached(
                        user_id, ou_id, blocked_any, restricted_by_other, settings_map, in_target_contacts
                    )
                    other_user = {
                        "id": ou_id,
                        "username": ou["username"],
                        "display_name": ou["display_name"],
                        "display_label": nick_map.get(ou_id) or ou["display_name"] or f"@{ou['username']}",
                        "nickname": nick_map.get(ou_id) or "",
                        "about": ou["about"],
                        "avatar_color": ou["avatar_color"],
                        "avatar_data": ou["avatar_data"],
                        "online": (ou_id in online_set) if vis else False,
                        "last_seen_at": ou["last_seen_at"] if vis else None,
                        "is_blocked_by_me": ou_id in blocked_by_me,
                        "is_restricted_by_me": ou_id in restricted_by_me,
                        "is_friend": ou_id in friends_set,
                    }

        member_reads: list[dict[str, Any]] = []
        if my_settings.get("read_receipts", True) and not bool(r.get("is_request")):
            for mr in member_reads_raw.get(cid, []):
                muid = int(mr["user_id"])
                if muid in blocked_any:
                    continue
                if bool(mr.get("m_req") if "m_req" in mr else mr.get("is_request")) or muid in restricted_by_other:
                    continue
                if not settings_map.get(muid, _DEFAULT_USER_SETTINGS).get("read_receipts", True):
                    continue
                mu = users_map.get(muid)
                if mu is None:
                    continue
                member_reads.append(
                    {
                        "user_id": muid,
                        "last_read_message_id": int(mr["last_read_message_id"]),
                        "username": mu["username"],
                        "display_name": nick_map.get(muid) or mu["display_name"] or mu["username"],
                        "avatar_color": int(mu["avatar_color"] or 0),
                        "avatar_data": mu["avatar_data"],
                    }
                )

        dm_e2ee = False
        if r["type"] == "dm" and other_user is not None:
            dm_e2ee = bool(user_id in active_key_uids and other_user["id"] in active_key_uids)

        out.append(
            {
                "id": cid,
                "type": r["type"],
                "e2ee": dm_e2ee,
                "name": r["name"],
                "title": r["name"],
                "description": r["description"],
                "avatar_color": int(r["avatar_color"]),
                "avatar_data": r.get("avatar_url"),
                "avatar_url": r.get("avatar_url"),
                "invite_code": r["invite_code"],
                "pinned": bool(r["pinned"]),
                "is_pinned": bool(r["pinned"]),
                "archived": bool(r["archived"]),
                "is_archived": bool(r["archived"]),
                "is_unread_marked": is_unread_marked,
                "is_request": bool(r.get("is_request")),
                "muted_until": r["muted_until"],
                "last_read_message_id": int(r["last_read_message_id"] or 0),
                "unread_count": unread_count,
                "last_message": last_msg,
                "other_user": other_user,
                "member_count": len(member_ids),
                "my_role": r["my_role"],
                "announce_only": bool(r.get("announce_only")),
                "admins_edit_only": bool(r.get("admins_edit_only", 1)),
                "theme_id": str(r.get("theme_id") or "default_blue"),
                "quick_emoji": str(r.get("quick_emoji") or "👍"),
                "vanish_mode": bool(r.get("vanish_mode")),
                "disappearing_sec": int(r["disappearing_sec"]) if r.get("disappearing_sec") is not None else None,
                "member_reads": member_reads,
                "pinned_messages": pins_by_cid.get(cid, []),
            }
        )
    return out


def list_user_conversations(user_id: int, online_user_ids: set[int] | None = None) -> list[dict[str, Any]]:
    """List accepted conversations for user_id ordered pinned first then last_message_id desc."""
    rows = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until,
               cm.pinned, cm.archived, cm.is_unread_marked, cm.is_request,
               cm.deleted_before_id, cm.thread_deleted_at
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE cm.user_id = ? AND COALESCE(cm.is_request, 0) = 0
        ORDER BY cm.pinned DESC, COALESCE(c.last_message_id, 0) DESC, c.id DESC
        """,
        (user_id,),
        fetch="all",
    )
    return _hydrate_conversation_rows(user_id, rows, online_user_ids=online_user_ids)


def list_user_conversations_paged(
    user_id: int,
    online_user_ids: set[int] | None = None,
    cursor: str | None = None,
    limit: int = 30,
    folder: str | None = None,
) -> dict[str, Any]:
    """Keyset cursor-paginated conversations list returning {items, next_cursor}."""
    limit = max(1, min(100, int(limit)))
    params: list[Any] = [user_id]
    folder_clean = (folder or "all").strip().lower()
    if folder_clean == "requests":
        folder_sql = "AND COALESCE(cm.is_request, 0) = 1"
    elif folder_clean == "inbox":
        folder_sql = "AND COALESCE(cm.is_request, 0) = 0 AND cm.archived = 0"
    elif folder_clean == "archived":
        folder_sql = "AND COALESCE(cm.is_request, 0) = 0 AND cm.archived = 1"
    else:
        folder_sql = "AND COALESCE(cm.is_request, 0) = 0"

    cursor_sql = ""
    if cursor:
        parts = str(cursor).split(":")
        if len(parts) != 3:
            raise ValueError("Invalid conversation cursor")
        try:
            c_pinned, c_lm, c_id = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError as exc:
            raise ValueError("Invalid conversation cursor") from exc
        cursor_sql = """
            AND (
                cm.pinned < ?
                OR (cm.pinned = ? AND COALESCE(c.last_message_id, 0) < ?)
                OR (cm.pinned = ? AND COALESCE(c.last_message_id, 0) = ? AND c.id < ?)
            )
        """
        params.extend([c_pinned, c_pinned, c_lm, c_pinned, c_lm, c_id])
    params.append(limit + 1)
    rows = _run_query(
        f"""
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until,
               cm.pinned, cm.archived, cm.is_unread_marked, cm.is_request,
               cm.deleted_before_id, cm.thread_deleted_at
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE cm.user_id = ? {folder_sql} {cursor_sql}
        ORDER BY cm.pinned DESC, COALESCE(c.last_message_id, 0) DESC, c.id DESC
        LIMIT ?
        """,
        tuple(params),
        fetch="all",
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = _hydrate_conversation_rows(user_id, page_rows, online_user_ids=online_user_ids)
    next_cursor = None
    if has_more and page_rows:
        last_r = page_rows[-1]
        next_cursor = f"{int(bool(last_r['pinned']))}:{int(last_r.get('last_message_id') or 0)}:{int(last_r['id'])}"
    return {"items": items, "next_cursor": next_cursor}


def get_conversation_messages(
    conversation_id: int,
    user_id: int,
    before_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Cursor-paged messages (newest first) for a conversation, skipping hidden & deleted-thread history."""
    limit = max(1, min(100, limit))
    cm_row = _run_query(
        "SELECT deleted_before_id FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
        fetch="one",
    )
    del_before = int(cm_row["deleted_before_id"] or 0) if cm_row and cm_row.get("deleted_before_id") is not None else 0
    now_ts = int(time.time())
    params: list[Any] = [user_id, conversation_id, del_before, now_ts]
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
        WHERE m.conversation_id = ? AND m.id > ? AND (m.expires_at IS NULL OR m.expires_at > ?) AND mh.message_id IS NULL {before_sql}
        ORDER BY m.id DESC
        LIMIT ?
        """,
        tuple(params),
        fetch="all",
    )
    if not rows:
        return []
    member_ids = get_conversation_member_ids(conversation_id)
    my_rr = get_user_settings(user_id)["read_receipts"]
    nick_map = {**get_contact_nickname_map(user_id), **get_conversation_member_nicknames(conversation_id)}
    blocked_ids = get_blocked_user_ids(user_id)

    # Check restrict status once for DM peer instead of inside message loop
    dm_peer_restricted = False
    if len(member_ids) == 2:
        other_id = next((m for m in member_ids if m != user_id), None)
        if other_id and is_restricted(other_id, user_id):
            dm_peer_restricted = True

    msg_ids = [int(r["id"]) for r in rows]
    msg_ph = _sql_placeholders(len(msg_ids))

    # Batch receipts for my sent messages
    sent_ids = [int(r["id"]) for r in rows if int(r["sender_id"]) == user_id]
    receipts_by_msg: dict[int, dict[int, dict[str, Any]]] = {}
    if sent_ids and len(member_ids) > 1:
        s_ph = _sql_placeholders(len(sent_ids))
        rec_rows = _run_query(
            f"SELECT message_id, user_id, delivered_at, read_at FROM message_receipts WHERE message_id IN ({s_ph})",
            tuple(sent_ids),
            fetch="all",
        )
        for rr in rec_rows:
            receipts_by_msg.setdefault(int(rr["message_id"]), {})[int(rr["user_id"])] = rr

    # Batch reply previews
    reply_ids = sorted({int(r["reply_to_id"]) for r in rows if r.get("reply_to_id")})
    reply_map: dict[int, dict[str, Any]] = {}
    if reply_ids:
        rp_ph = _sql_placeholders(len(reply_ids))
        rp_rows = _run_query(
            f"""
            SELECT m.id, m.text, m.deleted_at, COALESCE(u.display_name, u.username, 'system') AS sender
            FROM messages m
            LEFT JOIN users u ON u.id = m.sender_id
            WHERE m.id IN ({rp_ph}) AND m.conversation_id = ?
            """,
            (*reply_ids, conversation_id),
            fetch="all",
        )
        for rr in rp_rows:
            is_rdel = rr["deleted_at"] is not None
            reply_map[int(rr["id"])] = {
                "id": int(rr["id"]),
                "sender": rr["sender"],
                "text": "This message was deleted" if is_rdel else str(rr["text"])[:100],
                "deleted": is_rdel,
            }

    # Batch reactions for all messages in page
    reactions_by_msg: dict[int, dict[str, Any]] = {
        mid: {"counts": {}, "mine": None, "details": []} for mid in msg_ids
    }
    rx_rows = _run_query(
        f"""
        SELECT r.message_id, r.user_id, r.emoji, r.created_at, u.username, u.display_name,
               u.avatar_color, u.avatar_data
        FROM reactions r
        LEFT JOIN users u ON u.id = r.user_id
        WHERE r.message_id IN ({msg_ph})
        ORDER BY r.created_at ASC
        """,
        tuple(msg_ids),
        fetch="all",
    )
    for rx in rx_rows:
        mid_k = int(rx["message_id"])
        bucket = reactions_by_msg[mid_k]
        em = rx["emoji"]
        bucket["counts"][em] = bucket["counts"].get(em, 0) + 1
        rx_uid = int(rx["user_id"])
        if rx_uid == user_id:
            bucket["mine"] = em
        rx_uname = rx.get("username") or "user"
        bucket["details"].append(
            {
                "emoji": em,
                "user_id": rx_uid,
                "username": rx_uname,
                "display_name": rx.get("display_name") or rx_uname,
                "avatar_color": int(rx.get("avatar_color") or 0),
                "avatar_data": rx.get("avatar_data"),
                "created_at": int(rx["created_at"]),
            }
        )

    # Batch-fetch live polls for any kind='poll' messages in this page
    poll_ids_needed: list[int] = []
    meta_by_msg: dict[int, dict[str, Any] | None] = {}
    for r in rows:
        mid_k = int(r["id"])
        meta_obj = _parse_attachment(r.get("metadata_json")) if r["deleted_at"] is None else None
        meta_by_msg[mid_k] = meta_obj
        if r.get("kind") == "poll" and isinstance(meta_obj, dict) and meta_obj.get("poll_id"):
            poll_ids_needed.append(int(meta_obj["poll_id"]))
    polls_by_id = get_polls_batch(poll_ids_needed, viewer_id=user_id) if poll_ids_needed else {}

    out = []
    for r in rows:
        mid = int(r["id"])
        sid = int(r["sender_id"])
        tick = None
        if sid == user_id:
            allow_read = bool(my_rr) and not dm_peer_restricted
            tick = _compute_tick_from_rec_map(
                receipts_by_msg.get(mid, {}),
                user_id,
                member_ids,
                allow_read_ticks=allow_read,
            )
        is_del = r["deleted_at"] is not None
        uname = r["sender_username"] or "system"
        dname = r["sender_display_name"] or uname
        is_e2ee_row = bool(r.get("e2ee"))
        rid = int(r["reply_to_id"]) if r.get("reply_to_id") else None
        meta_obj = meta_by_msg.get(mid)
        poll_obj = (
            polls_by_id.get(int(meta_obj["poll_id"]))
            if (not is_del and r.get("kind") == "poll" and isinstance(meta_obj, dict) and meta_obj.get("poll_id"))
            else None
        )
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
                "e2ee": is_e2ee_row,
                "envelope": None if (is_del or not is_e2ee_row) else _parse_attachment(r.get("envelope")),
                "key_id": r.get("key_id"),
                "text": "This message was deleted" if is_del else (None if is_e2ee_row else (r["text"] or "")),
                "content": "This message was deleted" if is_del else (None if is_e2ee_row else (r["text"] or "")),
                "attachment": None if is_del else _parse_attachment(r.get("attachment_json")),
                "metadata": meta_obj,
                "poll": poll_obj,
                "is_vanish": bool(r.get("is_vanish")),
                "expires_at": int(r["expires_at"]) if r.get("expires_at") is not None else None,
                "mentions": [] if is_del else _parse_json_list(r.get("mentions_json")),
                "deleted": is_del,
                "deleted_for_all_at": r.get("deleted_for_all_at") or r.get("deleted_at"),
                "deleted_by": r.get("deleted_by"),
                "forwarded": bool(r.get("forwarded_from_id")),
                "forwarded_from_id": r.get("forwarded_from_id"),
                "pinned_at": r.get("pinned_at"),
                "pinned_by": r.get("pinned_by"),
                "blocked_sender": sid in blocked_ids,
                "reply_to_id": r["reply_to_id"],
                "reply_preview": reply_map.get(rid) if rid else None,
                "reactions": reactions_by_msg[mid],
                "ts": int(r["ts"]),
                "created_at": int(r["ts"]),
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


CHAT_THEME_PRESETS: frozenset[str] = frozenset(
    {
        "default_blue",
        "messenger_gradient",
        "berry",
        "emerald",
        "sunset",
        "monochrome",
    }
)


def update_conversation_theme(
    conversation_id: int,
    user_id: int,
    *,
    theme_id: str | None = None,
    quick_emoji: str | None = None,
) -> dict[str, Any]:
    """Validate and update per-conversation theme_id and/or quick_emoji."""
    cur = get_conversation_for_user(conversation_id, user_id)
    if cur is None:
        raise ValueError("Conversation not found")

    new_theme = str(cur.get("theme_id") or "default_blue")
    if theme_id is not None:
        clean_theme = str(theme_id).strip()
        if clean_theme not in CHAT_THEME_PRESETS:
            raise ValueError(f"Invalid theme_id: {clean_theme!r}")
        new_theme = clean_theme

    new_emoji = str(cur.get("quick_emoji") or "👍")
    if quick_emoji is not None:
        clean_emoji = "".join(ch for ch in str(quick_emoji) if ord(ch) >= 32 and ord(ch) != 127).strip()
        if not clean_emoji or len(clean_emoji) > 16:
            raise ValueError("quick_emoji must be 1 to 16 characters")
        new_emoji = clean_emoji

    _run_query(
        """
        UPDATE conversations
        SET theme_id = ?, quick_emoji = ?
        WHERE id = ?
        """,
        (new_theme, new_emoji, conversation_id),
    )
    return {
        "conversation_id": conversation_id,
        "theme_id": new_theme,
        "quick_emoji": new_emoji,
    }


def search_discoverable_users(query: str, exclude_user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    """Search active, discoverable users (min 2 chars, substring + @handle support, exact/prefix first, excludes blockers)."""
    q = query.strip().lstrip("@")
    if len(q) < 2:
        return []
    prefix = f"{q}%"
    contains = f"%{q}%"
    exact = q.lower()
    rows = _run_query(
        """
        SELECT u.id, u.username, u.display_name, u.avatar_color, u.avatar_data,
               (CASE WHEN ct.contact_user_id IS NOT NULL THEN 1 ELSE 0 END) AS is_contact,
               COALESCE(rel.status, 'none') AS relationship_status
        FROM users u
        LEFT JOIN user_settings s ON s.user_id = u.id
        LEFT JOIN contacts ct ON ct.owner_id = ? AND ct.contact_user_id = u.id
        LEFT JOIN relationships rel ON rel.user_id = ? AND rel.target_user_id = u.id
        WHERE u.is_active = 1
              AND u.id != ?
              AND COALESCE(s.discoverable, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.blocker_id = u.id AND b.blocked_id = ?)
              AND (LOWER(u.username) LIKE LOWER(?) OR LOWER(u.display_name) LIKE LOWER(?))
        ORDER BY (CASE WHEN u.username_lower = ? THEN 0 WHEN LOWER(u.username) LIKE LOWER(?) THEN 1 ELSE 2 END), u.username_lower ASC
        LIMIT ?
        """,
        (exclude_user_id, exclude_user_id, exclude_user_id, exclude_user_id, contains, contains, exact, prefix, limit),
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
    rel_row = _run_query(
        "SELECT status FROM relationships WHERE user_id = ? AND target_user_id = ?",
        (viewer_id, uid),
        fetch="one",
    )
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
        "relationship_status": str(rel_row["status"]) if rel_row else "none",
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

ALLOWED_REACTION_EMOJIS = ("❤️", "😆", "😮", "😢", "😠", "👍", "😂", "🙏")


def _validate_reaction_emoji(emoji: str) -> str:
    clean = "".join(ch for ch in str(emoji or "") if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not clean or len(clean) > 16 or any(ch.isspace() or ch in "<>&\"'/\\" or (ch.isascii() and ch.isalpha()) for ch in clean):
        raise ValueError("Unsupported reaction emoji.")
    return clean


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
    new_text: str | None,
    window_minutes: int,
    new_envelope: dict[str, Any] | None = None,
    new_key_id: str | None = None,
) -> dict[str, Any]:
    """Edit a text or E2EE message within edit_window_minutes."""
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
    is_e2ee = bool(row.get("e2ee"))
    if is_e2ee:
        if new_envelope is None:
            raise ValueError("Encrypted messages require an encrypted envelope to edit.")
        env_json = json.dumps(new_envelope, ensure_ascii=False)
        _run_query(
            "UPDATE messages SET text = NULL, envelope = ?, key_id = ?, edited_at = ? WHERE id = ?",
            (env_json, new_key_id or row.get("key_id"), now, message_id),
        )
        return {
            "id": int(row["id"]),
            "conversation_id": int(row["conversation_id"]),
            "e2ee": True,
            "envelope": new_envelope,
            "text": None,
            "edited_at": now,
        }
    _run_query(
        "INSERT INTO message_edits (message_id, old_text, edited_at) VALUES (?, ?, ?)",
        (message_id, row["text"] or "", now),
    )
    _run_query(
        "UPDATE messages SET text = ?, edited_at = ? WHERE id = ?",
        (new_text or "", now, message_id),
    )
    return {
        "id": int(row["id"]),
        "conversation_id": int(row["conversation_id"]),
        "e2ee": False,
        "text": new_text or "",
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
    now = int(time.time())
    _run_query(
        """
        UPDATE messages
        SET deleted_at = ?, deleted_for_all_at = ?, deleted_by = ?,
            text = NULL, envelope = NULL, attachment_json = NULL
        WHERE id = ?
        """,
        (now, now, actor_username, message_id),
    )
    # Mark any linked attachment file deleted and unlink from uploads/
    linked_files = _run_query(
        "SELECT id, path FROM files WHERE message_id = ? AND deleted_at IS NULL",
        (message_id,),
        fetch="all",
    )
    if linked_files:
        _run_query(
            "UPDATE files SET deleted_at = ? WHERE message_id = ?",
            (now, message_id),
        )
        from app import filetransfer as _ft

        for frow in linked_files:
            _ft.file_manager.delete_stored_file(str(frow["path"]))
    return conv_id


def get_conversation_media(
    conversation_id: int,
    user_id: int,
    kind: str = "",
    before_id: int | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Return media, files, or links shared in a conversation (newest first)."""
    limit = max(1, min(100, limit))
    now_ts = int(time.time())
    params: list[Any] = [user_id, conversation_id, now_ts]
    clean_kind = (kind or "").strip().lower()
    if clean_kind == "links":
        where_extra = "AND (m.text LIKE ? OR m.text LIKE ?)"
        params.extend(["%http://%", "%https://%"])
        fetch_limit = limit
    else:
        where_extra = "AND m.kind = 'file' AND m.attachment_json IS NOT NULL"
        # Fetch extra rows when filtering by sub-kind in Python (works identically on SQLite & Postgres)
        fetch_limit = limit * 4 if clean_kind in {"media", "files", "image", "video", "audio", "voice", "file"} else limit

    before_sql = ""
    if before_id is not None:
        before_sql = "AND m.id < ?"
        params.append(before_id)

    params.append(fetch_limit)
    rows = _run_query(
        f"""
        SELECT m.id, m.conversation_id, m.sender_id, m.kind, m.text, m.attachment_json, m.ts,
               u.username AS sender_username, u.display_name AS sender_display_name
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id = ? AND (m.expires_at IS NULL OR m.expires_at > ?) AND m.deleted_at IS NULL AND mh.message_id IS NULL
              {where_extra} {before_sql}
        ORDER BY m.id DESC
        LIMIT ?
        """,
        tuple(params),
        fetch="all",
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        att = _parse_attachment(r.get("attachment_json"))
        att_kind = str(att.get("kind") or "file") if att else ""
        if clean_kind == "media" and att_kind not in {"image", "video"}:
            continue
        if clean_kind == "files" and att_kind in {"image", "video"}:
            continue
        if clean_kind in {"image", "video", "audio", "voice", "file"} and att_kind != clean_kind:
            continue
        out.append(
            {
                "id": int(r["id"]),
                "conversation_id": int(r["conversation_id"]),
                "sender_id": int(r["sender_id"]),
                "sender_username": r["sender_username"] or "system",
                "sender_display_name": r["sender_display_name"] or r["sender_username"] or "system",
                "kind": r["kind"],
                "text": r["text"],
                "attachment": att,
                "ts": int(r["ts"]),
            }
        )
        if len(out) >= limit:
            break
    return out


def get_message_reactions(message_id: int, viewer_id: int | None = None) -> dict[str, Any]:
    """Return {counts: {emoji: count}, mine: emoji|None, details: [...]} for message_id."""
    rows = _run_query(
        """
        SELECT r.user_id, r.emoji, r.created_at, u.username, u.display_name,
               u.avatar_color, u.avatar_data
        FROM reactions r
        LEFT JOIN users u ON u.id = r.user_id
        WHERE r.message_id = ?
        ORDER BY r.created_at ASC
        """,
        (message_id,),
        fetch="all",
    )
    counts: dict[str, int] = {}
    mine: str | None = None
    details: list[dict[str, Any]] = []
    for r in rows:
        em = r["emoji"]
        counts[em] = counts.get(em, 0) + 1
        uid = int(r["user_id"])
        if viewer_id is not None and uid == viewer_id:
            mine = em
        uname = r.get("username") or "user"
        details.append(
            {
                "emoji": em,
                "user_id": uid,
                "username": uname,
                "display_name": r.get("display_name") or uname,
                "avatar_color": int(r.get("avatar_color") or 0),
                "avatar_data": r.get("avatar_data"),
                "created_at": int(r["created_at"]),
            }
        )
    return {"counts": counts, "mine": mine, "details": details}


def toggle_message_reaction(message_id: int, user_id: int, emoji: str) -> tuple[int, dict[str, int]]:
    """Toggle or replace a reaction emoji on message_id. Returns (conversation_id, counts)."""
    clean_emoji = _validate_reaction_emoji(emoji)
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
    if existing is not None and existing["emoji"] == clean_emoji:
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
            (message_id, user_id, clean_emoji, int(time.time())),
        )
    info = get_message_reactions(message_id)
    return int(row["conversation_id"]), info["counts"]


def get_pinned_messages(conversation_id: int, user_id: int) -> list[dict[str, Any]]:
    """Return pinned non-deleted, non-hidden messages for conversation_id (newest pinned first)."""
    cm_row = _run_query(
        "SELECT deleted_before_id FROM conversation_members WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
        fetch="one",
    )
    del_before = int(cm_row["deleted_before_id"] or 0) if cm_row and cm_row.get("deleted_before_id") is not None else 0
    rows = _run_query(
        """
        SELECT m.id, m.conversation_id, m.sender_id, m.kind, m.text, m.e2ee, m.ts,
               m.pinned_at, m.pinned_by, m.attachment_json,
               u.username AS sender_username, u.display_name AS sender_display_name
        FROM messages m
        LEFT JOIN users u ON u.id = m.sender_id
        LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
        WHERE m.conversation_id = ? AND m.id > ? AND m.pinned_at IS NOT NULL AND m.deleted_at IS NULL
              AND mh.message_id IS NULL
        ORDER BY m.pinned_at DESC, m.id DESC
        """,
        (user_id, conversation_id, del_before),
        fetch="all",
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        is_e2ee = bool(r.get("e2ee"))
        att = _parse_attachment(r.get("attachment_json"))
        preview = "🔒 Encrypted message" if is_e2ee else (r["text"] or "")
        if not preview and r["kind"] == "file" and att:
            preview = f"📎 {att.get('name') or att.get('kind') or 'Attachment'}"
        out.append(
            {
                "id": int(r["id"]),
                "conversation_id": int(r["conversation_id"]),
                "sender_id": int(r["sender_id"]),
                "sender_username": r["sender_username"] or "system",
                "sender_display_name": r["sender_display_name"] or r["sender_username"] or "system",
                "kind": r["kind"],
                "e2ee": is_e2ee,
                "text": preview[:140],
                "ts": int(r["ts"]),
                "pinned_at": int(r["pinned_at"]),
                "pinned_by": int(r["pinned_by"]) if r.get("pinned_by") is not None else None,
            }
        )
    return out


def pin_conv_message(conversation_id: int, message_id: int, user_id: int, pinned: bool = True) -> dict[str, Any]:
    """Pin or unpin a message inside a conversation."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found.")
    row = get_message_by_id(message_id)
    if row is None or int(row["conversation_id"]) != conversation_id:
        raise ValueError("Message not found.")
    if row["deleted_at"] is not None and pinned:
        raise ValueError("Cannot pin a deleted message.")
    now = int(time.time()) if pinned else None
    p_by = user_id if pinned else None
    _run_query(
        "UPDATE messages SET pinned_at = ?, pinned_by = ? WHERE id = ?",
        (now, p_by, message_id),
    )
    pinned_list = get_pinned_messages(conversation_id, user_id)
    target_item = next((p for p in pinned_list if p["id"] == message_id), None)
    return {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "pinned": bool(pinned),
        "pinned_at": now,
        "pinned_by": p_by,
        "pinned_message": target_item,
        "pinned_messages": pinned_list,
    }


def forward_conv_message(
    source_msg_id: int,
    target_conv_ids: list[int],
    sender_id: int,
    client_msg_ids: dict[int, str] | None = None,
    envelopes: dict[int, dict[str, Any]] | None = None,
    plaintext: str | None = None,
) -> list[dict[str, Any]]:
    """Forward a readable message to one or more conversations the user belongs to."""
    src = get_message_by_id(source_msg_id)
    if src is None or not is_conversation_member(int(src["conversation_id"]), sender_id):
        raise ValueError("Source message not found.")
    hidden = _run_query(
        "SELECT 1 FROM message_hidden WHERE user_id = ? AND message_id = ?",
        (sender_id, source_msg_id),
        fetch="one",
    )
    if hidden is not None or src.get("deleted_at") is not None:
        raise ValueError("Cannot forward an unavailable or deleted message.")

    clean_targets = []
    seen_targets: set[int] = set()
    for cid in target_conv_ids:
        icid = int(cid)
        if icid not in seen_targets:
            seen_targets.add(icid)
            clean_targets.append(icid)
    if not clean_targets:
        raise ValueError("Select at least one destination conversation.")

    src_e2ee = bool(src.get("e2ee"))
    src_att = _parse_attachment(src.get("attachment_json"))
    src_text = (plaintext if (src_e2ee and plaintext is not None) else (src.get("text") or ""))
    src_kind = src.get("kind") or "text"
    settings = get_runtime_settings()
    user_row = get_user_by_id(sender_id)
    is_admin = bool(user_row and user_row.get("role") in {"admin", "moderator"})
    if not src_e2ee and not is_admin and not src_text and src_att is None:
        raise ValueError("Empty message cannot be forwarded.")

    forwarded_rows: list[dict[str, Any]] = []
    for t_cid in clean_targets:
        conv_info = get_conversation_for_user(t_cid, sender_id)
        if conv_info is None:
            raise ValueError(f"Conversation {t_cid} not found.")
        if conv_info["type"] == "group":
            if conv_info.get("announce_only") and conv_info.get("my_role") != "admin" and not is_admin:
                raise ValueError(f"Only group admins can send messages in '{conv_info.get('name', 'group')}'.")
            rmeta = get_room_meta(conv_info.get("name", ""))
            if rmeta and rmeta["read_only"] and not is_admin:
                raise ValueError(f"Group '{conv_info.get('name', 'group')}' is read-only.")

        cmid = (client_msg_ids or {}).get(t_cid) or f"fwd-{sender_id}-{t_cid}-{source_msg_id}-{int(time.time() * 1000)}"
        env_for_target = (envelopes or {}).get(t_cid)
        if env_for_target is not None:
            saved, _ = save_conv_message(
                t_cid,
                sender_id,
                str(cmid),
                None,
                kind="text",
                e2ee=True,
                envelope=env_for_target,
                key_id=str(env_for_target.get("sender_key_id") or ""),
                forwarded_from_id=source_msg_id,
            )
        else:
            if src_e2ee and plaintext is None:
                raise ValueError("Encrypted DM messages require client-encrypted payload or plaintext for group target.")
            if conv_info["type"] == "dm" and settings.get("require_e2ee_for_dm", True):
                mids = get_conversation_member_ids(t_cid)
                if len(mids) == 2 and all(get_active_user_key(m) is not None for m in mids):
                    raise ValueError("End-to-end encryption envelope required for encrypted DM target.")
            saved, _ = save_conv_message(
                t_cid,
                sender_id,
                str(cmid),
                src_text,
                kind=src_kind,
                attachment=src_att,
                forwarded_from_id=source_msg_id,
            )
        forwarded_rows.append(saved)
    return forwarded_rows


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


def _clean_group_avatar_url(url: str | None) -> str | None:
    if url is None:
        return None
    s = str(url).strip()
    if not s:
        return ""
    if s.startswith("data:image/"):
        if len(s) > 220_000:
            raise ValueError("Avatar image exceeds 200 KB.")
        return s
    if s.startswith(("https://", "http://", "/api/files/", "/static/")):
        return s[:1000]
    raise ValueError("Invalid avatar_url format.")


def create_group_conversation(
    creator_id: int,
    name: str,
    description: str = "",
    member_ids: list[int] | None = None,
    avatar_color: int = 0,
    avatar_url: str | None = None,
) -> dict[str, Any]:
    """Create a group conversation, add eligible members, and save creation system message."""
    clean_name = clean_unicode_name(name)
    if len(clean_name) < 1 or len(clean_name) > 40:
        raise ValueError("Group name must be 1 to 40 characters.")
    clean_desc = clean_unicode_name(description)[:200]
    color = max(0, min(9, int(avatar_color or 0)))
    clean_av = _clean_group_avatar_url(avatar_url) or None
    max_members = int(get_setting("max_group_members"))

    now = int(time.time())
    inv = _gen_invite_code()
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO conversations (type, name, description, avatar_color, avatar_url, created_by, created_at, invite_code, announce_only, admins_edit_only)
            VALUES ('group', ?, ?, ?, ?, ?, ?, ?, 0, 1)
            RETURNING id
            """,
            (clean_name, clean_desc, color, clean_av, creator_id, now, inv),
            fetch="one",
        )
        gid = int(r["id"])
    else:
        gid = int(
            _run_query(
                """
                INSERT INTO conversations (type, name, description, avatar_color, avatar_url, created_by, created_at, invite_code, announce_only, admins_edit_only)
                VALUES ('group', ?, ?, ?, ?, ?, ?, ?, 0, 1)
                """,
                (clean_name, clean_desc, color, clean_av, creator_id, now, inv),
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
        SELECT cm.user_id, cm.role, cm.joined_at, cm.nickname AS member_nickname,
               u.username, u.display_name, u.avatar_color, u.avatar_data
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
        mnick = str(r.get("member_nickname") or "")
        members.append(
            {
                "user_id": uid,
                "username": r["username"],
                "display_name": r["display_name"],
                "nickname": mnick,
                "display_label": mnick or nick_map.get(uid) or r["display_name"] or f"@{r['username']}",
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
        "title": conv["name"],
        "description": conv["description"],
        "avatar_color": int(conv["avatar_color"]),
        "avatar_url": conv.get("avatar_url"),
        "avatar_data": conv.get("avatar_url"),
        "invite_code": conv["invite_code"],
        "my_role": conv["my_role"],
        "announce_only": bool(conv.get("announce_only")),
        "admins_edit_only": bool(conv.get("admins_edit_only", 1)),
        "theme_id": str(conv.get("theme_id") or "default_blue"),
        "quick_emoji": str(conv.get("quick_emoji") or "👍"),
        "members": members,
    }


def update_group_info(group_id: int, actor_id: int, updates: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Update group title/name, description, avatar_color, avatar_url, announce_only, admins_edit_only."""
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
    new_avatar_url = conv.get("avatar_url")
    new_ann = 1 if bool(conv.get("announce_only")) else 0
    new_aeo = 1 if admins_edit_only else 0
    sys_texts: list[str] = []

    raw_name = updates["title"] if ("title" in updates and updates["title"] is not None) else updates.get("name")
    if raw_name is not None:
        clean = clean_unicode_name(raw_name)
        if len(clean) < 1 or len(clean) > 40:
            raise ValueError("Group name must be 1 to 40 characters.")
        if clean != new_name:
            new_name = clean
            actor = get_user_by_id(actor_id)
            aname = actor["display_name"] if actor else "Someone"
            sys_texts.append(f"{aname} changed the group name to {new_name}")
    if "description" in updates and updates["description"] is not None:
        new_desc = clean_unicode_name(updates["description"])[:200]
    if "avatar_color" in updates and updates["avatar_color"] is not None:
        new_color = max(0, min(9, int(updates["avatar_color"])))
    if "avatar_url" in updates:
        if not is_g_admin and admins_edit_only:
            raise ValueError("Only group admins can edit group info.")
        cleaned_av = _clean_group_avatar_url(updates["avatar_url"])
        next_av = cleaned_av if cleaned_av else None
        if next_av != new_avatar_url:
            new_avatar_url = next_av
            actor = get_user_by_id(actor_id)
            aname = actor["display_name"] if actor else "Someone"
            sys_texts.append(f"{aname} updated the group photo" if next_av else f"{aname} removed the group photo")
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
        SET name = ?, description = ?, avatar_color = ?, avatar_url = ?, announce_only = ?, admins_edit_only = ?
        WHERE id = ?
        """,
        (new_name, new_desc, new_color, new_avatar_url, new_ann, new_aeo, group_id),
    )
    for st in sys_texts:
        save_conv_message(
            group_id,
            actor_id,
            f"sys-gupd-{group_id}-{int(time.time())}-{secrets.token_hex(3)}",
            st,
            kind="system",
        )
    return get_group_details(group_id, actor_id) or {}, (sys_texts[-1] if sys_texts else None)


def add_group_members(group_id: int, actor_id: int, user_ids: list[int]) -> tuple[list[int], list[int], list[str]]:
    """Add members to a group (group admins, or any member when admins_edit_only is false)."""
    conv = get_conversation_for_user(group_id, actor_id)
    if conv is None or conv["type"] != "group":
        raise ValueError("Group not found")
    if bool(conv.get("admins_edit_only", 1)) and conv["my_role"] != "admin":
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
    """Remove a member or leave a group. Auto-promotes oldest remaining member if last admin leaves."""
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
            "SELECT user_id FROM conversation_members WHERE conversation_id = ? ORDER BY joined_at ASC, user_id ASC LIMIT 1",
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


def set_group_member_role(group_id: int, actor_id: int, target_user_id: int, role: str) -> str:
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
    actor_u = get_user_by_id(actor_id)
    target_u = get_user_by_id(target_user_id)
    aname = actor_u["display_name"] if actor_u else "Admin"
    tname = target_u["display_name"] if target_u else "member"
    sys_text = f"{aname} made {tname} an admin" if role == "admin" else f"{aname} removed {tname} as admin"
    save_conv_message(
        group_id,
        actor_id,
        f"sys-role-{group_id}-{target_user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        sys_text,
        kind="system",
    )
    return sys_text


def set_conversation_member_nickname(
    conv_id: int, actor_id: int, target_user_id: int, nickname: str
) -> dict[str, Any]:
    """Set or clear a participant's nickname inside a 1:1 or group conversation."""
    if not is_conversation_member(conv_id, actor_id) or not is_conversation_member(conv_id, target_user_id):
        raise ValueError("Conversation or member not found.")
    clean = clean_unicode_name(nickname)
    if len(clean) > 30:
        raise ValueError("Nickname must be 30 characters or less.")
    val = clean if clean else None
    _run_query(
        "UPDATE conversation_members SET nickname = ? WHERE conversation_id = ? AND user_id = ?",
        (val, conv_id, target_user_id),
    )
    actor_u = get_user_by_id(actor_id)
    target_u = get_user_by_id(target_user_id)
    aname = actor_u["display_name"] if actor_u else "Someone"
    tname = target_u["display_name"] if target_u else "user"
    sys_text = f"{aname} set {tname}'s nickname to {clean}" if clean else f"{aname} cleared {tname}'s nickname"
    sys_msg, _ = save_conv_message(
        conv_id,
        actor_id,
        f"sys-nick-{conv_id}-{target_user_id}-{int(time.time())}-{secrets.token_hex(2)}",
        sys_text,
        kind="system",
    )
    return {
        "conversation_id": conv_id,
        "user_id": target_user_id,
        "nickname": clean,
        "sys_text": sys_text,
        "sys_msg": sys_msg,
    }


def parse_conversation_mentions(
    conv_id: int, text: str | None, client_mentions: Any = None
) -> list[dict[str, Any]]:
    """Resolve verified [{user_id, username}] mentions from structured input and @username tokens."""
    members = _run_query(
        """
        SELECT cm.user_id, u.username, u.display_name
        FROM conversation_members cm
        JOIN users u ON u.id = cm.user_id
        WHERE cm.conversation_id = ? AND u.is_active = 1
        """,
        (conv_id,),
        fetch="all",
    )
    by_id = {int(m["user_id"]): m for m in members}
    by_uname = {str(m["username"]).lower(): m for m in members}
    resolved: dict[int, dict[str, Any]] = {}

    if isinstance(client_mentions, list):
        for item in client_mentions:
            if not isinstance(item, dict):
                continue
            uid = item.get("user_id")
            if isinstance(uid, int) and uid in by_id:
                m = by_id[uid]
                resolved[uid] = {"user_id": uid, "username": m["username"]}
            elif isinstance(item.get("username"), str):
                m = by_uname.get(item["username"].lower().lstrip("@"))
                if m is not None:
                    mid = int(m["user_id"])
                    resolved[mid] = {"user_id": mid, "username": m["username"]}

    if text:
        for match in re.finditer(r"(?<!\w)@([A-Za-z0-9_]{2,32})", text):
            m = by_uname.get(match.group(1).lower())
            if m is not None:
                mid = int(m["user_id"])
                resolved[mid] = {"user_id": mid, "username": m["username"]}

    return list(resolved.values())


def parse_mute_duration(value: Any) -> int | None:
    """Convert '15m', '1h', '8h', '24h', 'always', None, or epoch int into muted_until value."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("Invalid muted_until value.")
    if isinstance(value, (int, float)):
        v = int(value)
        if v < 0:
            raise ValueError("Invalid muted_until timestamp.")
        return v
    s = str(value).strip().lower()
    if s in {"off", "none", "null", "unmute"}:
        return None
    if s in {"always", "forever", "0"}:
        return 0
    durations = {"15m": 900, "1h": 3600, "8h": 28800, "24h": 86400}
    if s in durations:
        return int(time.time()) + durations[s]
    raise ValueError("muted_until must be '15m', '1h', '8h', '24h', 'always', null, or epoch timestamp.")


def update_conversation_preferences(
    conversation_id: int, user_id: int, updates: dict[str, Any]
) -> dict[str, Any]:
    """Update is_pinned, muted_until, is_archived, is_unread_marked for a participant."""
    cur = get_conversation_for_user(conversation_id, user_id)
    if cur is None:
        raise ValueError("Conversation not found")

    pinned = 1 if bool(updates.get("is_pinned", updates.get("pinned", cur["pinned"]))) else 0
    archived = 1 if bool(updates.get("is_archived", updates.get("archived", cur["archived"]))) else 0
    unread_marked = 1 if bool(updates.get("is_unread_marked", cur.get("is_unread_marked", False))) else 0
    if "muted_until" in updates:
        muted_until = parse_mute_duration(updates["muted_until"])
    else:
        muted_until = cur["muted_until"]

    _run_query(
        """
        UPDATE conversation_members
        SET pinned = ?, archived = ?, muted_until = ?, is_unread_marked = ?
        WHERE conversation_id = ? AND user_id = ?
        """,
        (pinned, archived, muted_until, unread_marked, conversation_id, user_id),
    )
    updated = get_conversation_for_user(conversation_id, user_id)
    assert updated is not None
    return updated


def accept_message_request(conversation_id: int, user_id: int) -> dict[str, Any]:
    """Accept a pending Message Request, moving it into the main inbox and enabling Seen."""
    cur = get_conversation_for_user(conversation_id, user_id)
    if cur is None:
        raise ValueError("Conversation not found")
    _run_query(
        "UPDATE conversation_members SET is_request = 0, archived = 0 WHERE conversation_id = ? AND user_id = ?",
        (conversation_id, user_id),
    )
    rows = _run_query(
        """
        SELECT c.*, cm.role AS my_role, cm.last_read_message_id, cm.muted_until,
               cm.pinned, cm.archived, cm.is_unread_marked, cm.is_request,
               cm.deleted_before_id, cm.thread_deleted_at
        FROM conversations c
        JOIN conversation_members cm ON cm.conversation_id = c.id
        WHERE c.id = ? AND cm.user_id = ?
        """,
        (conversation_id, user_id),
        fetch="all",
    )
    hydrated = _hydrate_conversation_rows(user_id, rows)
    return hydrated[0] if hydrated else cur


def delete_conversation_thread_for_user(conversation_id: int, user_id: int) -> None:
    """Delete conversation thread history for user_id only without affecting other participants."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found")
    max_row = _run_query(
        "SELECT COALESCE(MAX(id), 0) AS max_id FROM messages WHERE conversation_id = ?",
        (conversation_id,),
        fetch="one",
    )
    max_id = int(max_row["max_id"]) if max_row and max_row.get("max_id") is not None else 0
    now = int(time.time())
    _run_query(
        """
        UPDATE conversation_members
        SET deleted_before_id = ?, thread_deleted_at = ?, pinned = 0, archived = 0,
            is_unread_marked = 0, is_request = 0
        WHERE conversation_id = ? AND user_id = ?
        """,
        (max_id, now, conversation_id, user_id),
    )


def check_dm_spam_heuristic(sender_id: int, conversation_id: int, text: str | None) -> tuple[bool, bool]:
    """Check non-friend DM burst spam / repeated URLs. Returns (rate_limited, should_flag_request)."""
    conv = _run_query("SELECT type FROM conversations WHERE id = ?", (conversation_id,), fetch="one")
    if not conv or conv["type"] != "dm":
        return False, False
    mids = get_conversation_member_ids(conversation_id)
    other_id = next((m for m in mids if m != sender_id), None)
    if other_id is None or are_friends(sender_id, other_id) or _is_in_contacts(other_id, sender_id):
        return False, False

    now = int(time.time())
    recent = _run_query(
        """
        SELECT text, ts FROM messages
        WHERE conversation_id = ? AND sender_id = ? AND ts >= ?
        ORDER BY id DESC LIMIT 10
        """,
        (conversation_id, sender_id, now - 15),
        fetch="all",
    )
    if len(recent) >= 6:
        return True, True
    clean_txt = (text or "").strip().lower()
    if clean_txt:
        dup_count = sum(1 for r in recent if (r.get("text") or "").strip().lower() == clean_txt)
        url_count = len(re.findall(r"https?://\S+", clean_txt))
        if dup_count >= 2 or url_count >= 2:
            _run_query(
                "UPDATE conversation_members SET is_request = 1 WHERE conversation_id = ? AND user_id = ?",
                (conversation_id, other_id),
            )
            return False, True
    return False, False


def _user_rel_card(user_id: int, extra: dict[str, Any] | None = None, online_ids: set[int] | None = None, viewer_id: int | None = None) -> dict[str, Any] | None:
    u = get_user_by_id(user_id)
    if u is None or not u["is_active"]:
        return None
    onl = False
    if viewer_id is not None and online_ids is not None and can_see_presence(viewer_id, user_id):
        onl = user_id in online_ids
    card = {
        "user_id": int(u["id"]),
        "username": u["username"],
        "display_name": u["display_name"],
        "avatar_color": int(u["avatar_color"]),
        "avatar_data": u["avatar_data"],
        "online": onl,
    }
    if extra:
        card.update(extra)
    return card


def get_relationships(user_id: int, online_user_ids: set[int] | None = None) -> dict[str, Any]:
    """Return grouped friends, pending_sent, pending_received, blocked, and restricted lists."""
    rows = _run_query(
        "SELECT target_user_id, status, created_at FROM relationships WHERE user_id = ? ORDER BY updated_at DESC",
        (user_id,),
        fetch="all",
    )
    blocked = list_blocks(user_id)
    res_rows = _run_query(
        "SELECT target_user_id, created_at FROM restricted_users WHERE owner_id = ? ORDER BY created_at DESC",
        (user_id,),
        fetch="all",
    )

    rel_uids = {int(r["target_user_id"]) for r in rows}
    res_uids = {int(r["target_user_id"]) for r in res_rows}
    all_uids = sorted(rel_uids | res_uids | {user_id})

    users_map = _batch_users_map(all_uids)
    settings_map = _batch_settings_map(all_uids)
    online_set = online_user_ids or set()

    blk_rows = _run_query(
        "SELECT blocker_id, blocked_id FROM blocks WHERE blocker_id = ? OR blocked_id = ?",
        (user_id, user_id),
        fetch="all",
    )
    blocked_any = {
        int(b["blocked_id"]) if int(b["blocker_id"]) == user_id else int(b["blocker_id"])
        for b in blk_rows
    }
    rest_rows = _run_query(
        "SELECT owner_id FROM restricted_users WHERE target_user_id = ?",
        (user_id,),
        fetch="all",
    )
    restricted_by_target = {int(rr["owner_id"]) for rr in rest_rows}
    ct_rows = _run_query(
        "SELECT owner_id FROM contacts WHERE contact_user_id = ?",
        (user_id,),
        fetch="all",
    )
    in_target_contacts = {int(cr["owner_id"]) for cr in ct_rows}

    def _build_card(tid: int, extra: dict[str, Any], check_online: bool) -> dict[str, Any] | None:
        u = users_map.get(tid)
        if u is None or not u["is_active"]:
            return None
        onl = False
        if check_online and online_user_ids is not None:
            if _can_see_presence_cached(
                user_id, tid, blocked_any, restricted_by_target, settings_map, in_target_contacts
            ):
                onl = tid in online_set
        card = {
            "user_id": int(u["id"]),
            "username": u["username"],
            "display_name": u["display_name"],
            "avatar_color": int(u["avatar_color"]),
            "avatar_data": u["avatar_data"],
            "online": onl,
        }
        card.update(extra)
        return card

    friends: list[dict[str, Any]] = []
    pending_sent: list[dict[str, Any]] = []
    pending_received: list[dict[str, Any]] = []
    for r in rows:
        tid = int(r["target_user_id"])
        st = r["status"]
        card = _build_card(tid, {"status": st, "created_at": int(r["created_at"])}, True)
        if card is None:
            continue
        if st == "friend":
            friends.append(card)
        elif st == "pending_sent":
            pending_sent.append(card)
        elif st == "pending_received":
            pending_received.append(card)

    restricted = []
    for r in res_rows:
        card = _build_card(int(r["target_user_id"]), {"status": "restricted", "created_at": int(r["created_at"])}, False)
        if card is not None:
            restricted.append(card)

    return {
        "friends": friends,
        "pending_sent": pending_sent,
        "pending_received": pending_received,
        "blocked": blocked,
        "restricted": restricted,
    }


def set_relationship(user_id: int, target_user_id: int, action: str) -> dict[str, Any]:
    """Update friend request, friendship, block, or restrict relationship."""
    if user_id == target_user_id:
        raise ValueError("Cannot modify relationship with yourself.")
    target = get_user_by_id(target_user_id)
    if target is None or not target["is_active"]:
        raise ValueError("User not found.")

    act = (action or "").strip().lower()
    now = int(time.time())

    if act in {"pending", "friend_request", "request"}:
        if _is_blocked_between(user_id, target_user_id):
            raise ValueError("Cannot send friend request to a blocked user.")
        if are_friends(user_id, target_user_id):
            return {"status": "friend", "target_user_id": target_user_id}
        inc = _run_query(
            "SELECT status FROM relationships WHERE user_id = ? AND target_user_id = ?",
            (user_id, target_user_id),
            fetch="one",
        )
        if inc and inc["status"] == "pending_received":
            act = "accept"
        else:
            for uid_a, uid_b, st in ((user_id, target_user_id, "pending_sent"), (target_user_id, user_id, "pending_received")):
                _run_query(
                    """
                    INSERT INTO relationships (user_id, target_user_id, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, target_user_id) DO UPDATE SET status = EXCLUDED.status, updated_at = EXCLUDED.updated_at
                    """,
                    (uid_a, uid_b, st, now, now),
                )
            return {"status": "pending_sent", "target_user_id": target_user_id}

    if act in {"accept", "friend"}:
        if _is_blocked_between(user_id, target_user_id):
            raise ValueError("Cannot accept friend request from a blocked user.")
        if act == "accept":
            inc = _run_query(
                "SELECT status FROM relationships WHERE user_id = ? AND target_user_id = ?",
                (user_id, target_user_id),
                fetch="one",
            )
            if not inc or inc["status"] not in {"pending_received", "friend"}:
                raise ValueError("No pending friend request from this user.")
        for uid_a, uid_b in ((user_id, target_user_id), (target_user_id, user_id)):
            _run_query(
                """
                INSERT INTO relationships (user_id, target_user_id, status, created_at, updated_at)
                VALUES (?, ?, 'friend', ?, ?)
                ON CONFLICT(user_id, target_user_id) DO UPDATE SET status = 'friend', updated_at = EXCLUDED.updated_at
                """,
                (uid_a, uid_b, now, now),
            )
        dm_key = f"{min(user_id, target_user_id)}:{max(user_id, target_user_id)}"
        dm_row = _run_query("SELECT id FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one")
        if dm_row is not None:
            _run_query(
                "UPDATE conversation_members SET is_request = 0 WHERE conversation_id = ?",
                (int(dm_row["id"]),),
            )
        return {"status": "friend", "target_user_id": target_user_id}

    if act in {"decline", "cancel"}:
        _run_query(
            """
            DELETE FROM relationships
            WHERE ((user_id = ? AND target_user_id = ?) OR (user_id = ? AND target_user_id = ?))
              AND status IN ('pending_sent', 'pending_received')
            """,
            (user_id, target_user_id, target_user_id, user_id),
        )
        return {"status": "none", "target_user_id": target_user_id}

    if act in {"block", "blocked"}:
        add_block(user_id, target_user_id)
        _run_query(
            """
            DELETE FROM relationships
            WHERE ((user_id = ? AND target_user_id = ?) OR (user_id = ? AND target_user_id = ?))
              AND status IN ('pending_sent', 'pending_received')
            """,
            (user_id, target_user_id, target_user_id, user_id),
        )
        return {"status": "blocked", "target_user_id": target_user_id}

    if act == "unblock":
        remove_block(user_id, target_user_id)
        return {"status": "none", "target_user_id": target_user_id}

    if act in {"restrict", "restricted"}:
        _run_query(
            """
            INSERT INTO restricted_users (owner_id, target_user_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(owner_id, target_user_id) DO NOTHING
            """,
            (user_id, target_user_id, now),
        )
        dm_key = f"{min(user_id, target_user_id)}:{max(user_id, target_user_id)}"
        dm_row = _run_query("SELECT id FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one")
        if dm_row is not None:
            _run_query(
                "UPDATE conversation_members SET is_request = 1 WHERE conversation_id = ? AND user_id = ?",
                (int(dm_row["id"]), user_id),
            )
        return {"status": "restricted", "target_user_id": target_user_id}

    if act == "unrestrict":
        _run_query(
            "DELETE FROM restricted_users WHERE owner_id = ? AND target_user_id = ?",
            (user_id, target_user_id),
        )
        return {"status": "none", "target_user_id": target_user_id}

    raise ValueError("Unsupported relationship action.")


def remove_relationship(user_id: int, target_user_id: int, kind: str = "all") -> dict[str, bool]:
    """Remove friendship/pending, block, and/or restrict between user_id and target_user_id."""
    k = (kind or "all").strip().lower()
    if k in {"all", "friend", "pending"}:
        _run_query(
            "DELETE FROM relationships WHERE (user_id = ? AND target_user_id = ?) OR (user_id = ? AND target_user_id = ?)",
            (user_id, target_user_id, target_user_id, user_id),
        )
    if k in {"all", "block", "blocked"}:
        remove_block(user_id, target_user_id)
    if k in {"all", "restrict", "restricted"}:
        _run_query(
            "DELETE FROM restricted_users WHERE owner_id = ? AND target_user_id = ?",
            (user_id, target_user_id),
        )
    return {"ok": True}


VALID_USER_REPORT_REASONS = frozenset({"spam", "harassment", "scam", "inappropriate", "other"})


def create_user_report(
    reporter_id: int,
    reason: str,
    target_user_id: int | None = None,
    conversation_id: int | None = None,
    message_id: int | None = None,
    details: str = "",
) -> dict[str, Any]:
    """Submit a user, conversation, or message safety report into user_reports."""
    clean_reason = (reason or "other").strip().lower()
    if clean_reason not in VALID_USER_REPORT_REASONS:
        raise ValueError("Invalid report reason.")
    if target_user_id is None and conversation_id is None and message_id is None:
        raise ValueError("Provide target_user_id, conversation_id, or message_id.")
    if target_user_id is not None and get_user_by_id(int(target_user_id)) is None:
        raise ValueError("Reported user not found.")
    if conversation_id is not None and not is_conversation_member(int(conversation_id), reporter_id):
        raise ValueError("Conversation not found.")
    if message_id is not None:
        msg_row = get_message_by_id(int(message_id))
        if msg_row is None or not is_conversation_member(int(msg_row["conversation_id"]), reporter_id):
            raise ValueError("Reported message not found.")
        if target_user_id is None:
            target_user_id = int(msg_row["sender_id"])
        if conversation_id is None:
            conversation_id = int(msg_row["conversation_id"])

    hour_ago = int(time.time()) - 3600
    cnt_row = _run_query(
        "SELECT COUNT(*) AS cnt FROM user_reports WHERE reporter_id = ? AND created_at >= ?",
        (reporter_id, hour_ago),
        fetch="one",
    )
    if cnt_row and int(cnt_row["cnt"]) >= 10:
        raise ValueError("Report rate limit reached (max 10 reports per hour).")

    now = int(time.time())
    clean_details = str(details or "").strip()[:1000]
    if _use_postgres():
        row = _run_query(
            """
            INSERT INTO user_reports (reporter_id, target_user_id, conversation_id, message_id, reason, details, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?) RETURNING id
            """,
            (reporter_id, target_user_id, conversation_id, message_id, clean_reason, clean_details, now),
            fetch="one",
        )
        rid = int(row["id"])
    else:
        rid = int(
            _run_query(
                """
                INSERT INTO user_reports (reporter_id, target_user_id, conversation_id, message_id, reason, details, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (reporter_id, target_user_id, conversation_id, message_id, clean_reason, clean_details, now),
                fetch="lastrowid",
            )
            or 0
        )
    return {
        "id": rid,
        "reporter_id": reporter_id,
        "target_user_id": target_user_id,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "reason": clean_reason,
        "details": clean_details,
        "status": "open",
        "created_at": now,
    }


def list_user_reports(status: str = "") -> list[dict[str, Any]]:
    """Return read-only safety reports list for admins/moderators."""
    where_sql = ""
    params: list[Any] = []
    if status.strip():
        where_sql = "WHERE r.status = ?"
        params.append(status.strip())
    rows = _run_query(
        f"""
        SELECT r.*, rep.username AS reporter_username, tgt.username AS target_username
        FROM user_reports r
        LEFT JOIN users rep ON rep.id = r.reporter_id
        LEFT JOIN users tgt ON tgt.id = r.target_user_id
        {where_sql}
        ORDER BY r.id DESC
        LIMIT 200
        """,
        tuple(params),
        fetch="all",
    )
    return [dict(r) for r in rows]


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


# --- E2EE User Keys & Encrypted Backup (Phase B) ---


def compute_key_id(public_key_b64: str) -> str:
    """Return the first 16 hex chars of SHA-256 of the raw SPKI public key bytes."""
    import base64

    try:
        raw = base64.b64decode(public_key_b64.strip(), validate=True)
    except Exception:
        raw = public_key_b64.strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def upsert_user_key(
    user_id: int,
    public_key: str,
    device_id: str = "primary",
    backup_blob: str | None = None,
    backup_salt: str | None = None,
    backup_iterations: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Upload or replace a user's active E2EE public key and optional encrypted backup.

    Returns (key_record, key_changed_bool). When replacing a different public key,
    all previous active keys for user_id are marked revoked_at = now.
    """
    clean_pub = str(public_key or "").strip()
    if not clean_pub or len(clean_pub) > 2048:
        raise ValueError("Invalid public_key.")
    clean_dev = str(device_id or "primary").strip()[:64] or "primary"
    key_id = compute_key_id(clean_pub)
    now = int(time.time())

    prev = _run_query(
        "SELECT id, key_id, public_key FROM user_keys WHERE user_id = ? AND revoked_at IS NULL ORDER BY id DESC LIMIT 1",
        (user_id,),
        fetch="one",
    )
    key_changed = False
    if prev is not None and prev["key_id"] == key_id and prev["public_key"] == clean_pub:
        # Same key: only update backup fields if provided
        if backup_blob is not None:
            _run_query(
                """
                UPDATE user_keys
                SET backup_blob = ?, backup_salt = ?, backup_iterations = ?
                WHERE id = ?
                """,
                (backup_blob, backup_salt, backup_iterations, int(prev["id"])),
            )
    else:
        if prev is not None:
            key_changed = True
            _run_query(
                "UPDATE user_keys SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (now, user_id),
            )
        _run_query(
            """
            INSERT INTO user_keys (
                user_id, device_id, public_key, key_id, created_at, revoked_at,
                backup_blob, backup_salt, backup_iterations
            )
            VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                user_id,
                clean_dev,
                clean_pub,
                key_id,
                now,
                backup_blob,
                backup_salt,
                backup_iterations,
            ),
        )

    rec = get_active_user_key(user_id)
    assert rec is not None
    return rec, key_changed


def get_active_user_key(user_id: int) -> dict[str, Any] | None:
    """Return the active (non-revoked) public key for user_id, or None."""
    row = _run_query(
        """
        SELECT user_id, device_id, public_key, key_id, created_at
        FROM user_keys
        WHERE user_id = ? AND revoked_at IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
        fetch="one",
    )
    if row is None:
        return None
    return {
        "user_id": int(row["user_id"]),
        "device_id": row["device_id"],
        "public_key": row["public_key"],
        "key_id": row["key_id"],
        "created_at": int(row["created_at"]),
    }


def get_user_key_backup(user_id: int) -> dict[str, Any] | None:
    """Return the active key + encrypted backup metadata for the owner only."""
    row = _run_query(
        """
        SELECT user_id, device_id, public_key, key_id, created_at,
               backup_blob, backup_salt, backup_iterations
        FROM user_keys
        WHERE user_id = ? AND revoked_at IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
        fetch="one",
    )
    if row is None:
        return None
    return {
        "user_id": int(row["user_id"]),
        "device_id": row["device_id"],
        "public_key": row["public_key"],
        "key_id": row["key_id"],
        "created_at": int(row["created_at"]),
        "has_backup": bool(row.get("backup_blob")),
        "backup_blob": row.get("backup_blob"),
        "backup_salt": row.get("backup_salt"),
        "backup_iterations": int(row["backup_iterations"]) if row.get("backup_iterations") else None,
    }


def delete_user_key_backup(user_id: int) -> bool:
    """Remove the encrypted backup blob from the user's active key."""
    cnt = _run_query(
        """
        UPDATE user_keys
        SET backup_blob = NULL, backup_salt = NULL, backup_iterations = NULL
        WHERE user_id = ? AND revoked_at IS NULL
        """,
        (user_id,),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def get_user_dm_conversations(user_id: int) -> list[tuple[int, int]]:
    """Return [(conversation_id, peer_user_id), ...] for all DMs involving user_id."""
    rows = _run_query(
        """
        SELECT c.id AS conv_id, cm2.user_id AS peer_id
        FROM conversations c
        JOIN conversation_members cm1 ON cm1.conversation_id = c.id AND cm1.user_id = ?
        JOIN conversation_members cm2 ON cm2.conversation_id = c.id AND cm2.user_id != ?
        WHERE c.type = 'dm'
        """,
        (user_id, user_id),
        fetch="all",
    )
    return [(int(r["conv_id"]), int(r["peer_id"])) for r in rows]


# --- Step 5: Shared Albums, Polls & Link Preview Cache ---


def _clean_album_name(name: str) -> str:
    clean = re.sub(r"\s+", " ", "".join(ch for ch in str(name or "") if ord(ch) >= 32 and ord(ch) != 127)).strip()
    if not clean or len(clean) > 60:
        raise ValueError("Album name must be between 1 and 60 characters.")
    return clean


def list_conversation_albums(conversation_id: int, user_id: int) -> list[dict[str, Any]]:
    """Return shared albums and their active attachments for a conversation."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found.")
    albums = _run_query(
        """
        SELECT id, conversation_id, album_name, created_by, created_at
        FROM shared_albums
        WHERE conversation_id = ?
        ORDER BY created_at DESC, id DESC
        """,
        (conversation_id,),
        fetch="all",
    )
    if not albums:
        return []
    album_ids = [int(a["id"]) for a in albums]
    a_ph = _sql_placeholders(len(album_ids))
    items_rows = _run_query(
        f"""
        SELECT ai.album_id, ai.attachment_id, ai.added_by, ai.added_at,
               ma.id AS att_row_id, ma.file_id, ma.media_type, ma.is_hd,
               ma.width, ma.height, ma.thumb, ma.name, ma.mime, ma.size
        FROM shared_album_items ai
        LEFT JOIN message_attachments ma ON ma.file_id = ai.attachment_id
        WHERE ai.album_id IN ({a_ph})
        ORDER BY ai.added_at DESC
        """,
        tuple(album_ids),
        fetch="all",
    )
    by_album: dict[int, list[dict[str, Any]]] = {aid: [] for aid in album_ids}
    for ir in items_rows:
        aid = int(ir["album_id"])
        by_album.setdefault(aid, []).append(
            {
                "attachment_id": str(ir["attachment_id"]),
                "file_id": ir.get("file_id") or str(ir["attachment_id"]),
                "media_type": ir.get("media_type") or "image",
                "is_hd": bool(ir.get("is_hd")),
                "width": ir.get("width"),
                "height": ir.get("height"),
                "thumb": ir.get("thumb"),
                "name": ir.get("name") or "",
                "mime": ir.get("mime") or "application/octet-stream",
                "size": int(ir.get("size") or 0),
                "added_by": int(ir["added_by"]),
                "added_at": int(ir["added_at"]),
            }
        )
    return [
        {
            "id": int(a["id"]),
            "conversation_id": int(a["conversation_id"]),
            "album_name": a["album_name"],
            "created_by": int(a["created_by"]),
            "created_at": int(a["created_at"]),
            "item_count": len(by_album.get(int(a["id"]), [])),
            "items": by_album.get(int(a["id"]), []),
        }
        for a in albums
    ]


def create_or_add_album_items(
    conversation_id: int,
    user_id: int,
    album_name: str,
    attachment_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Create a shared album (if missing) and optionally add media attachment IDs."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found.")
    clean_name = _clean_album_name(album_name)
    now = int(time.time())
    _run_query(
        """
        INSERT INTO shared_albums (conversation_id, album_name, created_by, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(conversation_id, album_name) DO NOTHING
        """,
        (conversation_id, clean_name, user_id, now),
    )
    album_row = _run_query(
        "SELECT id, conversation_id, album_name, created_by, created_at FROM shared_albums WHERE conversation_id = ? AND album_name = ?",
        (conversation_id, clean_name),
        fetch="one",
    )
    assert album_row is not None
    album_id = int(album_row["id"])
    added: list[str] = []
    for raw_aid in (attachment_ids or []):
        aid_str = str(raw_aid or "").strip()
        if not aid_str:
            continue
        # Accept either file_id or integer message_attachments.id
        att_row = _run_query(
            "SELECT file_id FROM message_attachments WHERE conversation_id = ? AND file_id = ?",
            (conversation_id, aid_str),
            fetch="one",
        )
        if att_row is None and aid_str.isdigit():
            att_row = _run_query(
                "SELECT file_id FROM message_attachments WHERE conversation_id = ? AND id = ?",
                (conversation_id, int(aid_str)),
                fetch="one",
            )
        if att_row is None:
            # Also check files table for backward compatibility
            f_row = _run_query(
                "SELECT id FROM files WHERE conversation_id = ? AND id = ? AND deleted_at IS NULL",
                (conversation_id, aid_str),
                fetch="one",
            )
            if f_row is None:
                continue
            resolved_fid = str(f_row["id"])
        else:
            resolved_fid = str(att_row["file_id"])

        _run_query(
            """
            INSERT INTO shared_album_items (album_id, attachment_id, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(album_id, attachment_id) DO NOTHING
            """,
            (album_id, resolved_fid, user_id, now),
        )
        _run_query(
            "UPDATE message_attachments SET album_name = ? WHERE conversation_id = ? AND file_id = ?",
            (clean_name, conversation_id, resolved_fid),
        )
        added.append(resolved_fid)

    albums = list_conversation_albums(conversation_id, user_id)
    found = next((a for a in albums if a["id"] == album_id), None)
    assert found is not None
    return {**found, "added": added}


def remove_album_item(conversation_id: int, user_id: int, album_name: str, attachment_id: str) -> bool:
    """Remove an attachment item from a shared album in a conversation."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found.")
    album_row = _run_query(
        "SELECT id FROM shared_albums WHERE conversation_id = ? AND album_name = ?",
        (conversation_id, str(album_name or "").strip()),
        fetch="one",
    )
    if album_row is None:
        raise ValueError("Album not found.")
    aid_str = str(attachment_id or "").strip()
    album_id = int(album_row["id"])
    cnt = _run_query(
        "DELETE FROM shared_album_items WHERE album_id = ? AND attachment_id = ?",
        (album_id, aid_str),
        fetch="rowcount",
    )
    _run_query(
        "UPDATE message_attachments SET album_name = NULL WHERE conversation_id = ? AND file_id = ? AND album_name = ?",
        (conversation_id, aid_str, str(album_name or "").strip()),
    )
    return bool(cnt and cnt > 0)


def get_polls_batch(poll_ids: list[int], viewer_id: int | None = None) -> dict[int, dict[str, Any]]:
    """Batch-load polls, options, vote counts, percentages, voters, and viewer's selections."""
    clean_ids = sorted({int(pid) for pid in poll_ids if pid})
    if not clean_ids:
        return {}
    p_ph = _sql_placeholders(len(clean_ids))
    p_rows = _run_query(f"SELECT * FROM polls WHERE id IN ({p_ph})", tuple(clean_ids), fetch="all")
    if not p_rows:
        return {}
    opt_rows = _run_query(
        f"SELECT id, poll_id, label, sort_order FROM poll_options WHERE poll_id IN ({p_ph}) ORDER BY sort_order ASC, id ASC",
        tuple(clean_ids),
        fetch="all",
    )
    vote_rows = _run_query(
        f"""
        SELECT pv.poll_id, pv.option_id, pv.user_id, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM poll_votes pv
        LEFT JOIN users u ON u.id = pv.user_id
        WHERE pv.poll_id IN ({p_ph})
        ORDER BY pv.created_at ASC
        """,
        tuple(clean_ids),
        fetch="all",
    )
    opts_by_poll: dict[int, list[dict[str, Any]]] = {pid: [] for pid in clean_ids}
    for o in opt_rows:
        opts_by_poll.setdefault(int(o["poll_id"]), []).append(o)

    votes_by_poll_opt: dict[tuple[int, int], list[dict[str, Any]]] = {}
    voters_by_poll: dict[int, set[int]] = {pid: set() for pid in clean_ids}
    my_opts_by_poll: dict[int, list[int]] = {pid: [] for pid in clean_ids}
    for v in vote_rows:
        pid_v = int(v["poll_id"])
        oid_v = int(v["option_id"])
        uid_v = int(v["user_id"])
        voters_by_poll.setdefault(pid_v, set()).add(uid_v)
        if viewer_id is not None and uid_v == viewer_id:
            my_opts_by_poll.setdefault(pid_v, []).append(oid_v)
        uname = v.get("username") or "user"
        votes_by_poll_opt.setdefault((pid_v, oid_v), []).append(
            {
                "user_id": uid_v,
                "username": uname,
                "display_name": v.get("display_name") or uname,
                "avatar_color": int(v.get("avatar_color") or 0),
                "avatar_data": v.get("avatar_data"),
            }
        )

    out: dict[int, dict[str, Any]] = {}
    for p in p_rows:
        pid = int(p["id"])
        total_voters = len(voters_by_poll.get(pid, set()))
        total_votes = sum(len(votes_by_poll_opt.get((pid, int(o["id"])), [])) for o in opts_by_poll.get(pid, []))
        options_out = []
        for o in opts_by_poll.get(pid, []):
            oid = int(o["id"])
            vlist = votes_by_poll_opt.get((pid, oid), [])
            cnt = len(vlist)
            denom = total_voters if (not bool(p["allow_multiple"]) and total_voters > 0) else max(1, total_voters)
            pct = round((cnt / denom) * 100) if total_voters > 0 else 0
            options_out.append(
                {
                    "id": oid,
                    "label": o["label"],
                    "vote_count": cnt,
                    "percentage": min(100, pct),
                    "voters": vlist,
                }
            )
        out[pid] = {
            "id": pid,
            "conversation_id": int(p["conversation_id"]),
            "message_id": int(p["message_id"]) if p.get("message_id") is not None else None,
            "creator_id": int(p["creator_id"]),
            "question": p["question"],
            "allow_multiple": bool(p["allow_multiple"]),
            "total_voters": total_voters,
            "total_votes": total_votes,
            "my_option_ids": my_opts_by_poll.get(pid, []),
            "options": options_out,
            "created_at": int(p["created_at"]),
        }
    return out


def get_poll_state(poll_id: int, viewer_id: int | None = None) -> dict[str, Any] | None:
    return get_polls_batch([poll_id], viewer_id=viewer_id).get(int(poll_id))


def create_poll(
    conversation_id: int,
    creator_id: int,
    question: str,
    options: list[str],
    allow_multiple: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a poll and its corresponding kind='poll' message. Returns (poll_dict, saved_msg_row)."""
    if not is_conversation_member(conversation_id, creator_id):
        raise ValueError("Conversation not found.")
    clean_q = re.sub(r"\s+", " ", str(question or "")).strip()
    if not clean_q or len(clean_q) > 200:
        raise ValueError("Poll question must be between 1 and 200 characters.")
    clean_opts: list[str] = []
    seen_opts: set[str] = set()
    for raw_opt in options:
        lbl = re.sub(r"\s+", " ", str(raw_opt or "")).strip()
        if not lbl:
            continue
        if len(lbl) > 100:
            raise ValueError("Each poll option must be at most 100 characters.")
        low = lbl.lower()
        if low in seen_opts:
            continue
        seen_opts.add(low)
        clean_opts.append(lbl)
    if len(clean_opts) < 2 or len(clean_opts) > 10:
        raise ValueError("Provide between 2 and 10 unique poll options.")

    now = int(time.time())
    mult_int = 1 if allow_multiple else 0
    if _use_postgres():
        pr = _run_query(
            """
            INSERT INTO polls (conversation_id, message_id, creator_id, question, allow_multiple, created_at)
            VALUES (?, NULL, ?, ?, ?, ?) RETURNING id
            """,
            (conversation_id, creator_id, clean_q, mult_int, now),
            fetch="one",
        )
        poll_id = int(pr["id"])
    else:
        poll_id = int(
            _run_query(
                """
                INSERT INTO polls (conversation_id, message_id, creator_id, question, allow_multiple, created_at)
                VALUES (?, NULL, ?, ?, ?, ?)
                """,
                (conversation_id, creator_id, clean_q, mult_int, now),
                fetch="lastrowid",
            )
            or 0
        )

    for idx, lbl in enumerate(clean_opts):
        _run_query(
            "INSERT INTO poll_options (poll_id, label, sort_order) VALUES (?, ?, ?)",
            (poll_id, lbl, idx),
        )

    cmid = f"poll-{poll_id}-{creator_id}"
    saved_msg, _ = save_conv_message(
        conversation_id,
        creator_id,
        cmid,
        f"📊 Poll: {clean_q}",
        kind="poll",
        ts=now,
        metadata={"poll_id": poll_id, "question": clean_q, "allow_multiple": bool(allow_multiple)},
    )
    _run_query("UPDATE polls SET message_id = ? WHERE id = ?", (int(saved_msg["id"]), poll_id))
    poll_state = get_poll_state(poll_id, viewer_id=creator_id)
    assert poll_state is not None
    return poll_state, saved_msg


def vote_poll(poll_id: int, user_id: int, option_ids: list[int]) -> dict[str, Any]:
    """Cast or update votes for a poll respecting single vs. multi-choice rules."""
    p_row = _run_query("SELECT id, conversation_id, allow_multiple FROM polls WHERE id = ?", (poll_id,), fetch="one")
    if p_row is None:
        raise ValueError("Poll not found.")
    conv_id = int(p_row["conversation_id"])
    if not is_conversation_member(conv_id, user_id):
        raise ValueError("Conversation not found.")
    valid_opt_rows = _run_query("SELECT id FROM poll_options WHERE poll_id = ?", (poll_id,), fetch="all")
    valid_opt_ids = {int(o["id"]) for o in valid_opt_rows}

    clean_sel: list[int] = []
    seen_sel: set[int] = set()
    for oid in option_ids:
        ioid = int(oid)
        if ioid not in valid_opt_ids:
            raise ValueError("Invalid poll option.")
        if ioid not in seen_sel:
            seen_sel.add(ioid)
            clean_sel.append(ioid)

    allow_mult = bool(p_row["allow_multiple"])
    if not allow_mult and len(clean_sel) > 1:
        raise ValueError("This poll only allows selecting one option.")

    now = int(time.time())
    _run_query("DELETE FROM poll_votes WHERE poll_id = ? AND user_id = ?", (poll_id, user_id))
    for ioid in clean_sel:
        _run_query(
            """
            INSERT INTO poll_votes (poll_id, option_id, user_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(poll_id, option_id, user_id) DO NOTHING
            """,
            (poll_id, ioid, user_id, now),
        )
    updated = get_poll_state(poll_id, viewer_id=user_id)
    assert updated is not None
    return updated


def get_cached_link_preview(url: str, max_age_seconds: int = 3600) -> dict[str, Any] | None:
    url_hash = hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()
    row = _run_query("SELECT * FROM link_previews WHERE url_hash = ?", (url_hash,), fetch="one")
    if row is None:
        return None
    if int(time.time()) - int(row["fetched_at"]) > max_age_seconds:
        return None
    return {
        "url": row["url"],
        "title": row["title"],
        "description": row["description"],
        "image_url": row["image_url"],
        "domain": row["domain"],
    }


def save_link_preview(raw_url: str, preview: dict[str, Any]) -> None:
    url_hash = hashlib.sha256(str(raw_url or "").strip().encode("utf-8")).hexdigest()
    _run_query(
        """
        INSERT INTO link_previews (url_hash, url, title, description, image_url, domain, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(url_hash) DO UPDATE SET
            url = EXCLUDED.url,
            title = EXCLUDED.title,
            description = EXCLUDED.description,
            image_url = EXCLUDED.image_url,
            domain = EXCLUDED.domain,
            fetched_at = EXCLUDED.fetched_at
        """,
        (
            url_hash,
            str(preview.get("url") or raw_url)[:2048],
            str(preview.get("title") or "")[:160],
            str(preview.get("description") or "")[:300],
            str(preview["image_url"])[:2048] if preview.get("image_url") else None,
            str(preview.get("domain") or "")[:255],
            int(time.time()),
        ),
    )


# --- Step 6: WebRTC Voice & Video Calls Persistence ---


def create_call_record(conversation_id: int, initiator_id: int, call_type: str = "audio") -> dict[str, Any]:
    """Create a ringing call record and return it."""
    ctype = "video" if str(call_type or "").strip().lower() == "video" else "audio"
    now = int(time.time())
    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO calls (conversation_id, initiator_id, call_type, status, started_at, answered_at, ended_at, duration_sec)
            VALUES (?, ?, ?, 'ringing', ?, NULL, NULL, 0) RETURNING id
            """,
            (conversation_id, initiator_id, ctype, now),
            fetch="one",
        )
        cid = int(r["id"])
    else:
        cid = int(
            _run_query(
                """
                INSERT INTO calls (conversation_id, initiator_id, call_type, status, started_at, answered_at, ended_at, duration_sec)
                VALUES (?, ?, ?, 'ringing', ?, NULL, NULL, 0)
                """,
                (conversation_id, initiator_id, ctype, now),
                fetch="lastrowid",
            )
            or 0
        )
    return {
        "id": cid,
        "conversation_id": int(conversation_id),
        "initiator_id": int(initiator_id),
        "call_type": ctype,
        "status": "ringing",
        "started_at": now,
        "answered_at": None,
        "ended_at": None,
        "duration_sec": 0,
    }


def get_call_record(call_id: int) -> dict[str, Any] | None:
    row = _run_query("SELECT * FROM calls WHERE id = ?", (call_id,), fetch="one")
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "conversation_id": int(row["conversation_id"]),
        "initiator_id": int(row["initiator_id"]),
        "call_type": row["call_type"],
        "status": row["status"],
        "started_at": int(row["started_at"]),
        "answered_at": int(row["answered_at"]) if row.get("answered_at") is not None else None,
        "ended_at": int(row["ended_at"]) if row.get("ended_at") is not None else None,
        "duration_sec": int(row.get("duration_sec") or 0),
    }


def mark_call_ongoing(call_id: int) -> dict[str, Any] | None:
    cur = get_call_record(call_id)
    if cur is None or cur["status"] in {"ended", "missed", "declined"}:
        return cur
    if cur["status"] == "ongoing" and cur["answered_at"] is not None:
        return cur
    now = int(time.time())
    _run_query(
        "UPDATE calls SET status = 'ongoing', answered_at = COALESCE(answered_at, ?) WHERE id = ?",
        (now, call_id),
    )
    return get_call_record(call_id)


def finalize_call_record(call_id: int, final_status: str) -> dict[str, Any] | None:
    """Idempotently finalize a call record as 'ended', 'missed', or 'declined'."""
    cur = get_call_record(call_id)
    if cur is None:
        return None
    if cur["status"] in {"ended", "missed", "declined"}:
        return cur
    st = final_status if final_status in {"ended", "missed", "declined"} else "ended"
    now = int(time.time())
    dur = max(0, now - int(cur["answered_at"])) if (cur["answered_at"] is not None and st == "ended") else 0
    _run_query(
        "UPDATE calls SET status = ?, ended_at = ?, duration_sec = ? WHERE id = ?",
        (st, now, dur, call_id),
    )
    return get_call_record(call_id)


def list_user_calls(user_id: int, limit: int = 40) -> list[dict[str, Any]]:
    """Return recent calls involving conversations the user belongs to (batch hydrated)."""
    lim = max(1, min(100, int(limit)))
    rows = _run_query(
        """
        SELECT cl.*, c.type AS conv_type, c.name AS conv_name, c.avatar_color AS conv_avatar_color,
               c.avatar_url AS conv_avatar_url
        FROM calls cl
        JOIN conversations c ON c.id = cl.conversation_id
        JOIN conversation_members cm ON cm.conversation_id = cl.conversation_id AND cm.user_id = ?
        ORDER BY cl.started_at DESC, cl.id DESC
        LIMIT ?
        """,
        (user_id, lim),
        fetch="all",
    )
    if not rows:
        return []
    conv_ids = sorted({int(r["conversation_id"]) for r in rows})
    c_ph = _sql_placeholders(len(conv_ids))
    mem_rows = _run_query(
        f"SELECT conversation_id, user_id FROM conversation_members WHERE conversation_id IN ({c_ph})",
        tuple(conv_ids),
        fetch="all",
    )
    members_by_conv: dict[int, list[int]] = {}
    all_uids: set[int] = {user_id}
    for mr in mem_rows:
        members_by_conv.setdefault(int(mr["conversation_id"]), []).append(int(mr["user_id"]))
        all_uids.add(int(mr["user_id"]))
    for r in rows:
        all_uids.add(int(r["initiator_id"]))

    users_map = _batch_users_map(sorted(all_uids))
    nick_map = get_contact_nickname_map(user_id)

    out: list[dict[str, Any]] = []
    for r in rows:
        cid = int(r["conversation_id"])
        init_id = int(r["initiator_id"])
        is_dm = r["conv_type"] == "dm"
        other_user = None
        title = r["conv_name"] or "Group"
        if is_dm:
            other_id = next((m for m in members_by_conv.get(cid, []) if m != user_id), None)
            if other_id is not None and other_id in users_map:
                ou = users_map[other_id]
                lbl = nick_map.get(other_id) or ou["display_name"] or f"@{ou['username']}"
                title = lbl
                other_user = {
                    "id": other_id,
                    "username": ou["username"],
                    "display_name": ou["display_name"],
                    "display_label": lbl,
                    "avatar_color": int(ou["avatar_color"] or 0),
                    "avatar_data": ou["avatar_data"],
                }
        init_u = users_map.get(init_id)
        direction = "outgoing" if init_id == user_id else "incoming"
        out.append(
            {
                "id": int(r["id"]),
                "call_id": int(r["id"]),
                "conversation_id": cid,
                "conv_type": r["conv_type"],
                "title": title,
                "avatar_color": int(other_user["avatar_color"] if other_user else (r["conv_avatar_color"] or 0)),
                "avatar_data": other_user["avatar_data"] if other_user else r.get("conv_avatar_url"),
                "other_user": other_user,
                "initiator_id": init_id,
                "initiator_name": (init_u["display_name"] or init_u["username"]) if init_u else "user",
                "direction": direction,
                "call_type": r["call_type"],
                "status": r["status"],
                "started_at": int(r["started_at"]),
                "answered_at": int(r["answered_at"]) if r.get("answered_at") is not None else None,
                "ended_at": int(r["ended_at"]) if r.get("ended_at") is not None else None,
                "duration_sec": int(r.get("duration_sec") or 0),
            }
        )
    return out


# --- Step 7: 24h Stories, 60-Char Notes, Vanish Mode & Disappearing Messages ---

ALLOWED_DISAPPEARING_SECS: frozenset[int] = frozenset({300, 3600, 86400, 604800})
ALLOWED_STORY_GRADIENTS: frozenset[str] = frozenset(
    {
        "gradient_blue",
        "gradient_messenger",
        "gradient_sunset",
        "gradient_emerald",
        "gradient_berry",
        "gradient_dark",
    }
)


def _get_visible_peer_ids(user_id: int) -> set[int]:
    """Return user_ids allowed to share Stories/Notes with user_id (friends + conv peers, excluding blocks)."""
    peers: set[int] = set()
    rel_rows = _run_query(
        "SELECT target_user_id FROM relationships WHERE user_id = ? AND status = 'friend'",
        (user_id,),
        fetch="all",
    )
    for r in rel_rows:
        peers.add(int(r["target_user_id"]))
    cm_rows = _run_query(
        """
        SELECT DISTINCT cm2.user_id
        FROM conversation_members cm1
        JOIN conversation_members cm2 ON cm2.conversation_id = cm1.conversation_id
        WHERE cm1.user_id = ? AND cm2.user_id != ?
        """,
        (user_id, user_id),
        fetch="all",
    )
    for r in cm_rows:
        peers.add(int(r["user_id"]))
    blk_rows = _run_query(
        "SELECT blocker_id, blocked_id FROM blocks WHERE blocker_id = ? OR blocked_id = ?",
        (user_id, user_id),
        fetch="all",
    )
    blocked_any = {
        int(b["blocked_id"]) if int(b["blocker_id"]) == user_id else int(b["blocker_id"])
        for b in blk_rows
    }
    return {p for p in peers if p not in blocked_any and p != user_id}


def create_story(
    author_id: int,
    media_type: str = "text",
    media_url: str | None = None,
    caption: str = "",
    bg_style: str = "gradient_blue",
    music_label: str = "",
    ttl_seconds: int = 86400,
) -> dict[str, Any]:
    """Create a 24-hour ephemeral story."""
    mt = str(media_type or "text").strip().lower()
    if mt not in {"text", "image", "video"}:
        raise ValueError("media_type must be 'text', 'image', or 'video'.")
    clean_cap = str(caption or "").strip()[:300]
    clean_url = str(media_url or "").strip()[:1024] or None
    if clean_url is not None and not (
        clean_url.startswith("/") or clean_url.startswith("https://") or clean_url.startswith("http://")
    ):
        raise ValueError("Invalid media_url scheme.")
    if mt == "text" and not clean_cap:
        raise ValueError("Text story caption cannot be empty.")
    if mt in {"image", "video"} and not clean_url:
        raise ValueError("Media story requires media_url.")
    bg = str(bg_style or "gradient_blue").strip()
    if bg not in ALLOWED_STORY_GRADIENTS:
        bg = "gradient_blue"
    music = str(music_label or "").strip()[:80]
    now = int(time.time())
    expires = now + max(60, int(ttl_seconds))

    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO stories (author_id, media_type, media_url, caption, bg_style, music_label, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
            """,
            (author_id, mt, clean_url, clean_cap, bg, music, now, expires),
            fetch="one",
        )
        sid = int(r["id"])
    else:
        sid = int(
            _run_query(
                """
                INSERT INTO stories (author_id, media_type, media_url, caption, bg_style, music_label, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (author_id, mt, clean_url, clean_cap, bg, music, now, expires),
                fetch="lastrowid",
            )
            or 0
        )
    u = get_user_by_id(author_id) or {}
    return {
        "id": sid,
        "author_id": author_id,
        "author_username": u.get("username", "user"),
        "author_display_name": u.get("display_name") or u.get("username", "user"),
        "media_type": mt,
        "media_url": clean_url,
        "caption": clean_cap,
        "bg_style": bg,
        "music_label": music,
        "created_at": now,
        "expires_at": expires,
        "view_count": 0,
        "viewed_by_me": True,
    }


def list_active_stories(viewer_id: int) -> list[dict[str, Any]]:
    """Return active non-expired stories grouped by author (self + friends/peers, excluding blocks)."""
    now = int(time.time())
    visible_uids = sorted(_get_visible_peer_ids(viewer_id) | {viewer_id})
    ph = _sql_placeholders(len(visible_uids))
    rows = _run_query(
        f"""
        SELECT * FROM stories
        WHERE author_id IN ({ph}) AND expires_at > ?
        ORDER BY created_at ASC, id ASC
        """,
        (*visible_uids, now),
        fetch="all",
    )
    if not rows:
        return []
    sids = [int(r["id"]) for r in rows]
    s_ph = _sql_placeholders(len(sids))
    v_rows = _run_query(
        f"SELECT story_id, viewer_id FROM story_views WHERE story_id IN ({s_ph})",
        tuple(sids),
        fetch="all",
    )
    views_map: dict[int, set[int]] = {sid: set() for sid in sids}
    for vr in v_rows:
        views_map.setdefault(int(vr["story_id"]), set()).add(int(vr["viewer_id"]))

    users_map = _batch_users_map(sorted({int(r["author_id"]) for r in rows}))
    groups: dict[int, dict[str, Any]] = {}
    for r in rows:
        aid = int(r["author_id"])
        sid = int(r["id"])
        u = users_map.get(aid)
        if u is None:
            continue
        vset = views_map.get(sid, set())
        viewed_by_me = (aid == viewer_id) or (viewer_id in vset)
        item = {
            "id": sid,
            "author_id": aid,
            "media_type": r["media_type"],
            "media_url": r["media_url"],
            "caption": r["caption"],
            "bg_style": r["bg_style"],
            "music_label": r.get("music_label") or "",
            "created_at": int(r["created_at"]),
            "expires_at": int(r["expires_at"]),
            "view_count": len(vset),
            "viewed_by_me": viewed_by_me,
        }
        grp = groups.get(aid)
        if grp is None:
            grp = {
                "author_id": aid,
                "username": u["username"],
                "display_name": u["display_name"] or u["username"],
                "avatar_color": int(u["avatar_color"] or 0),
                "avatar_data": u["avatar_data"],
                "is_self": aid == viewer_id,
                "has_unviewed": False,
                "stories": [],
            }
            groups[aid] = grp
        grp["stories"].append(item)
        if not viewed_by_me:
            grp["has_unviewed"] = True

    out = list(groups.values())
    out.sort(key=lambda g: (0 if g["is_self"] else (1 if g["has_unviewed"] else 2), -(g["stories"][-1]["created_at"])))
    return out


def get_story_by_id(story_id: int) -> dict[str, Any] | None:
    row = _run_query("SELECT * FROM stories WHERE id = ?", (story_id,), fetch="one")
    if row is None:
        return None
    if int(row["expires_at"]) <= int(time.time()):
        return None
    return dict(row)


def record_story_view(story_id: int, viewer_id: int) -> dict[str, Any]:
    """Idempotently record a story view."""
    st = get_story_by_id(story_id)
    if st is None:
        raise ValueError("Story not found.")
    author_id = int(st["author_id"])
    if _is_blocked_between(viewer_id, author_id):
        raise ValueError("Story not found.")
    if viewer_id != author_id:
        _run_query(
            """
            INSERT INTO story_views (story_id, viewer_id, viewed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(story_id, viewer_id) DO NOTHING
            """,
            (story_id, viewer_id, int(time.time())),
        )
    cnt_row = _run_query("SELECT COUNT(*) AS cnt FROM story_views WHERE story_id = ?", (story_id,), fetch="one")
    return {"ok": True, "story_id": story_id, "view_count": int(cnt_row["cnt"]) if cnt_row else 0}


def get_story_viewers(story_id: int, requester_id: int) -> list[dict[str, Any]]:
    """Author-only list of viewers and viewed_at timestamps."""
    st = get_story_by_id(story_id)
    if st is None:
        raise ValueError("Story not found.")
    if int(st["author_id"]) != requester_id:
        raise PermissionError("Only the story author can see viewers.")
    rows = _run_query(
        """
        SELECT sv.viewer_id, sv.viewed_at, u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM story_views sv
        JOIN users u ON u.id = sv.viewer_id
        WHERE sv.story_id = ?
        ORDER BY sv.viewed_at DESC
        """,
        (story_id,),
        fetch="all",
    )
    return [
        {
            "user_id": int(r["viewer_id"]),
            "username": r["username"],
            "display_name": r["display_name"] or r["username"],
            "avatar_color": int(r["avatar_color"] or 0),
            "avatar_data": r["avatar_data"],
            "viewed_at": int(r["viewed_at"]),
        }
        for r in rows
    ]


def delete_story(story_id: int, requester_id: int) -> bool:
    row = _run_query("SELECT author_id FROM stories WHERE id = ?", (story_id,), fetch="one")
    if row is None:
        raise ValueError("Story not found.")
    if int(row["author_id"]) != requester_id:
        raise PermissionError("Only the story author can delete this story.")
    _run_query("DELETE FROM story_views WHERE story_id = ?", (story_id,))
    _run_query("DELETE FROM stories WHERE id = ?", (story_id,))
    return True


def upsert_user_note(user_id: int, content: str, ttl_seconds: int = 86400) -> dict[str, Any]:
    """Create or replace a user's 24h note (strictly 1..60 chars)."""
    clean = re.sub(r"\s+", " ", str(content or "")).strip()
    if len(clean) < 1 or len(clean) > 60:
        raise ValueError("Note must be between 1 and 60 characters.")
    now = int(time.time())
    expires = now + max(60, int(ttl_seconds))
    _run_query(
        """
        INSERT INTO user_notes (user_id, content, created_at, expires_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            content = EXCLUDED.content,
            created_at = EXCLUDED.created_at,
            expires_at = EXCLUDED.expires_at
        """,
        (user_id, clean, now, expires),
    )
    u = get_user_by_id(user_id) or {}
    return {
        "user_id": user_id,
        "username": u.get("username", "user"),
        "display_name": u.get("display_name") or u.get("username", "user"),
        "avatar_color": int(u.get("avatar_color") or 0),
        "avatar_data": u.get("avatar_data"),
        "content": clean,
        "created_at": now,
        "expires_at": expires,
        "is_self": True,
    }


def list_active_notes(viewer_id: int) -> list[dict[str, Any]]:
    """Return active non-expired notes from self + visible peers (excluding blocked/restricted-by-peer)."""
    now = int(time.time())
    visible_uids = sorted(_get_visible_peer_ids(viewer_id) | {viewer_id})
    ph = _sql_placeholders(len(visible_uids))
    rows = _run_query(
        f"""
        SELECT n.user_id, n.content, n.created_at, n.expires_at,
               u.username, u.display_name, u.avatar_color, u.avatar_data
        FROM user_notes n
        JOIN users u ON u.id = n.user_id
        WHERE n.user_id IN ({ph}) AND n.expires_at > ?
        ORDER BY n.created_at DESC
        """,
        (*visible_uids, now),
        fetch="all",
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        uid = int(r["user_id"])
        if uid != viewer_id and is_restricted(uid, viewer_id):
            continue
        out.append(
            {
                "user_id": uid,
                "username": r["username"],
                "display_name": r["display_name"] or r["username"],
                "avatar_color": int(r["avatar_color"] or 0),
                "avatar_data": r["avatar_data"],
                "content": r["content"],
                "created_at": int(r["created_at"]),
                "expires_at": int(r["expires_at"]),
                "is_self": uid == viewer_id,
            }
        )
    out.sort(key=lambda x: (0 if x["is_self"] else 1, -x["created_at"]))
    return out


def delete_user_note(user_id: int) -> bool:
    cnt = _run_query("DELETE FROM user_notes WHERE user_id = ?", (user_id,), fetch="rowcount")
    return bool(cnt and cnt > 0)


def update_conversation_ephemeral(
    conversation_id: int,
    user_id: int,
    *,
    vanish_mode: bool | None = None,
    disappearing_sec: Any = ...,
) -> dict[str, Any]:
    """Update vanish_mode and/or disappearing_sec on a conversation."""
    conv = get_conversation_for_user(conversation_id, user_id)
    if conv is None:
        raise ValueError("Conversation not found.")
    new_vanish = bool(conv.get("vanish_mode")) if vanish_mode is None else bool(vanish_mode)
    if disappearing_sec is ...:
        new_disp = conv.get("disappearing_sec")
    elif disappearing_sec is None or disappearing_sec == 0:
        new_disp = None
    else:
        dv = int(disappearing_sec)
        if dv not in ALLOWED_DISAPPEARING_SECS:
            raise ValueError("disappearing_sec must be null, 300, 3600, 86400, or 604800.")
        new_disp = dv
    _run_query(
        "UPDATE conversations SET vanish_mode = ?, disappearing_sec = ? WHERE id = ?",
        (1 if new_vanish else 0, new_disp, conversation_id),
    )
    return {
        "conversation_id": conversation_id,
        "vanish_mode": new_vanish,
        "disappearing_sec": new_disp,
    }


def clear_seen_vanish_messages(conversation_id: int, user_id: int, *, clear_all_vanish: bool = False) -> list[int]:
    """Purge seen vanish messages (or all vanish messages if clear_all_vanish=True) keeping normal messages intact."""
    if not is_conversation_member(conversation_id, user_id):
        raise ValueError("Conversation not found.")
    if clear_all_vanish:
        rows = _run_query(
            "SELECT id FROM messages WHERE conversation_id = ? AND is_vanish = 1",
            (conversation_id,),
            fetch="all",
        )
    else:
        # Delete vanish messages that have been seen/read by at least one recipient OR by viewer
        rows = _run_query(
            """
            SELECT DISTINCT m.id
            FROM messages m
            LEFT JOIN message_receipts mr ON mr.message_id = m.id AND mr.read_at IS NOT NULL
            LEFT JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
            WHERE m.conversation_id = ?
              AND m.is_vanish = 1
              AND (mr.message_id IS NOT NULL OR (m.sender_id != ? AND m.id <= COALESCE(cm.last_read_message_id, 0)))
            """,
            (user_id, conversation_id, user_id),
            fetch="all",
        )
    ids = [int(r["id"]) for r in rows]
    if not ids:
        return []
    ph = _sql_placeholders(len(ids))
    _run_query(f"DELETE FROM message_receipts WHERE message_id IN ({ph})", tuple(ids))
    _run_query(f"DELETE FROM reactions WHERE message_id IN ({ph})", tuple(ids))
    _run_query(f"DELETE FROM message_hidden WHERE message_id IN ({ph})", tuple(ids))
    _run_query(f"DELETE FROM messages WHERE id IN ({ph})", tuple(ids))
    return ids


def purge_expired_ephemeral(now_ts: int | None = None) -> dict[str, int]:
    """Purge expired disappearing messages, stories, story_views, and notes."""
    now = int(now_ts if now_ts is not None else time.time())
    exp_msgs = _run_query(
        "SELECT id FROM messages WHERE expires_at IS NOT NULL AND expires_at <= ?",
        (now,),
        fetch="all",
    )
    msg_ids = [int(r["id"]) for r in exp_msgs]
    if msg_ids:
        m_ph = _sql_placeholders(len(msg_ids))
        _run_query(f"DELETE FROM message_receipts WHERE message_id IN ({m_ph})", tuple(msg_ids))
        _run_query(f"DELETE FROM reactions WHERE message_id IN ({m_ph})", tuple(msg_ids))
        _run_query(f"DELETE FROM message_hidden WHERE message_id IN ({m_ph})", tuple(msg_ids))
        _run_query(f"DELETE FROM messages WHERE id IN ({m_ph})", tuple(msg_ids))

    exp_stories = _run_query("SELECT id FROM stories WHERE expires_at <= ?", (now,), fetch="all")
    s_ids = [int(r["id"]) for r in exp_stories]
    if s_ids:
        s_ph = _sql_placeholders(len(s_ids))
        _run_query(f"DELETE FROM story_views WHERE story_id IN ({s_ph})", tuple(s_ids))
        _run_query(f"DELETE FROM stories WHERE id IN ({s_ph})", tuple(s_ids))

    n_del = _run_query("DELETE FROM user_notes WHERE expires_at <= ?", (now,), fetch="rowcount")
    return {
        "messages_purged": len(msg_ids),
        "stories_purged": len(s_ids),
        "notes_purged": int(n_del or 0),
    }


# --- Step 8: E2EE Encrypted Secret Backup, App Lock, Multi-Device & Unified Search ---


def upsert_user_key_backup(
    user_id: int,
    *,
    backup_version: int = 1,
    kdf_salt_b64: str,
    kdf_iterations: int,
    iv_b64: str,
    ciphertext_b64: str,
    key_fingerprint: str = "",
    backup_type: str = "pin",
) -> dict[str, Any]:
    """Store opaque client-encrypted E2EE backup blob (server never sees plaintext keys/passphrase)."""
    if int(kdf_iterations) < 100000 or int(kdf_iterations) > 2000000:
        raise ValueError("kdf_iterations must be between 100000 and 2000000.")
    btype = "recovery_key" if str(backup_type).strip().lower() == "recovery_key" else "pin"
    if not kdf_salt_b64 or len(kdf_salt_b64) > 256:
        raise ValueError("Invalid kdf_salt_b64.")
    if not iv_b64 or len(iv_b64) > 128:
        raise ValueError("Invalid iv_b64.")
    if not ciphertext_b64 or len(ciphertext_b64) > 65536:
        raise ValueError("Invalid ciphertext_b64.")
    import base64 as _b64
    import binascii as _binascii
    for _field, _val in (
        ("kdf_salt_b64", kdf_salt_b64),
        ("iv_b64", iv_b64),
        ("ciphertext_b64", ciphertext_b64),
    ):
        try:
            _b64.b64decode(_val, validate=True)
        except (_binascii.Error, ValueError) as exc:
            raise ValueError(f"Invalid base64 in {_field}.") from exc
    now = int(time.time())
    fp = str(key_fingerprint or "")[:128]
    _run_query(
        """
        INSERT INTO user_key_backups (
            user_id, backup_version, kdf_salt_b64, kdf_iterations,
            iv_b64, ciphertext_b64, key_fingerprint, backup_type, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            backup_version = EXCLUDED.backup_version,
            kdf_salt_b64 = EXCLUDED.kdf_salt_b64,
            kdf_iterations = EXCLUDED.kdf_iterations,
            iv_b64 = EXCLUDED.iv_b64,
            ciphertext_b64 = EXCLUDED.ciphertext_b64,
            key_fingerprint = EXCLUDED.key_fingerprint,
            backup_type = EXCLUDED.backup_type,
            updated_at = EXCLUDED.updated_at
        """,
        (user_id, int(backup_version), kdf_salt_b64, int(kdf_iterations), iv_b64, ciphertext_b64, fp, btype, now),
    )
    return {
        "user_id": user_id,
        "backup_version": int(backup_version),
        "kdf_iterations": int(kdf_iterations),
        "key_fingerprint": fp,
        "backup_type": btype,
        "updated_at": now,
    }


def get_user_key_backup_v2(user_id: int) -> dict[str, Any] | None:
    row = _run_query("SELECT * FROM user_key_backups WHERE user_id = ?", (user_id,), fetch="one")
    if row is None:
        return None
    return {
        "user_id": int(row["user_id"]),
        "backup_version": int(row["backup_version"]),
        "kdf_salt_b64": row["kdf_salt_b64"],
        "kdf_iterations": int(row["kdf_iterations"]),
        "iv_b64": row["iv_b64"],
        "ciphertext_b64": row["ciphertext_b64"],
        "key_fingerprint": row["key_fingerprint"] or "",
        "backup_type": row["backup_type"] or "pin",
        "updated_at": int(row["updated_at"]),
    }


def delete_user_key_backup_v2(user_id: int) -> bool:
    cnt = _run_query("DELETE FROM user_key_backups WHERE user_id = ?", (user_id,), fetch="rowcount")
    return bool(cnt and cnt > 0)


_APP_LOCK_ITERS = 120000
ALLOWED_APP_LOCK_TIMEOUTS: frozenset[int] = frozenset({0, 60, 300, 900})


def _hash_pin_pbkdf2(pin: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, _APP_LOCK_ITERS)
    import base64 as _b64
    return f"pbkdf2_sha256${_APP_LOCK_ITERS}${_b64.b64encode(salt).decode('ascii')}${_b64.b64encode(dk).decode('ascii')}"


def _verify_pin_pbkdf2(pin: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("pbkdf2_sha256$"):
        return False
    parts = stored.split("$")
    if len(parts) != 4:
        return False
    import base64 as _b64
    try:
        iters = int(parts[1])
        salt = _b64.b64decode(parts[2])
        expected = _b64.b64decode(parts[3])
    except Exception:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, iters)
    return hmac.compare_digest(dk, expected)


def get_app_lock_status(user_id: int) -> dict[str, Any]:
    row = _run_query(
        "SELECT app_lock_hash, app_lock_timeout_sec FROM user_settings WHERE user_id = ?",
        (user_id,),
        fetch="one",
    )
    if row is None:
        return {"enabled": False, "timeout_sec": 0}
    return {
        "enabled": bool(row.get("app_lock_hash")),
        "timeout_sec": int(row.get("app_lock_timeout_sec") or 0),
    }


def set_app_lock(
    user_id: int,
    *,
    enabled: bool,
    pin: str | None = None,
    current_pin: str | None = None,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    tsec = int(timeout_sec)
    if tsec not in ALLOWED_APP_LOCK_TIMEOUTS:
        raise ValueError("timeout_sec must be 0, 60, 300, or 900.")
    row = _run_query(
        "SELECT app_lock_hash FROM user_settings WHERE user_id = ?",
        (user_id,),
        fetch="one",
    )
    existing_hash = row.get("app_lock_hash") if row else None
    if existing_hash:
        if not current_pin or not _verify_pin_pbkdf2(str(current_pin), existing_hash):
            raise PermissionError("Current PIN is incorrect.")

    if not enabled:
        new_hash = None
    else:
        clean_pin = str(pin or "").strip()
        if clean_pin:
            if len(clean_pin) < 4 or len(clean_pin) > 16:
                raise ValueError("PIN must be between 4 and 16 characters.")
            new_hash = _hash_pin_pbkdf2(clean_pin)
        elif existing_hash:
            new_hash = existing_hash
        else:
            raise ValueError("PIN is required to enable App Lock.")

    _run_query(
        """
        INSERT INTO user_settings (user_id, last_seen_visibility, read_receipts, discoverable, who_can_message, show_active, app_lock_hash, app_lock_timeout_sec)
        VALUES (?, 'everyone', 1, 1, 'everyone', 1, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            app_lock_hash = EXCLUDED.app_lock_hash,
            app_lock_timeout_sec = EXCLUDED.app_lock_timeout_sec
        """,
        (user_id, new_hash, tsec),
    )
    return {"enabled": bool(new_hash), "timeout_sec": tsec}


def verify_app_lock_pin(user_id: int, pin: str) -> bool:
    row = _run_query(
        "SELECT app_lock_hash FROM user_settings WHERE user_id = ?",
        (user_id,),
        fetch="one",
    )
    if row is None or not row.get("app_lock_hash"):
        return True
    return _verify_pin_pbkdf2(str(pin or "").strip(), row["app_lock_hash"])


def register_user_device(
    user_id: int,
    *,
    platform: str = "web",
    device_name: str = "Web Browser",
    push_token: str | None = None,
    identity_pub_key: str | None = None,
    existing_device_id: int | None = None,
) -> dict[str, Any]:
    plat = str(platform or "web").strip().lower()
    if plat not in {"web", "ios", "android", "desktop"}:
        plat = "web"
    dname = str(device_name or "Web Browser").strip()[:100]
    ptok = str(push_token).strip()[:512] if push_token else None
    pubk = str(identity_pub_key).strip()[:1024] if identity_pub_key else None
    now = int(time.time())

    if existing_device_id is not None:
        cur = _run_query(
            "SELECT * FROM user_devices WHERE id = ? AND user_id = ? AND is_revoked = 0",
            (int(existing_device_id), user_id),
            fetch="one",
        )
        if cur is not None:
            _run_query(
                "UPDATE user_devices SET platform = ?, device_name = ?, push_token = COALESCE(?, push_token), identity_pub_key = COALESCE(?, identity_pub_key), last_active_at = ? WHERE id = ?",
                (plat, dname, ptok, pubk, now, int(existing_device_id)),
            )
            return {
                "id": int(existing_device_id),
                "device_id": int(existing_device_id),
                "user_id": user_id,
                "platform": plat,
                "device_name": dname,
                "is_revoked": False,
                "last_active_at": now,
                "created_at": int(cur["created_at"]),
            }

    if _use_postgres():
        r = _run_query(
            """
            INSERT INTO user_devices (user_id, platform, device_name, push_token, identity_pub_key, is_revoked, last_active_at, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?) RETURNING id
            """,
            (user_id, plat, dname, ptok, pubk, now, now),
            fetch="one",
        )
        did = int(r["id"])
    else:
        did = int(
            _run_query(
                """
                INSERT INTO user_devices (user_id, platform, device_name, push_token, identity_pub_key, is_revoked, last_active_at, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (user_id, plat, dname, ptok, pubk, now, now),
                fetch="lastrowid",
            )
            or 0
        )
    return {
        "id": did,
        "device_id": did,
        "user_id": user_id,
        "platform": plat,
        "device_name": dname,
        "is_revoked": False,
        "last_active_at": now,
        "created_at": now,
    }


def list_user_devices(user_id: int, current_device_id: int | None = None) -> list[dict[str, Any]]:
    rows = _run_query(
        """
        SELECT id, user_id, platform, device_name, is_revoked, last_active_at, created_at
        FROM user_devices
        WHERE user_id = ? AND is_revoked = 0
        ORDER BY last_active_at DESC, id DESC
        """,
        (user_id,),
        fetch="all",
    )
    return [
        {
            "id": int(r["id"]),
            "device_id": int(r["id"]),
            "user_id": int(r["user_id"]),
            "platform": r["platform"],
            "device_name": r["device_name"],
            "is_revoked": bool(r["is_revoked"]),
            "is_current": (current_device_id is not None and int(r["id"]) == int(current_device_id)),
            "last_active_at": int(r["last_active_at"]),
            "created_at": int(r["created_at"]),
        }
        for r in rows
    ]


def is_device_valid(user_id: int, device_id: int) -> bool:
    row = _run_query(
        "SELECT id FROM user_devices WHERE id = ? AND user_id = ? AND is_revoked = 0",
        (int(device_id), user_id),
        fetch="one",
    )
    return row is not None


def revoke_user_device(user_id: int, device_id: int) -> bool:
    cnt = _run_query(
        "UPDATE user_devices SET is_revoked = 1 WHERE id = ? AND user_id = ? AND is_revoked = 0",
        (int(device_id), user_id),
        fetch="rowcount",
    )
    return bool(cnt and cnt > 0)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def unified_search(
    user_id: int,
    query: str,
    *,
    scope: str = "all",
    conversation_id: int | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Parameterized wildcard-escaped search across messages, contacts, and conversations."""
    q = str(query or "").strip()
    if not q:
        return {"query": "", "messages": [], "contacts": [], "conversations": []}
    lim = max(1, min(60, int(limit)))
    sc = str(scope or "all").strip().lower()
    if sc not in {"all", "messages", "contacts", "conversations"}:
        sc = "all"
    like_pat = f"%{_escape_like(q)}%"
    now = int(time.time())

    msgs_out: list[dict[str, Any]] = []
    if sc in {"all", "messages"}:
        params: list[Any] = [user_id, user_id]
        conv_filter = ""
        if conversation_id is not None:
            conv_filter = "AND m.conversation_id = ?"
            params.append(int(conversation_id))
        params.extend([now, like_pat, lim])
        rows = _run_query(
            f"""
            SELECT m.id, m.conversation_id, m.sender_id, m.kind, m.text, m.ts,
                   c.type AS conv_type, c.name AS conv_name,
                   u.username AS sender_username, u.display_name AS sender_display_name
            FROM messages m
            JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.user_id = ?
            JOIN conversations c ON c.id = m.conversation_id
            LEFT JOIN users u ON u.id = m.sender_id
            LEFT JOIN message_hidden mh ON mh.message_id = m.id AND mh.user_id = ?
            WHERE m.deleted_at IS NULL
              AND m.deleted_for_all_at IS NULL
              AND COALESCE(m.e2ee, 0) = 0
              AND m.id > COALESCE(cm.deleted_before_id, 0)
              AND mh.message_id IS NULL
              {conv_filter}
              AND (m.expires_at IS NULL OR m.expires_at > ?)
              AND LOWER(COALESCE(m.text, '')) LIKE LOWER(?) ESCAPE '\\'
            ORDER BY m.ts DESC, m.id DESC
            LIMIT ?
            """,
            tuple(params),
            fetch="all",
        )
        for r in rows:
            msgs_out.append(
                {
                    "id": int(r["id"]),
                    "conversation_id": int(r["conversation_id"]),
                    "conv_type": r["conv_type"],
                    "conv_name": r["conv_name"] or "Direct message",
                    "sender_id": int(r["sender_id"]),
                    "sender_name": r["sender_display_name"] or r["sender_username"] or "user",
                    "text": str(r["text"] or "")[:240],
                    "ts": int(r["ts"]),
                }
            )

    contacts_out: list[dict[str, Any]] = []
    if sc in {"all", "contacts"}:
        c_rows = _run_query(
            """
            SELECT u.id, u.username, u.display_name, u.avatar_color, u.avatar_data
            FROM users u
            LEFT JOIN user_settings s ON s.user_id = u.id
            WHERE u.is_active = 1
              AND u.id != ?
              AND COALESCE(s.discoverable, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM blocks b WHERE b.blocker_id = u.id AND b.blocked_id = ?)
              AND (LOWER(u.username) LIKE LOWER(?) ESCAPE '\\' OR LOWER(u.display_name) LIKE LOWER(?) ESCAPE '\\')
            ORDER BY u.username_lower ASC
            LIMIT ?
            """,
            (user_id, user_id, like_pat, like_pat, lim),
            fetch="all",
        )
        for r in c_rows:
            contacts_out.append(
                {
                    "id": int(r["id"]),
                    "username": r["username"],
                    "display_name": r["display_name"] or r["username"],
                    "avatar_color": int(r["avatar_color"] or 0),
                    "avatar_data": r["avatar_data"],
                }
            )

    convs_out: list[dict[str, Any]] = []
    if sc in {"all", "conversations"}:
        g_rows = _run_query(
            """
            SELECT c.id, c.type, c.name, c.avatar_color, c.avatar_url
            FROM conversations c
            JOIN conversation_members cm ON cm.conversation_id = c.id AND cm.user_id = ?
            WHERE c.type = 'group'
              AND LOWER(COALESCE(c.name, '')) LIKE LOWER(?) ESCAPE '\\'
            ORDER BY c.id DESC
            LIMIT ?
            """,
            (user_id, like_pat, lim),
            fetch="all",
        )
        for r in g_rows:
            convs_out.append(
                {
                    "id": int(r["id"]),
                    "type": r["type"],
                    "title": r["name"] or "Group",
                    "avatar_color": int(r["avatar_color"] or 0),
                    "avatar_data": r.get("avatar_url"),
                }
            )

    return {
        "query": q,
        "messages": msgs_out,
        "contacts": contacts_out,
        "conversations": convs_out,
    }


# --- Two-Factor Authentication (TOTP via pyotp + Hashed One-Time Recovery Codes) ---

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _normalize_recovery_code(raw: str) -> str:
    return "".join(ch for ch in str(raw or "").upper() if ch.isalnum())


def _generate_recovery_codes(count: int = 8) -> list[str]:
    codes: list[str] = []
    for _ in range(count):
        chars = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        codes.append(f"{chars[:4]}-{chars[4:]}")
    return codes


def is_totp_enabled(user_id: int) -> bool:
    """Return True when TOTP 2FA is actively enabled for user_id."""
    row = _run_query(
        "SELECT enabled FROM user_totp WHERE user_id = ?",
        (int(user_id),),
        fetch="one",
    )
    return bool(row and row.get("enabled"))


def get_totp_status(user_id: int) -> dict[str, Any]:
    """Return 2FA status and remaining unused recovery code count."""
    uid = int(user_id)
    row = _run_query(
        "SELECT enabled, enabled_at FROM user_totp WHERE user_id = ?",
        (uid,),
        fetch="one",
    )
    enabled = bool(row and row.get("enabled"))
    rem = 0
    if enabled:
        cnt = _run_query(
            "SELECT COUNT(*) AS n FROM user_recovery_codes WHERE user_id = ? AND used_at IS NULL",
            (uid,),
            fetch="one",
        )
        rem = int((cnt or {}).get("n") or 0)
    return {
        "enabled": enabled,
        "enabled_at": row.get("enabled_at") if (row and enabled) else None,
        "recovery_codes_remaining": rem,
    }


def begin_totp_setup(user_id: int, username: str, issuer: str = "NetChat") -> dict[str, str]:
    """Generate a new pending TOTP secret & otpauth URI for Google Authenticator / Authy."""
    import pyotp

    uid = int(user_id)
    secret = pyotp.random_base32()
    now = int(time.time())
    _run_query(
        """
        INSERT INTO user_totp (user_id, secret, enabled, created_at, enabled_at)
        VALUES (?, ?, 0, ?, NULL)
        ON CONFLICT(user_id) DO UPDATE SET
            secret = excluded.secret,
            enabled = 0,
            created_at = excluded.created_at,
            enabled_at = NULL
        """,
        (uid, secret, now),
    )
    uri = pyotp.TOTP(secret).provisioning_uri(name=str(username), issuer_name=issuer)
    return {"secret": secret, "otpauth_uri": uri}


def confirm_totp_setup(user_id: int, code: str) -> dict[str, Any]:
    """Verify initial 6-digit TOTP code, activate 2FA, and return 8 one-time recovery codes."""
    import pyotp

    uid = int(user_id)
    row = _run_query("SELECT secret, enabled FROM user_totp WHERE user_id = ?", (uid,), fetch="one")
    if row is None:
        raise ValueError("Start 2FA setup first.")
    clean = str(code or "").strip().replace(" ", "")
    if not clean.isdigit() or len(clean) != 6:
        raise ValueError("Enter a valid 6-digit authenticator code.")
    if not pyotp.TOTP(str(row["secret"])).verify(clean, valid_window=1):
        raise PermissionError("Invalid authenticator code.")

    now = int(time.time())
    _run_query(
        "UPDATE user_totp SET enabled = 1, enabled_at = ? WHERE user_id = ?",
        (now, uid),
    )
    _run_query("DELETE FROM user_recovery_codes WHERE user_id = ?", (uid,))
    plain_codes = _generate_recovery_codes(8)
    for rc in plain_codes:
        norm = _normalize_recovery_code(rc)
        _run_query(
            "INSERT INTO user_recovery_codes (user_id, code_hash, used_at, created_at) VALUES (?, ?, NULL, ?)",
            (uid, _hash_pin_pbkdf2(norm), now),
        )
    return {"enabled": True, "enabled_at": now, "recovery_codes": plain_codes}


def verify_user_totp_or_recovery(user_id: int, code: str) -> tuple[bool, str | None]:
    """Verify a 6-digit TOTP code or consume an unused hashed recovery code."""
    import pyotp

    uid = int(user_id)
    row = _run_query("SELECT secret, enabled FROM user_totp WHERE user_id = ?", (uid,), fetch="one")
    if row is None or not row.get("enabled"):
        return False, None

    raw = str(code or "").strip()
    digits = raw.replace(" ", "")
    if digits.isdigit() and len(digits) == 6:
        if pyotp.TOTP(str(row["secret"])).verify(digits, valid_window=1):
            return True, "totp"

    norm_rc = _normalize_recovery_code(raw)
    if len(norm_rc) == 8:
        rc_rows = _run_query(
            "SELECT id, code_hash FROM user_recovery_codes WHERE user_id = ? AND used_at IS NULL",
            (uid,),
            fetch="all",
        )
        now = int(time.time())
        for rr in rc_rows:
            if _verify_pin_pbkdf2(norm_rc, str(rr["code_hash"])):
                updated = _run_query(
                    "UPDATE user_recovery_codes SET used_at = ? WHERE id = ? AND used_at IS NULL",
                    (now, int(rr["id"])),
                    fetch="rowcount",
                )
                if updated:
                    return True, "recovery"
    return False, None


def disable_totp(user_id: int, code: str) -> bool:
    """Disable 2FA after verifying a valid TOTP or unused recovery code."""
    uid = int(user_id)
    if not is_totp_enabled(uid):
        return False
    ok, _ = verify_user_totp_or_recovery(uid, code)
    if not ok:
        raise PermissionError("Invalid 2FA or recovery code.")
    _run_query("DELETE FROM user_recovery_codes WHERE user_id = ?", (uid,))
    _run_query("DELETE FROM user_totp WHERE user_id = ?", (uid,))
    _run_query("DELETE FROM totp_challenges WHERE user_id = ?", (uid,))
    return True


def create_totp_challenge(user_id: int, ttl_sec: int = 300) -> str:
    """Create a short-lived single-use 2FA login challenge token (stores SHA-256 hash only)."""
    now = int(time.time())
    _run_query("DELETE FROM totp_challenges WHERE expires_at < ?", (now,))
    token = secrets.token_urlsafe(32)
    thash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    _run_query(
        "INSERT INTO totp_challenges (token_hash, user_id, expires_at, used_at) VALUES (?, ?, ?, NULL)",
        (thash, int(user_id), now + max(60, int(ttl_sec))),
    )
    return token


def consume_totp_challenge(challenge_token: str, code: str) -> tuple[dict[str, Any], str]:
    """Verify TOTP/recovery code for a challenge token and consume it atomically on success."""
    clean_tok = str(challenge_token or "").strip()
    if not clean_tok:
        raise ValueError("Missing 2FA challenge token.")
    thash = hashlib.sha256(clean_tok.encode("utf-8")).hexdigest()
    now = int(time.time())
    row = _run_query(
        "SELECT user_id, expires_at, used_at FROM totp_challenges WHERE token_hash = ?",
        (thash,),
        fetch="one",
    )
    if row is None or row.get("used_at") is not None or int(row["expires_at"]) < now:
        raise PermissionError("2FA challenge expired or invalid. Please log in again.")

    uid = int(row["user_id"])
    ok, method = verify_user_totp_or_recovery(uid, code)
    if not ok or not method:
        raise PermissionError("Invalid 2FA or recovery code.")

    consumed = _run_query(
        "UPDATE totp_challenges SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
        (now, thash),
        fetch="rowcount",
    )
    if not consumed:
        raise PermissionError("2FA challenge already used.")
    user = get_user_by_id(uid)
    if user is None or not user.get("is_active"):
        raise PermissionError("Account is inactive or deleted.")
    return user, method

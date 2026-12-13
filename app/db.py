"""SQLite persistence for NetChat (Phase 4: bans table).

Uses a threading.Lock around short-lived sqlite3 connections so both TCP
threads and FastAPI asyncio handlers can safely read and write bans.
"""

import sqlite3
import threading
import time
from typing import Any

from app.config import DB_PATH

_db_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    """Open a SQLite connection with row dictionary access."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create the bans and messages tables if they do not already exist."""
    with _db_lock:
        with _connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bans (
                    nickname TEXT PRIMARY KEY,
                    banned_at INTEGER NOT NULL,
                    banned_by TEXT NOT NULL,
                    last_addr TEXT NOT NULL
                )
                """
            )
            conn.execute(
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
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages (room, id)"
            )
            conn.commit()


def add_ban(nickname: str, banned_by: str, last_addr: str = "") -> None:
    """Insert or update a banned nickname (stored lowercase)."""
    clean_nick = nickname.strip().lower()
    with _db_lock:
        with _connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO bans (nickname, banned_at, banned_by, last_addr)
                VALUES (?, ?, ?, ?)
                """,
                (clean_nick, int(time.time()), banned_by, last_addr),
            )
            conn.commit()


def remove_ban(nickname: str) -> bool:
    """Remove a nickname from the bans table. Returns True if a row was deleted."""
    clean_nick = nickname.strip().lower()
    with _db_lock:
        with _connect() as conn:
            cur = conn.execute("DELETE FROM bans WHERE nickname = ?", (clean_nick,))
            conn.commit()
            return cur.rowcount > 0


def is_banned(nickname: str) -> bool:
    """Return True if the nickname (case-insensitive) is currently banned."""
    clean_nick = nickname.strip().lower()
    with _db_lock:
        with _connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bans WHERE nickname = ?", (clean_nick,)
            ).fetchone()
            return row is not None


def list_bans() -> list[dict[str, Any]]:
    """Return all banned records ordered newest-first."""
    with _db_lock:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT nickname, banned_at, banned_by, last_addr FROM bans ORDER BY banned_at DESC"
            ).fetchall()
            return [dict(row) for row in rows]


def save_message(ts: int, room: str, sender: str, text: str) -> None:
    """Persist one room chat message verbatim (UTF-8)."""
    with _db_lock:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO messages (ts, room, sender, text) VALUES (?, ?, ?, ?)",
                (ts, room, sender, text),
            )
            conn.commit()


def get_history(room: str, limit: int = 50) -> list[dict[str, Any]]:
    """Return up to `limit` most recent messages for `room`, oldest first."""
    with _db_lock:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT id, ts, room, sender, text
                FROM messages
                WHERE room = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (room, limit),
            ).fetchall()
            return [dict(row) for row in reversed(rows)]

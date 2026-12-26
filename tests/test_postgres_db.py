"""Tests for external PostgreSQL (Neon/Supabase) backend, SSL, DDL batching, and SQL safety."""

from contextlib import contextmanager
import sys
import types

import psycopg
import psycopg._queries as pg_queries

from app import db


def test_postgres_url_detection_and_sql_translation(monkeypatch):
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://user:pass@host/neondb")
    assert db._use_postgres() is True
    assert db._sql("SELECT * FROM users WHERE id = ? AND role = ?") == (
        "SELECT * FROM users WHERE id = %s AND role = %s"
    )

    monkeypatch.setattr(db, "DATABASE_URL", "postgres://user:pass@db.supabase.co:5432/postgres")
    assert db._use_postgres() is True

    monkeypatch.setattr(db, "DATABASE_URL", "sqlite")
    assert db._use_postgres() is False
    assert db._sql("SELECT * FROM users WHERE id = ?") == "SELECT * FROM users WHERE id = ?"


def test_pg_pool_ssl_and_timeout_defaults(monkeypatch):
    captured: list[dict] = []

    class FakePool:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def close(self):
            pass

        @staticmethod
        def check_connection(conn):
            pass

    fake_pool_mod = types.ModuleType("psycopg_pool")
    fake_pool_mod.ConnectionPool = FakePool
    monkeypatch.setitem(sys.modules, "psycopg_pool", fake_pool_mod)

    try:
        monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
        monkeypatch.setattr(db, "DATABASE_URL", "postgresql://u:p@ep-test.aws.neon.tech/neondb")
        db._reset_pg_pool()
        db._get_pg_pool()
        assert captured[-1]["kwargs"]["sslmode"] == "require"
        assert captured[-1]["kwargs"]["connect_timeout"] == 10

        monkeypatch.setattr(
            db,
            "DATABASE_URL",
            "postgresql://u:p@localhost/localdb?sslmode=disable&connect_timeout=3",
        )
        db._get_pg_pool()
        assert "sslmode" not in captured[-1]["kwargs"]
        assert "connect_timeout" not in captured[-1]["kwargs"]
    finally:
        db._reset_pg_pool()


def test_init_db_postgres_uses_single_connection_and_skips_redundant_alters(monkeypatch):
    executed: list[tuple[str, tuple]] = []
    commits = {"n": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params=()):
            executed.append((sql, tuple(params)))
            self._last_sql = sql

        def fetchone(self):
            if "to_regclass" in self._last_sql:
                return {"reg": "messages"}
            if "FROM information_schema.columns" in self._last_sql and "conversation_id" in self._last_sql:
                return {"?column?": 1}
            if "is_nullable" in self._last_sql:
                return {"is_nullable": "YES"}
            if "FROM conversations WHERE type = 'group'" in self._last_sql:
                return {"id": 1, "type": "group", "name": "Lobby"}
            return None

        def fetchall(self):
            if "SELECT table_name, column_name FROM information_schema.columns" in self._last_sql:
                cols = [
                    ("bans", "reason"),
                    ("bans", "expires_at"),
                    ("bans", "banned_by_role"),
                    ("conversations", "announce_only"),
                    ("conversations", "admins_edit_only"),
                    ("conversations", "theme_id"),
                    ("conversations", "quick_emoji"),
                    ("conversations", "avatar_url"),
                    ("conversations", "vanish_mode"),
                    ("conversations", "disappearing_sec"),
                    ("conversation_members", "nickname"),
                    ("conversation_members", "is_unread_marked"),
                    ("conversation_members", "is_request"),
                    ("conversation_members", "deleted_before_id"),
                    ("conversation_members", "thread_deleted_at"),
                    ("files", "conversation_id"),
                    ("files", "message_id"),
                    ("files", "uploader_id"),
                    ("files", "mime"),
                    ("files", "sha256"),
                    ("files", "kind"),
                    ("files", "duration"),
                    ("files", "width"),
                    ("files", "height"),
                    ("files", "thumb"),
                    ("files", "created_at"),
                    ("files", "deleted_at"),
                    ("files", "is_hd"),
                    ("files", "duration_ms"),
                    ("files", "waveform_json"),
                    ("messages", "attachment_json"),
                    ("messages", "e2ee"),
                    ("messages", "envelope"),
                    ("messages", "key_id"),
                    ("messages", "forwarded_from_id"),
                    ("messages", "pinned_at"),
                    ("messages", "pinned_by"),
                    ("messages", "deleted_for_all_at"),
                    ("messages", "mentions_json"),
                    ("messages", "metadata_json"),
                    ("messages", "is_vanish"),
                    ("messages", "expires_at"),
                    ("user_settings", "show_active"),
                    ("user_settings", "app_lock_hash"),
                    ("user_settings", "app_lock_timeout_sec"),
                    ("reports", "is_e2ee"),
                    ("reports", "evidence"),
                ]
                return [{"table_name": t, "column_name": c} for t, c in cols]
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            commits["n"] += 1

    class FakePool:
        def __init__(self):
            self.pool_gets = 0

        @contextmanager
        def connection(self):
            self.pool_gets += 1
            yield FakeConn()

    pool = FakePool()
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://u:p@host/db?sslmode=require")
    monkeypatch.setattr(db, "_get_pg_pool", lambda: pool)

    db.init_db()

    # init_db used 1 pooled connection for all DDL + 1 for ensure_lobby_conversation
    assert pool.pool_gets == 2
    assert commits["n"] == 2
    assert any("BIGSERIAL PRIMARY KEY" in sql for sql, _ in executed)
    assert not any("ALTER TABLE" in sql for sql, _ in executed)
    assert not any("PRAGMA" in sql for sql, _ in executed)


def test_postgres_links_media_query_parses_cleanly_in_psycopg(monkeypatch):
    seen: list[tuple[str, tuple]] = []

    class FakeCursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params=()):
            # Verify psycopg3's query parser accepts the generated SQL without ProgrammingError
            _, formats, _, _ = pg_queries._query2pg_nocache(sql.encode("utf-8"), "utf-8")
            assert len(formats) == len(params)
            seen.append((sql, tuple(params)))

        def fetchall(self):
            return []

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConn()

    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://u:p@host/db?sslmode=require")
    monkeypatch.setattr(db, "_get_pg_pool", lambda: FakePool())

    res = db.get_conversation_media(7, 3, kind="links", before_id=42, limit=15)
    assert res == []
    assert len(seen) == 1
    sql, params = seen[0]
    assert "%http://%" not in sql
    assert params[0:2] == (3, 7)
    assert isinstance(params[2], int)  # expires_at > now_ts filter
    assert params[3:] == ("%http://%", "%https://%", 42, 15)


def test_postgres_operational_error_retries_once(monkeypatch):
    attempts = {"n": 0}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, params=()):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise psycopg.OperationalError("connection lost")

        def fetchone(self):
            return {"?column?": 1}

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    class FakePool:
        @contextmanager
        def connection(self):
            yield FakeConn()

    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://u:p@host/db?sslmode=require")
    monkeypatch.setattr(db, "_get_pg_pool", lambda: FakePool())

    assert db.check_db() is True
    assert attempts["n"] == 2

"""Tests for Turso/libSQL backend routing, queries, retries, and SQLite fallback."""

from libsql_client import LibsqlError

from app import db


def _file_url(path) -> str:
    return "file:" + str(path).replace("\\", "/")


def test_turso_backend_crud_and_migrations(tmp_path, monkeypatch):
    turso_file = tmp_path / "turso_sim.db"
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", _file_url(turso_file))
    monkeypatch.setattr(db, "TURSO_AUTH_TOKEN", "")
    # Turso takes precedence even if DATABASE_URL was set
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://ignored")

    try:
        assert db._use_turso() is True
        assert db._use_postgres() is False

        db.init_db()
        assert db.check_db() is True

        stats = db.get_db_overview_stats()
        assert stats["deployment_mode"] == "Turso"

        user = db.create_user("turso_user", "Turso User", "Turso", "StrongPass9!")
        assert user["username"] == "turso_user"
        authed, err = db.authenticate_user("turso_user", "StrongPass9!")
        assert err is None and authed is not None and authed["id"] == user["id"]

        lobby = db.ensure_lobby_conversation()
        msg, dup = db.save_conv_message(lobby["id"], user["id"], "msg-1", "Hello Turso")
        assert dup is False
        assert msg["text"] == "Hello Turso"
        msgs = db.get_conversation_messages(lobby["id"], user["id"])
        assert any(m["text"] == "Hello Turso" for m in msgs)

        db.add_ban("baduser", "admin", reason="spam")
        assert db.is_banned("baduser") is True
        assert db.remove_ban("baduser") is True
        assert db.remove_ban("baduser") is False
    finally:
        db._reset_turso_client()


def test_turso_retries_once_on_transport_error_not_sql_error(tmp_path, monkeypatch):
    turso_file = tmp_path / "turso_retry.db"
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", _file_url(turso_file))
    monkeypatch.setattr(db, "TURSO_AUTH_TOKEN", "")

    try:
        db.init_db()
        first_client = db._get_turso_client()
        orig_execute = first_client.execute
        calls = {"n": 0}

        def flaky_execute(sql, args=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise LibsqlError("closed", "CLIENT_CLOSED")
            return orig_execute(sql, args)

        monkeypatch.setattr(first_client, "execute", flaky_execute)
        assert db.check_db() is True
        assert calls["n"] == 1  # retry used a freshly reconnected client

        # SQL errors must not be retried
        bad_calls = {"n": 0}
        second_client = db._get_turso_client()

        def sql_error_execute(sql, args=None):
            bad_calls["n"] += 1
            raise LibsqlError("constraint", "SQLITE_CONSTRAINT")

        monkeypatch.setattr(second_client, "execute", sql_error_execute)
        try:
            db._run_query("SELECT 1", fetch="one")
            assert False, "Expected LibsqlError"
        except LibsqlError as exc:
            assert exc.code == "SQLITE_CONSTRAINT"
            assert bad_calls["n"] == 1
    finally:
        db._reset_turso_client()


def test_sqlite_fallback_when_turso_url_empty(tmp_path, monkeypatch):
    sqlite_file = tmp_path / "fallback.db"
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_AUTH_TOKEN", "")
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(sqlite_file))

    assert db._use_turso() is False
    assert db._use_postgres() is False
    db.init_db()
    assert sqlite_file.exists()
    assert db.get_db_overview_stats()["deployment_mode"] == "SQLite"

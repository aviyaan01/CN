"""Tests for lightweight Render keep-alive /health endpoint."""

from fastapi.testclient import TestClient

from app import db, events, main as main_mod


def test_health_returns_ok_without_db_queries_or_log_spam(monkeypatch):
    def fail_if_called(*args, **kwargs):
        raise AssertionError("/health must not query the database")

    monkeypatch.setattr(db, "check_db", fail_if_called)
    monkeypatch.setattr(db, "_run_query", fail_if_called)

    before_logs = len(events.get_app_logs())
    c = TestClient(main_mod.app)
    r = c.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    assert len(events.get_app_logs()) == before_logs

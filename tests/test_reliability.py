"""Production reliability tests: Sentry/JSON error handling with request IDs,
runtime feature flags (env + admin DB override + 503 enforcement), deep /ready
health checks, and staging render.yaml + STAGING.md configuration.
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app import config as app_config, db, flags, main as main_mod, observability

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolated_rel_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_rel.db"))
    monkeypatch.setattr(app_config, "SENTRY_DSN", "")
    monkeypatch.setattr(observability, "_sentry_initialized", False)
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
    with main_mod._client_err_lock:
        main_mod._client_err_hits.clear()
    yield
    db.close_connections()


def _reg(c: TestClient, username: str) -> dict:
    r = c.post(
        "/api/auth/register",
        json={"username": username, "full_name": "Rel User", "display_name": username, "password": "Password123!"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(c: TestClient) -> dict[str, str]:
    r = c.post("/api/admin/login", json={"password": app_config.ADMIN_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_health_and_deep_readiness_checks(monkeypatch):
    c = TestClient(main_mod.app)

    # Fast /health succeeds without calling db.check_db
    monkeypatch.setattr(db, "check_db", lambda: (_ for _ in ()).throw(AssertionError("check_db must not run on /health")))
    rh = c.get("/health")
    assert rh.status_code == 200
    assert rh.json() == {"status": "ok"}
    assert rh.headers.get("x-request-id")

    # Healthy DB -> /ready and /health?deep=1 return 200
    monkeypatch.setattr(db, "check_db", lambda: True)
    rr = c.get("/ready")
    assert rr.status_code == 200 and rr.json() == {"status": "ok", "db": "ok"}
    rd = c.get("/health?deep=1")
    assert rd.status_code == 200 and rd.json() == {"status": "ok", "db": "ok"}

    # Unreachable DB -> /ready and /health?deep=1 return 503
    monkeypatch.setattr(db, "check_db", lambda: False)
    r_bad = c.get("/ready")
    assert r_bad.status_code == 503 and r_bad.json() == {"status": "degraded", "db": "unreachable"}
    rd_bad = c.get("/health?deep=1")
    assert rd_bad.status_code == 503 and rd_bad.json()["status"] == "degraded"


def test_sentry_disabled_locally_and_global_exception_handler_hides_trace(capsys):
    assert observability.init_sentry() is False
    assert observability.is_sentry_active() is False

    # Add temporary route raising RuntimeError to verify global handler with non-raising client
    route_path = "/api/_test_boom_internal"
    if not any(getattr(r, "path", None) == route_path for r in main_mod.app.routes):
        @main_mod.app.get(route_path)
        def _boom():
            raise RuntimeError("SECRET_DB_PASSWORD_LEAK")

    c = TestClient(main_mod.app, raise_server_exceptions=False)
    r = c.get(route_path, headers={"X-Request-ID": "req-test-123"})
    assert r.status_code == 500
    body = r.json()
    assert body["detail"] == "Internal server error"
    assert body["request_id"] == "req-test-123"
    assert "SECRET_DB_PASSWORD_LEAK" not in r.text
    assert "Traceback" not in r.text
    assert r.headers.get("x-request-id") == "req-test-123"

    err_out = capsys.readouterr().err.strip().splitlines()
    parsed = json.loads(err_out[-1])
    assert parsed["level"] == "ERROR"
    assert parsed["request_id"] == "req-test-123"
    assert parsed["error_type"] == "RuntimeError"

    # Frontend client error ingestion
    cr = c.post("/api/client-errors", json={"name": "TypeError", "message": "x is undefined", "source": "shell.js", "line": 42})
    assert cr.status_code == 200 and cr.json() == {"ok": True}


def test_feature_flags_env_db_override_and_503_enforcement(monkeypatch):
    c = TestClient(main_mod.app)
    user_data = _reg(c, "flg_alice")
    hu = {"Authorization": f"Bearer {user_data['token']}"}
    ha = _admin_headers(c)

    # Defaults returned from /api/flags
    fl = c.get("/api/flags").json()["flags"]
    assert set(fl.keys()) == {"calls", "ai", "gifs", "stories", "e2ee_backup"}
    assert fl["calls"] is True and fl["ai"] is False

    # Env override disables calls -> 503
    monkeypatch.setenv("FEATURE_CALLS", "false")
    assert c.get("/v1/rtc/config", headers=hu).status_code == 503
    assert c.get("/v1/calls", headers=hu).status_code == 503
    monkeypatch.delenv("FEATURE_CALLS", raising=False)
    assert c.get("/v1/rtc/config", headers=hu).status_code == 200

    # Non-admin cannot toggle feature flags
    assert c.patch("/api/admin/flags/stories", headers=hu, json={"enabled": False}).status_code in {401, 403}

    # Admin toggles DB override -> immediate 503 without restart
    assert c.patch("/api/admin/flags/stories", headers=ha, json={"enabled": False}).status_code == 200
    assert c.get("/v1/stories", headers=hu).status_code == 503
    assert c.get("/api/flags").json()["flags"]["stories"] is False

    assert c.patch("/api/admin/flags/gifs", headers=ha, json={"enabled": False}).status_code == 200
    assert c.get("/v1/gifs/search?q=hi", headers=hu).status_code == 503

    assert c.patch("/api/admin/flags/e2ee_backup", headers=ha, json={"enabled": False}).status_code == 200
    assert c.get("/v1/e2ee/backup", headers=hu).status_code == 503

    # Re-enable stories -> works again immediately
    assert c.patch("/api/admin/flags/stories", headers=ha, json={"enabled": True}).status_code == 200
    assert c.get("/v1/stories", headers=hu).status_code == 200
    flags.clear_flag_override("stories")


def test_staging_render_yaml_and_docs():
    ry = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "name: netchat" in ry
    assert "branch: main" in ry
    assert "name: netchat-staging" in ry
    assert "branch: staging" in ry
    assert "healthCheckPath: /ready" in ry
    assert "SENTRY_DSN" in ry
    assert "FEATURE_CALLS" in ry

    md = (ROOT / "STAGING.md").read_text(encoding="utf-8")
    assert "netchat-staging" in md
    assert "/ready" in md and "/health" in md
    assert "sentry-sdk[fastapi]" in (ROOT / "requirements.txt").read_text(encoding="utf-8")

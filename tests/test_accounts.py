"""Tests for Phase 14A/14F user accounts, password hashing, sessions, bans, and security headers."""

from fastapi.testclient import TestClient
import pytest

from app import config, db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_accounts_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "accounts_test.db"))
    with main_mod._user_auth_lock:
        main_mod._user_avail_hits.clear()
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
    main_mod._admin_tokens.clear()
    db.init_db()
    yield


def test_register_validation_duplicates_and_hashing():
    c = TestClient(main_mod.app)

    # Reserved / invalid usernames
    assert c.post("/api/auth/register", json={"username": "admin", "full_name": "Admin", "password": "StrongPass9!"}).status_code == 400
    assert c.post("/api/auth/register", json={"username": "ab", "full_name": "Short", "password": "StrongPass9!"}).status_code == 400
    assert c.post("/api/auth/register", json={"username": "a..b", "full_name": "Dots", "password": "StrongPass9!"}).status_code == 400

    # Password rules
    assert c.post("/api/auth/register", json={"username": "alice_1", "full_name": "Alice", "password": "password123"}).status_code == 400
    assert c.post("/api/auth/register", json={"username": "alice_1", "full_name": "Alice", "password": "alice_1"}).status_code == 400

    # Valid registration with Bangla name
    r = c.post("/api/auth/register", json={"username": "Alice_1", "full_name": "আলিসা রহমান", "display_name": "Alice", "password": "StrongPass9!"})
    assert r.status_code == 200
    assert r.json()["user"]["username"] == "Alice_1"

    # Case-insensitive duplicate rejected
    dup = c.post("/api/auth/register", json={"username": "alice_1", "full_name": "Alice Two", "password": "StrongPass9!"})
    assert dup.status_code == 400

    # Password hash is not plain text
    raw = db._run_query("SELECT password_hash FROM users WHERE username_lower = 'alice_1'", fetch="one")
    assert raw is not None and raw["password_hash"] != "StrongPass9!"
    assert raw["password_hash"].startswith("$argon2") or raw["password_hash"].startswith("scrypt$")


def test_login_lockout_after_10_failures():
    c = TestClient(main_mod.app)
    c.post("/api/auth/register", json={"username": "lock_u", "full_name": "Lock User", "password": "StrongPass9!"})
    for _ in range(10):
        r = c.post("/api/auth/login", json={"username": "lock_u", "password": "WrongPassword!"})
        assert r.status_code == 401
    r11 = c.post("/api/auth/login", json={"username": "lock_u", "password": "StrongPass9!"})
    assert r11.status_code == 429
    assert r11.json()["retry_after"] > 0


def test_token_auth_rest_ws_and_ban_blocks_immediately():
    c = TestClient(main_mod.app)
    reg = c.post("/api/auth/register", json={"username": "tok_u", "full_name": "Token User", "password": "StrongPass9!"})
    tok = reg.json()["token"]
    h = {"Authorization": f"Bearer {tok}"}

    # Security headers present
    me = c.get("/api/auth/me", headers=h)
    assert me.status_code == 200
    assert me.headers.get("X-Content-Type-Options") == "nosniff"
    assert me.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "default-src 'self'" in (me.headers.get("Content-Security-Policy") or "")

    # JPEG-only avatar enforcement
    assert c.patch("/api/me", headers=h, json={"avatar_data": "data:image/png;base64,AAAA"}).status_code == 400

    # WebSocket auth handshake
    with c.websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "token": tok})
        msg = ws.receive_json()
        while msg.get("type") != "ready":
            msg = ws.receive_json()
        assert msg["user"]["username"] == "tok_u"

    # Admin ban blocks login and API access immediately
    adm = c.post("/api/admin/login", json={"password": config.ADMIN_PASSWORD}).json()["token"]
    c.post("/api/admin/ban", headers={"Authorization": f"Bearer {adm}"}, json={"nickname": "tok_u", "reason": "abuse"})
    assert c.get("/api/auth/me", headers=h).status_code == 401
    assert c.post("/api/auth/login", json={"username": "tok_u", "password": "StrongPass9!"}).status_code == 403

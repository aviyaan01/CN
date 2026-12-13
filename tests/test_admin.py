"""Tests for Phase 13 Admin Panel: roles, moderation, security, and DB persistence."""

import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app import config, db, main as main_mod
from app.hub import ChatHub, Client


class DummyClient(Client):
    """In-memory fake client for hub moderation tests."""

    def __init__(self, nickname: str, kind: str = "web", addr: str = "127.0.0.1:9000"):
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        super().__init__(
            nickname=nickname,
            kind=kind,
            addr=addr,
            send=self.sent.append,
            close=self._mark_closed,
        )

    def _mark_closed(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _isolated_admin_env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "admin_test.db"))
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "admin-secret")
    monkeypatch.setattr(config, "MOD_PASSWORD", "mod-secret")
    monkeypatch.setattr(main_mod, "ADMIN_PASSWORD", "admin-secret")
    monkeypatch.setattr(main_mod, "MOD_PASSWORD", "mod-secret")
    main_mod._admin_tokens.clear()
    main_mod._login_failures.clear()
    main_mod._login_locks.clear()
    db.init_db()
    yield


def _login(client: TestClient, password: str) -> str:
    r = client.post("/api/admin/login", json={"password": password})
    assert r.status_code == 200
    return r.json()["token"]


def test_role_permission_matrix_and_audit():
    c = TestClient(main_mod.app)
    mod_tok = _login(c, "mod-secret")
    adm_tok = _login(c, "admin-secret")

    mod_h = {"Authorization": f"Bearer {mod_tok}"}
    adm_h = {"Authorization": f"Bearer {adm_tok}"}

    # Moderator can view users/reports, but is refused (403) on ban, settings, audit log
    assert c.get("/api/admin/users", headers=mod_h).status_code == 200
    assert c.post("/api/admin/ban", headers=mod_h, json={"nickname": "bob"}).status_code == 403
    assert c.get("/api/admin/settings", headers=mod_h).status_code == 403
    assert c.get("/api/admin/audit", headers=mod_h).status_code == 403

    # Forbidden attempts are recorded in audit_log, viewable by admin
    audit = c.get("/api/admin/audit", headers=adm_h)
    assert audit.status_code == 200
    actions = [item["action"] for item in audit.json()["items"]]
    assert "forbidden" in actions
    assert "login" in actions


def test_login_lockout_after_5_failures():
    c = TestClient(main_mod.app)
    for _ in range(4):
        r = c.post("/api/admin/login", json={"password": "wrong"})
        assert r.status_code == 401
    r5 = c.post("/api/admin/login", json={"password": "wrong"})
    assert r5.status_code == 429
    assert r5.json()["retry_after"] > 0
    r6 = c.post("/api/admin/login", json={"password": "admin-secret"})
    assert r6.status_code == 429
    assert r6.json()["retry_after"] > 0


def test_temporary_ban_expiry():
    now = int(time.time())
    db.add_ban("tempuser", "admin", reason="spam", expires_at=now - 5)
    assert db.is_banned("tempuser") is False

    db.add_ban("activeban", "admin", reason="abuse", expires_at=now + 300)
    assert db.is_banned("activeban") is True


def test_mute_blocks_messages_then_expires():
    hub = ChatHub()
    alice = DummyClient("alice")
    hub.add_client(alice)

    # Active mute blocks chat
    db.add_mute("alice", int(time.time()) + 120, "chill", "admin")
    hub.handle_message(alice, {"type": "chat", "text": "hello?"})
    assert any(m.get("type") == "error" and "muted" in m.get("text", "").lower() for m in alice.sent)

    # Expired mute allows chat
    alice.sent.clear()
    db.add_mute("alice", int(time.time()) - 10, "chill", "admin")
    hub.handle_message(alice, {"type": "chat", "text": "back now"})
    assert any(m.get("type") == "chat" and m.get("text") == "back now" for m in alice.sent)


def test_locked_and_readonly_rooms():
    hub = ChatHub()
    db.ensure_room_meta("vip", "admin")
    db.update_room_meta("vip", locked=True)

    bob = DummyClient("bob")
    bob.room = "vip"
    with pytest.raises(ValueError, match="locked"):
        hub.add_client(bob)

    db.update_room_meta("vip", locked=False, read_only=True)
    hub.add_client(bob)
    bob.sent.clear()
    hub.handle_message(bob, {"type": "chat", "text": "can i talk?"})
    assert any(m.get("type") == "error" and "read-only" in m.get("text", "").lower() for m in bob.sent)


def test_soft_delete_hides_from_history():
    now = int(time.time())
    m1 = db.save_message(now, "general", "alice", "visible msg")
    m2 = db.save_message(now + 1, "general", "alice", "bad msg")
    db.soft_delete_message(m2, "moderator")

    hist = db.get_history("general", limit=50)
    texts = [h["text"] for h in hist]
    assert "visible msg" in texts
    assert "bad msg" not in texts
    assert m1 != m2


def test_word_filter_block_and_mask_including_bangla():
    hub = ChatHub()
    alice = DummyClient("alice")
    hub.add_client(alice)

    db.add_word_filter("badword", "mask", "admin")
    db.add_word_filter("গালি", "block", "admin")

    # Mask English whole word
    alice.sent.clear()
    hub.handle_message(alice, {"type": "chat", "text": "this has badword inside"})
    chats = [m for m in alice.sent if m.get("type") == "chat"]
    assert len(chats) == 1
    assert "*******" in chats[0]["text"]

    # Block Bangla whole word
    alice.sent.clear()
    hub.handle_message(alice, {"type": "chat", "text": "এটা গালি কথা"})
    assert any(m.get("type") == "error" and "blocked" in m.get("text", "").lower() for m in alice.sent)
    assert not any(m.get("type") == "chat" for m in alice.sent)


def test_report_limits():
    now = int(time.time())
    mids = [db.save_message(now + i, "general", "bob", f"msg {i}") for i in range(7)]

    # First report succeeds
    db.create_report(mids[0], "alice", "spam")
    # Duplicate report on same message fails
    with pytest.raises(ValueError, match="already reported"):
        db.create_report(mids[0], "alice", "spam")

    # 4 more distinct reports succeed (total 5)
    for i in range(1, 5):
        db.create_report(mids[i], "alice", "abuse")

    # 6th report within 1 hour is rejected
    with pytest.raises(ValueError, match="Report limit"):
        db.create_report(mids[5], "alice", "other")


def test_settings_validation_ranges():
    with pytest.raises(ValueError):
        db.update_settings({"rate_limit_per_sec": 999}, "admin")
    with pytest.raises(ValueError):
        db.update_settings({"heartbeat_timeout": 2}, "admin")

    new_s, changes = db.update_settings({"rate_limit_per_sec": 15, "maintenance_mode": True}, "admin")
    assert new_s["rate_limit_per_sec"] == 15
    assert new_s["maintenance_mode"] is True
    assert "rate_limit_per_sec" in changes


def test_csv_formula_injection_and_parameterized_search():
    now = int(time.time())
    db.save_message(now, "general", "eve", "=CMD|'/C calc'!A0")
    db.save_message(now + 1, "general", "bob", "normal hello")

    c = TestClient(main_mod.app)
    adm_tok = _login(c, "admin-secret")
    adm_h = {"Authorization": f"Bearer {adm_tok}"}

    # Parameterized SQL injection string must not error or return all rows
    res = c.get("/api/admin/messages", headers=adm_h, params={"q": "' OR '1'='1"})
    assert res.status_code == 200
    assert res.json()["total"] == 0

    # CSV export must prefix formula characters with an apostrophe
    csv_resp = c.get("/api/admin/messages/export.csv", headers=adm_h)
    assert csv_resp.status_code == 200
    assert "'=CMD" in csv_resp.text

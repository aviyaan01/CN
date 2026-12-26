"""Step 8 tests: E2EE zero-knowledge secret backup, App Lock (PIN hash + rate limit),
Multi-Device registry/revocation/2-socket real-time sync, and Unified Full-Text Search.
"""

import base64
import time

from fastapi.testclient import TestClient
import pytest

from app import db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_step8_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_step8.db"))
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
    with main_mod._app_lock_guard:
        main_mod._app_lock_failures.clear()
        main_mod._app_lock_locks.clear()
    yield


def _reg(c: TestClient, username: str, display: str) -> tuple[str, dict]:
    r = c.post(
        "/api/auth/register",
        json={
            "username": username,
            "full_name": f"{display} User",
            "display_name": display,
            "password": "Password123!",
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    return d["token"], d["user"]


def _recv_until(ws, target_type: str, max_reads: int = 35, pred=None) -> dict:
    for _ in range(max_reads):
        ev = ws.receive_json()
        if ev.get("type") == target_type and (pred is None or pred(ev)):
            return ev
    raise AssertionError(f"Did not receive WS event {target_type!r}")


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def test_e2ee_secret_backup_crud_validation_and_isolation():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "bk_alice", "Alice")
    t2, _ = _reg(c, "bk_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    # Initially missing
    assert c.get("/v1/e2ee/backup", headers=h1).status_code == 404

    # Weak KDF iterations rejected
    bad_iters = c.put(
        "/v1/e2ee/backup",
        headers=h1,
        json={
            "backup_version": 1,
            "kdf_salt_b64": _b64(b"s" * 16),
            "kdf_iterations": 5000,
            "iv_b64": _b64(b"i" * 12),
            "ciphertext_b64": _b64(b"encrypted-blob-payload"),
            "key_fingerprint": "abcd1234",
            "backup_type": "pin",
        },
    )
    assert bad_iters.status_code == 400

    # Invalid base64 rejected
    bad_b64 = c.put(
        "/v1/e2ee/backup",
        headers=h1,
        json={
            "backup_version": 1,
            "kdf_salt_b64": "%%%not-base64%%%",
            "kdf_iterations": 150000,
            "iv_b64": _b64(b"i" * 12),
            "ciphertext_b64": _b64(b"encrypted-blob-payload"),
            "key_fingerprint": "abcd1234",
            "backup_type": "pin",
        },
    )
    assert bad_b64.status_code == 400

    # Valid opaque encrypted backup stored
    salt_b64 = _b64(b"s" * 16)
    iv_b64 = _b64(b"i" * 12)
    ct_b64 = _b64(b"opaque-ciphertext-only-client-knows-key")
    r = c.put(
        "/v1/e2ee/backup",
        headers=h1,
        json={
            "backup_version": 1,
            "kdf_salt_b64": salt_b64,
            "kdf_iterations": 150000,
            "iv_b64": iv_b64,
            "ciphertext_b64": ct_b64,
            "key_fingerprint": "fp-alice-1",
            "backup_type": "recovery_key",
        },
    )
    assert r.status_code == 200, r.text

    # Owner retrieves exact ciphertext blob
    got = c.get("/v1/e2ee/backup", headers=h1)
    assert got.status_code == 200
    body = got.json()
    assert body["user_id"] == u1["id"]
    assert body["ciphertext_b64"] == ct_b64
    assert body["kdf_salt_b64"] == salt_b64
    assert body["iv_b64"] == iv_b64
    assert body["kdf_iterations"] == 150000
    assert body["backup_type"] == "recovery_key"

    # Cross-user isolation: Bob cannot read or delete Alice's backup
    assert c.get("/v1/e2ee/backup", headers=h2).status_code == 404
    assert c.delete("/v1/e2ee/backup", headers=h2).json()["deleted"] is False
    assert c.get("/v1/e2ee/backup", headers=h1).status_code == 200

    # Owner deletes backup
    assert c.delete("/v1/e2ee/backup", headers=h1).json()["deleted"] is True
    assert c.get("/v1/e2ee/backup", headers=h1).status_code == 404


def test_app_lock_hashed_pin_verify_rate_limit_and_disable():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "al_alice", "Alice")
    h1 = {"Authorization": f"Bearer {t1}"}

    st0 = c.get("/v1/security/app-lock", headers=h1)
    assert st0.status_code == 200
    assert st0.json()["enabled"] is False

    # Enable App Lock with PIN
    en = c.post(
        "/v1/security/app-lock",
        headers=h1,
        json={"enabled": True, "pin": "246810", "timeout_sec": 300},
    )
    assert en.status_code == 200, en.text
    assert en.json() == {"enabled": True, "timeout_sec": 300}

    # DB must NEVER store plaintext PIN
    import sqlite3
    with sqlite3.connect(db.DB_PATH) as conn:
        row = conn.execute(
            "SELECT app_lock_hash FROM user_settings WHERE user_id = ?",
            (u1["id"],),
        ).fetchone()
    stored_hash = row[0] if row else None
    assert stored_hash and stored_hash.startswith("pbkdf2_sha256$")
    assert "246810" not in stored_hash

    # Correct PIN succeeds
    assert c.post("/v1/security/app-lock/verify", headers=h1, json={"pin": "246810"}).status_code == 200

    # Disable requires current PIN
    assert c.post("/v1/security/app-lock", headers=h1, json={"enabled": False}).status_code in {400, 403}
    assert (
        c.post("/v1/security/app-lock", headers=h1, json={"enabled": False, "current_pin": "000000"}).status_code
        in {400, 403}
    )

    # 5 wrong PINs trigger HTTP 429 lockout
    statuses = [
        c.post("/v1/security/app-lock/verify", headers=h1, json={"pin": "999999"}).status_code
        for _ in range(5)
    ]
    assert statuses[:4] == [403, 403, 403, 403]
    assert statuses[4] == 429
    # Even right PIN blocked during lockout window
    assert c.post("/v1/security/app-lock/verify", headers=h1, json={"pin": "246810"}).status_code == 429

    # Clear lockout state and disable cleanly with current PIN
    with main_mod._app_lock_guard:
        main_mod._app_lock_locks.clear()
        main_mod._app_lock_failures.clear()
    dis = c.post(
        "/v1/security/app-lock",
        headers=h1,
        json={"enabled": False, "current_pin": "246810"},
    )
    assert dis.status_code == 200
    assert dis.json()["enabled"] is False


def test_multi_device_registry_revocation_and_two_socket_sync():
    c = TestClient(main_mod.app)
    t_a, u_a = _reg(c, "md_alice", "Alice")
    t_b, u_b = _reg(c, "md_bob", "Bob")
    h_a = {"Authorization": f"Bearer {t_a}"}
    h_b = {"Authorization": f"Bearer {t_b}"}

    # Make friends and create DM
    c.post("/v1/relationships", headers=h_a, json={"target_user_id": u_b["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h_b, json={"target_user_id": u_a["id"], "action": "accept"})
    conv = c.post("/v1/conversations", headers=h_a, json={"type": "direct", "user_id": u_b["id"]}).json()
    cid = conv["id"]

    # Register two devices for Alice
    d1 = c.post("/v1/devices/register", headers=h_a, json={"platform": "web", "device_name": "Chrome Laptop"}).json()
    d2 = c.post("/v1/devices/register", headers=h_a, json={"platform": "ios", "device_name": "Alice iPhone"}).json()
    assert d1["device_id"] != d2["device_id"]

    devs = c.get(f"/v1/devices?current_device_id={d1['device_id']}", headers=h_a).json()
    assert len(devs) == 2
    by_id = {d["device_id"]: d for d in devs}
    assert by_id[d1["device_id"]]["is_current"] is True
    assert by_id[d2["device_id"]]["is_current"] is False

    # 2-socket real-time sync: Alice Device 1 & Device 2 + Bob
    with c.websocket_connect("/ws") as ws_a1, c.websocket_connect("/ws") as ws_a2, c.websocket_connect("/ws") as ws_b:
        ws_a1.send_json({"type": "auth", "token": t_a, "protocol": "v2", "device_id": d1["device_id"]})
        ws_a2.send_json({"type": "auth", "token": t_a, "protocol": "v2", "device_id": d2["device_id"]})
        ws_b.send_json({"type": "auth", "token": t_b, "protocol": "v2"})
        _recv_until(ws_a1, "ready")
        _recv_until(ws_a2, "ready")
        _recv_until(ws_b, "ready")

        # Bob sends a message -> both Alice devices receive it
        ws_b.send_json({"type": "message:send", "conversation_id": cid, "client_msg_id": "b-md-1", "content": "hello both devices"})
        ack_b = _recv_until(ws_b, "message:ack")
        mid = ack_b["server_msg_id"]
        ev_a1 = _recv_until(ws_a1, "message:new", pred=lambda e: e.get("id") == mid)
        ev_a2 = _recv_until(ws_a2, "message:new", pred=lambda e: e.get("id") == mid)
        assert ev_a1["text"] == "hello both devices"
        assert ev_a2["text"] == "hello both devices"

        # Alice Device 1 marks message read -> Alice Device 2 receives self_sync read frame
        ws_a1.send_json({"type": "message:read", "conversation_id": cid, "last_read_message_id": mid})
        sync_read = _recv_until(
            ws_a2,
            "message:read",
            pred=lambda e: e.get("conversation_id") == cid and e.get("self_sync") is True,
        )
        assert sync_read["last_read_message_id"] == mid

        # Alice Device 1 pins conversation -> Alice Device 2 receives conversation:preferences_updated
        pr = c.patch(f"/v1/conversations/{cid}/preferences", headers=h_a, json={"is_pinned": True})
        assert pr.status_code == 200
        pref_sync = _recv_until(
            ws_a2,
            "conversation:preferences_updated",
            pred=lambda e: e.get("conversation_id") == cid,
        )
        assert pref_sync["is_pinned"] is True

        # Revoke Device 2 -> Device 2 gets device:revoked; Device 1 stays unaffected
        rev = c.delete(f"/v1/devices/{d2['device_id']}", headers=h_a)
        assert rev.status_code == 200
        assert rev.json()["disconnected_sockets"] == 1
        _recv_until(ws_a2, "device:revoked", pred=lambda e: e.get("device_id") == d2["device_id"])

        # Device 1 can still send a message
        ws_a1.send_json({"type": "message:send", "conversation_id": cid, "client_msg_id": "a1-after", "content": "still online"})
        _recv_until(ws_a1, "message:ack", pred=lambda e: e.get("client_msg_id") == "a1-after")

    # Reconnecting with revoked device_id is rejected
    with c.websocket_connect("/ws") as ws_bad:
        ws_bad.send_json({"type": "auth", "token": t_a, "protocol": "v2", "device_id": d2["device_id"]})
        err = ws_bad.receive_json()
        assert err["type"] == "error"


def test_unified_search_privacy_boundaries_and_wildcard_escaping():
    c = TestClient(main_mod.app)
    t_a, u_a = _reg(c, "sr_alice", "Alice Search")
    t_b, u_b = _reg(c, "sr_bob", "Bob Target")
    t_c, u_c = _reg(c, "sr_carol", "Carol Private")
    h_a = {"Authorization": f"Bearer {t_a}"}
    h_b = {"Authorization": f"Bearer {t_b}"}
    h_c = {"Authorization": f"Bearer {t_c}"}

    # Alice & Bob share a group; Bob & Carol share a private DM Alice is NOT in
    grp = c.post(
        "/v1/conversations",
        headers=h_a,
        json={"type": "group", "title": "Quantum Rocket Team", "member_ids": [u_b["id"]]},
    ).json()
    gid = grp["group"]["id"]
    dm_bc = c.post("/v1/conversations", headers=h_b, json={"type": "direct", "user_id": u_c["id"]}).json()
    bc_id = dm_bc["id"]

    # Insert test messages directly with exact controlled states
    now = int(time.time())
    m_ok, _ = db.save_conv_message(gid, u_a["id"], "sr-ok", "Alpha visible quantum note 100% done")
    m_under, _ = db.save_conv_message(gid, u_a["id"], "sr-u1", "Special token foo_bar here")
    m_under_decoy, _ = db.save_conv_message(gid, u_a["id"], "sr-u2", "Special token fooXbar decoy")
    m_unsent, _ = db.save_conv_message(gid, u_a["id"], "sr-un", "quantum secret unsent")
    db.delete_message_for_everyone(m_unsent["id"], u_a["id"], u_a["username"], False, 60)
    m_hidden, _ = db.save_conv_message(gid, u_b["id"], "sr-hi", "quantum hidden for alice")
    db.hide_message_for_user(m_hidden["id"], u_a["id"])
    m_expired, _ = db.save_conv_message(gid, u_a["id"], "sr-ex", "quantum expired message", expires_at=now - 10)
    assert m_expired["id"] > 0
    m_e2ee, _ = db.save_conv_message(gid, u_a["id"], "sr-e2", "quantum e2ee ciphertext", e2ee=True)
    assert m_e2ee["id"] > 0
    # Private message between Bob and Carol (Alice NOT member)
    db.save_conv_message(bc_id, u_b["id"], "sr-bc", "quantum topsecret carol only")

    # Search "quantum" as Alice -> only m_ok appears!
    res = c.get("/v1/search?q=quantum&scope=all", headers=h_a)
    assert res.status_code == 200, res.text
    data = res.json()
    msg_ids = [m["id"] for m in data["messages"]]
    assert msg_ids == [m_ok["id"]]
    assert any(cv["id"] == gid for cv in data["conversations"])

    # Search contacts
    cres = c.get("/v1/search?q=Bob&scope=contacts", headers=h_a).json()
    assert any(u["id"] == u_b["id"] for u in cres["contacts"])

    # Wildcard escaping: "_" matches literal underscore, NOT arbitrary char "X"
    w_under = c.get("/v1/search?q=foo_bar&scope=messages", headers=h_a).json()
    assert [m["id"] for m in w_under["messages"]] == [m_under["id"]]
    assert m_under_decoy["id"] not in [m["id"] for m in w_under["messages"]]

    # Wildcard escaping: "%" matches literal percent sign, NOT everything
    w_pct = c.get("/v1/search?q=100%25&scope=messages", headers=h_a).json()
    assert [m["id"] for m in w_pct["messages"]] == [m_ok["id"]]

    # Carol cannot see Alice & Bob's group messages
    c_res = c.get(f"/v1/search?q=quantum&scope=messages&conversation_id={gid}", headers=h_c).json()
    assert c_res["messages"] == []

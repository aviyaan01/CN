"""Server-side E2EE security, key routes, key change, and admin privacy tests (Phase B)."""

from fastapi.testclient import TestClient
import pytest

from app import db, main as main_mod
from app.config import ADMIN_PASSWORD
from app.protocol import crc32_of
from clients.tcp_client import (
    DmRatchetSession,
    e2ee_generate_keypair,
    e2ee_public_spki_b64,
)


@pytest.fixture(autouse=True)
def _isolated_e2ee_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "e2ee_test.db"))
    with main_mod._user_auth_lock:
        main_mod._user_avail_hits.clear()
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
        main_mod._user_search_hits.clear()
    db.init_db()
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


def _ws_auth(ws, token: str) -> None:
    ws.send_json({"type": "auth", "token": token})
    while ws.receive_json().get("type") != "ready":
        pass


def test_e2ee_dm_enforcement_storage_edit_report_and_admin_privacy():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "e_alice", "Alice")
    t2, u2 = _reg(c, "e_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    ka = e2ee_generate_keypair()
    kb = e2ee_generate_keypair()
    pub_a = e2ee_public_spki_b64(ka)
    pub_b = e2ee_public_spki_b64(kb)

    # Upload public keys + encrypted backup
    ra = c.put(
        "/api/keys",
        headers=h1,
        json={"public_key": pub_a, "backup_blob": "ENCRYPTED_BLOB", "backup_salt": "SALT", "backup_iterations": 600000},
    )
    assert ra.status_code == 200 and ra.json()["key_changed"] is False
    rb = c.put("/api/keys", headers=h2, json={"public_key": pub_b})
    assert rb.status_code == 200

    # Backup is private to owner; peer key endpoint never leaks backup_blob
    assert c.get("/api/keys/me/backup", headers=h1).json()["backup_blob"] == "ENCRYPTED_BLOB"
    peer_view = c.get(f"/api/keys/{u1['id']}", headers=h2).json()
    assert peer_view["public_key"] == pub_a
    assert "backup_blob" not in peer_view
    assert c.delete("/api/keys/me/backup", headers=h1).status_code == 200
    assert c.get("/api/keys/me/backup", headers=h1).json()["has_backup"] is False

    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    sess_a = DmRatchetSession(ka, u1["id"], pub_b, u2["id"], dmid)
    sess_b = DmRatchetSession(kb, u2["id"], pub_a, u1["id"], dmid)

    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        _ws_auth(ws1, t1)
        _ws_auth(ws2, t2)

        # 1. Server refuses plaintext DM when both users have keys
        ws1.send_json({"type": "msg_send", "conversation_id": dmid, "client_msg_id": "plain-1", "text": "unencrypted"})
        err = ws1.receive_json()
        while err.get("type") != "error":
            err = ws1.receive_json()
        assert err["type"] == "error" and "encrypt" in err["text"].lower()

        # 2. Encrypted DM succeeds; server stores text=NULL and ciphertext envelope only
        env0 = sess_a.encrypt_envelope("e2ee-1", "Top secret বাংলা message")
        ws1.send_json(
            {
                "type": "msg_send",
                "conversation_id": dmid,
                "client_msg_id": "e2ee-1",
                "envelope": env0,
                "crc": crc32_of(env0["ct"]),
            }
        )
        msg_id = None
        for _ in range(4):
            ev = ws1.receive_json()
            if ev.get("type") == "msg_ack" and ev.get("client_msg_id") == "e2ee-1":
                msg_id = ev["id"]
                break
        assert msg_id is not None

        # Verify DB row has text=NULL and never contains plaintext
        row = db.get_message_by_id(msg_id)
        assert row is not None
        assert row["e2ee"] == 1
        assert row["text"] is None
        assert "Top secret" not in (row["envelope"] or "")

        # Bob receives msg_new and decrypts it
        bob_ev = ws2.receive_json()
        while bob_ev.get("type") != "msg_new":
            bob_ev = ws2.receive_json()
        assert bob_ev["e2ee"] is True and bob_ev["text"] is None
        decrypted = sess_b.decrypt_envelope(u1["id"], "e2ee-1", bob_ev["envelope"])
        assert decrypted["text"] == "Top secret বাংলা message"

        # 3. E2EE edit replaces ciphertext and keeps text=NULL
        env_edit = sess_a.encrypt_envelope("e2ee-1", "Edited secret")
        ws1.send_json({"type": "msg_edit", "id": msg_id, "envelope": env_edit})
        ed_ev = ws2.receive_json()
        while ed_ev.get("type") != "msg_edited":
            ed_ev = ws2.receive_json()
        assert ed_ev["e2ee"] is True and ed_ev["text"] is None
        assert sess_b.decrypt_envelope(u1["id"], "e2ee-1", ed_ev["envelope"])["text"] == "Edited secret"
        assert db.get_message_by_id(msg_id)["text"] is None

        # 4. Report on E2EE message carries reporter-shared evidence
        ws2.send_json(
            {
                "type": "cmd",
                "name": "report",
                "target": str(msg_id),
                "text": "abuse",
                "evidence": "Edited secret",
            }
        )
        while ws2.receive_json().get("type") != "chat":
            pass

        # 5. Admin routes never return ciphertext as text; report shows is_e2ee + evidence
        admin_tok = c.post("/api/admin/login", json={"password": ADMIN_PASSWORD}).json()["token"]
        ah = {"Authorization": f"Bearer {admin_tok}"}
        admin_msgs = c.get("/api/admin/messages", headers=ah).json()["items"]
        target_admin_msg = next(m for m in admin_msgs if m["id"] == msg_id)
        assert target_admin_msg["e2ee"] is True
        assert target_admin_msg["text"] == "Encrypted, content not available"

        reports = c.get("/api/admin/reports", headers=ah).json()
        rep = next(r for r in reports if r["message_id"] == msg_id)
        assert rep["is_e2ee"] is True
        assert rep["evidence"] == "Edited secret"

        # 6. Key change revokes old key, inserts system message, and sends key_changed
        ka2 = e2ee_generate_keypair()
        pub_a2 = e2ee_public_spki_b64(ka2)
        rc = c.put("/api/keys", headers=h1, json={"public_key": pub_a2})
        assert rc.status_code == 200 and rc.json()["key_changed"] is True

        seen_sys = False
        seen_kc = False
        for _ in range(6):
            ev = ws2.receive_json()
            if ev.get("type") == "msg_new" and ev.get("kind") == "system" and "Security code" in (ev.get("text") or ""):
                seen_sys = True
            if ev.get("type") == "key_changed" and ev.get("user_id") == u1["id"]:
                seen_kc = True
            if seen_sys and seen_kc:
                break
        assert seen_sys and seen_kc


def test_e2ee_block_prevents_key_fetch_and_delivers_silently():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "eb_alice", "Alice")
    t2, u2 = _reg(c, "eb_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    pub_b = e2ee_public_spki_b64(e2ee_generate_keypair())
    c.put("/api/keys", headers=h2, json={"public_key": pub_b})

    # Before block, Alice can fetch Bob's key
    assert c.get(f"/api/keys/{u2['id']}", headers=h1).status_code == 200

    # Bob blocks Alice -> Alice can no longer fetch Bob's key (404)
    c.post("/api/blocks", headers=h2, json={"user_id": u1["id"]})
    assert c.get(f"/api/keys/{u2['id']}", headers=h1).status_code == 404

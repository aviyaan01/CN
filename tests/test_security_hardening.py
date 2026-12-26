"""Security hardening tests: TOTP 2FA (+ hashed recovery codes), strict app-layer RLS
across users/conversations/files/stories/polls/calls, HMAC-SHA256 webhook verification
with replay protection, and dependency/dependabot hygiene.
"""

import hashlib
import json
from pathlib import Path
import sqlite3
import time

from fastapi.testclient import TestClient
import pyotp
import pytest

from app import config as app_config, db, filetransfer, main as main_mod, security_webhooks

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolated_sec_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_sec.db"))
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path / "uploads")
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
    with main_mod._totp_guard:
        main_mod._totp_failures.clear()
        main_mod._totp_locks.clear()
    yield
    db.close_connections()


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


def test_totp_2fa_setup_login_recovery_disable_and_rate_limit():
    c = TestClient(main_mod.app)
    t_a, u_a = _reg(c, "tfa_alice", "Alice")
    h_a = {"Authorization": f"Bearer {t_a}"}

    assert c.get("/v1/security/2fa", headers=h_a).json()["enabled"] is False

    # Setup generates secret + otpauth URI
    setup = c.post("/v1/security/2fa/setup", headers=h_a)
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    assert setup.json()["otpauth_uri"].startswith("otpauth://totp/")
    totp = pyotp.TOTP(secret)

    # Wrong code rejected
    assert c.post("/v1/security/2fa/enable", headers=h_a, json={"code": "000000"}).status_code in {400, 403}

    # Valid code activates 2FA & returns 8 one-time recovery codes
    en = c.post("/v1/security/2fa/enable", headers=h_a, json={"code": totp.now()})
    assert en.status_code == 200, en.text
    rec_codes = en.json()["recovery_codes"]
    assert len(rec_codes) == 8

    # Recovery codes in DB MUST be hashed, never plaintext
    with sqlite3.connect(db.DB_PATH) as conn:
        hashes = [r[0] for r in conn.execute("SELECT code_hash FROM user_recovery_codes WHERE user_id = ?", (u_a["id"],)).fetchall()]
    assert len(hashes) == 8
    assert all(h.startswith("pbkdf2_sha256$") for h in hashes)
    for rc in rec_codes:
        assert all(rc not in h for h in hashes)

    # Login now requires 2FA challenge before issuing session token
    login1 = c.post("/api/auth/login", json={"username": "tfa_alice", "password": "Password123!"})
    assert login1.status_code == 200
    l1_body = login1.json()
    assert l1_body.get("requires_2fa") is True
    assert "token" not in l1_body
    chal1 = l1_body["challenge_token"]

    # Valid TOTP completes login & consumes challenge
    done1 = c.post("/api/auth/login/2fa", json={"challenge_token": chal1, "code": totp.now()})
    assert done1.status_code == 200
    assert done1.json()["token"]
    assert done1.json()["method"] == "totp"
    # Replay of consumed challenge is rejected
    assert c.post("/api/auth/login/2fa", json={"challenge_token": chal1, "code": totp.now()}).status_code == 401

    # One-time recovery code works ONCE and cannot be reused
    login2 = c.post("/api/auth/login", json={"username": "tfa_alice", "password": "Password123!"})
    chal2 = login2.json()["challenge_token"]
    rc0 = rec_codes[0]
    done2 = c.post("/api/auth/login/2fa", json={"challenge_token": chal2, "code": rc0})
    assert done2.status_code == 200 and done2.json()["method"] == "recovery"
    assert c.get("/v1/security/2fa", headers=h_a).json()["recovery_codes_remaining"] == 7

    login3 = c.post("/api/auth/login", json={"username": "tfa_alice", "password": "Password123!"})
    chal3 = login3.json()["challenge_token"]
    assert c.post("/api/auth/login/2fa", json={"challenge_token": chal3, "code": rc0}).status_code == 401

    # Brute-force protection: 4 more wrong attempts -> 429 lockout
    statuses = [
        c.post("/api/auth/login/2fa", json={"challenge_token": chal3, "code": "999999"}).status_code
        for _ in range(4)
    ]
    assert statuses[-1] == 429

    # Disable requires valid TOTP (reset lockout first)
    with main_mod._totp_guard:
        main_mod._totp_failures.clear()
        main_mod._totp_locks.clear()
    assert c.post("/v1/security/2fa/disable", headers=h_a, json={"code": "000000"}).status_code == 403
    dis = c.post("/v1/security/2fa/disable", headers=h_a, json={"code": totp.now()})
    assert dis.status_code == 200 and dis.json()["enabled"] is False
    # Password login issues token directly again
    login4 = c.post("/api/auth/login", json={"username": "tfa_alice", "password": "Password123!"})
    assert login4.status_code == 200 and "token" in login4.json()


def test_strict_app_layer_rls_cross_user_isolation(tmp_path):
    c = TestClient(main_mod.app)
    t_a, u_a = _reg(c, "rls_alice", "Alice")
    t_b, u_b = _reg(c, "rls_bob", "Bob")
    t_c, u_c = _reg(c, "rls_carol", "Carol")
    h_a = {"Authorization": f"Bearer {t_a}"}
    h_b = {"Authorization": f"Bearer {t_b}"}
    h_c = {"Authorization": f"Bearer {t_c}"}

    # Alice & Bob share a private DM
    dm = c.post("/v1/conversations", headers=h_a, json={"type": "direct", "user_id": u_b["id"]}).json()
    cid = dm["id"]
    msg, _ = db.save_conv_message(cid, u_a["id"], "rls-m1", "private dm secret")
    mid = msg["id"]
    db.pin_conv_message(cid, mid, u_a["id"], True)

    # Create a poll in Alice & Bob's DM
    poll_res = c.post(
        f"/v1/conversations/{cid}/polls",
        headers=h_a,
        json={"question": "Lunch?", "options": ["Pizza", "Sushi"], "allow_multiple": False},
    )
    assert poll_res.status_code == 200
    poll_id = poll_res.json()["poll"]["id"]
    opt_id = poll_res.json()["poll"]["options"][0]["id"]

    # Store a linked file and an unlinked file owned by Alice
    up_dir = filetransfer.UPLOADS_DIR
    up_dir.mkdir(parents=True, exist_ok=True)
    f_linked = "aabbcc112233"
    f_unlinked = "ddeeff445566"
    (up_dir / f"{f_linked}_secret.txt").write_bytes(b"secret-dm-file")
    (up_dir / f"{f_unlinked}_solo.txt").write_bytes(b"alice-only-file")
    db.record_file(
        f_linked, "secret.txt", 14, u_a["username"], "dm",
        str(up_dir / f"{f_linked}_secret.txt"),
        conversation_id=cid, message_id=mid, uploader_id=u_a["id"], mime="text/plain",
        sha256=hashlib.sha256(b"secret-dm-file").hexdigest(), kind="file",
    )
    db.record_file(
        f_unlinked, "solo.txt", 15, u_a["username"], "dm",
        str(up_dir / f"{f_unlinked}_solo.txt"),
        conversation_id=None, message_id=None, uploader_id=u_a["id"], mime="text/plain",
        sha256=hashlib.sha256(b"alice-only-file").hexdigest(), kind="file",
    )

    # Carol (non-member) receives 404 on every private DM resource
    assert c.get(f"/api/conversations/{cid}/messages", headers=h_c).status_code == 404
    assert c.get(f"/v1/conversations/{cid}/messages", headers=h_c).status_code == 404
    assert c.get(f"/api/conversations/{cid}/media", headers=h_c).status_code == 404
    assert c.post(f"/api/conversations/{cid}/read", headers=h_c, json={"up_to_id": mid}).status_code == 404
    assert c.get(f"/v1/conversations/{cid}/pins", headers=h_c).status_code == 404
    assert c.post(f"/v1/conversations/{cid}/pins/{mid}", headers=h_c).status_code == 404
    assert c.get(f"/v1/conversations/{cid}/albums", headers=h_c).status_code == 404
    assert c.post(f"/v1/conversations/{cid}/albums", headers=h_c, json={"album_name": "hack"}).status_code == 404
    assert c.patch(f"/v1/messages/{mid}", headers=h_c, json={"content": "hacked"}).status_code == 404
    assert c.delete(f"/v1/messages/{mid}?scope=all", headers=h_c).status_code == 404
    assert c.post(f"/v1/polls/{poll_id}/vote", headers=h_c, json={"option_ids": [opt_id]}).status_code == 404

    # File RLS: linked file blocked for Carol & unauthenticated legacy /files/{id}
    assert c.get(f"/files/{f_linked}").status_code == 401
    assert c.get(f"/files/{f_linked}", headers=h_c).status_code == 404
    assert c.get(f"/api/files/{f_linked}", headers=h_c).status_code == 404
    assert c.post(f"/api/files/{f_linked}/url", headers=h_c).status_code == 404
    # Member Bob CAN read linked file
    assert c.get(f"/files/{f_linked}", headers=h_b).status_code == 200

    # Unlinked file strictly owner-only (even Bob cannot access!)
    assert c.get(f"/api/files/{f_unlinked}", headers=h_a).status_code == 200
    assert c.get(f"/api/files/{f_unlinked}", headers=h_b).status_code == 404
    assert c.post(f"/api/files/{f_unlinked}/url", headers=h_b).status_code == 404
    assert c.get(f"/files/{f_unlinked}", headers=h_c).status_code == 404

    # Member Bob cannot edit Alice's message (403)
    assert c.patch(f"/v1/messages/{mid}", headers=h_b, json={"content": "tampered"}).status_code == 403

    # Story privacy: Bob cannot view Alice's viewer list or delete Alice's story (403)
    st = c.post("/v1/stories", headers=h_a, json={"media_type": "text", "caption": "My story"}).json()
    assert c.get(f"/v1/stories/{st['id']}/viewers", headers=h_b).status_code == 403
    assert c.delete(f"/v1/stories/{st['id']}", headers=h_b).status_code == 403

    # Call log isolation: Carol sees zero calls from Alice & Bob's DM
    call_row = db.create_call_record(cid, u_a["id"], "audio")
    assert call_row["id"] > 0
    assert c.get("/v1/calls", headers=h_c).json() == []


def test_webhook_hmac_sha256_and_replay_protection(monkeypatch):
    c = TestClient(main_mod.app)
    payload = json.dumps({"notification_type": "upload", "public_id": "abc"}).encode("utf-8")
    now = int(time.time())

    # Fail closed when WEBHOOK_SECRET is unset
    monkeypatch.setattr(app_config, "WEBHOOK_SECRET", "")
    assert c.post("/v1/webhooks/cloudinary", content=payload).status_code == 401

    secret = "super-secret-webhook-signing-key"
    monkeypatch.setattr(app_config, "WEBHOOK_SECRET", secret)

    # Unsigned request -> 401
    assert c.post("/v1/webhooks/cloudinary", content=payload).status_code == 401

    # Valid signature
    sig = security_webhooks.compute_webhook_signature(secret, now, payload)
    ok = c.post(
        "/v1/webhooks/cloudinary",
        content=payload,
        headers={"X-Webhook-Signature": sig, "X-Webhook-Timestamp": str(now), "Content-Type": "application/json"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "verified": True, "event": "upload"}

    # Tampered body -> 401
    tampered = json.dumps({"notification_type": "upload", "public_id": "HACKED"}).encode("utf-8")
    assert c.post(
        "/v1/webhooks/cloudinary",
        content=tampered,
        headers={"X-Webhook-Signature": sig, "X-Webhook-Timestamp": str(now), "Content-Type": "application/json"},
    ).status_code == 401

    # Stale timestamp (> 5m old) -> 401
    stale_ts = now - 600
    stale_sig = security_webhooks.compute_webhook_signature(secret, stale_ts, payload)
    assert c.post(
        "/v1/webhooks/cloudinary",
        content=payload,
        headers={"X-Webhook-Signature": stale_sig, "X-Webhook-Timestamp": str(stale_ts), "Content-Type": "application/json"},
    ).status_code == 401

    # Future timestamp (> 5m ahead) -> 401
    fut_ts = now + 600
    fut_sig = security_webhooks.compute_webhook_signature(secret, fut_ts, payload)
    assert c.post(
        "/v1/webhooks/cloudinary",
        content=payload,
        headers={"X-Webhook-Signature": fut_sig, "X-Webhook-Timestamp": str(fut_ts), "Content-Type": "application/json"},
    ).status_code == 401


def test_dependency_security_and_dependabot_config():
    reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "pyotp" in reqs
    dep = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'package-ecosystem: "pip"' in dep
    assert 'interval: "weekly"' in dep

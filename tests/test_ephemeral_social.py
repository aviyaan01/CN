"""Step 7 tests: 24h Stories (viewers, replies, expiry, privacy), 60-char Notes,
Vanish Mode (seen purge + screenshot detection alert), and Disappearing Messages reaper.
"""

import time

from fastapi.testclient import TestClient
import pytest

from app import db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_step7_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_step7.db"))
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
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


def _recv_until(ws, target_type: str, max_reads: int = 30) -> dict:
    for _ in range(max_reads):
        ev = ws.receive_json()
        if ev.get("type") == target_type:
            return ev
    raise AssertionError(f"Did not receive WS event {target_type!r}")


def test_stories_lifecycle_viewers_reply_expiry_and_blocking():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "st_alice", "Alice")
    t2, u2 = _reg(c, "st_bob", "Bob")
    t3, u3 = _reg(c, "st_eve", "Eve")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    # Befriend Alice & Bob; block Eve
    c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"})
    c.post("/v1/relationships", headers=h1, json={"target_user_id": u3["id"], "action": "block"})

    # Reject empty text story and unsafe media_url scheme
    assert c.post("/v1/stories", headers=h1, json={"media_type": "text", "caption": ""}).status_code == 400
    assert c.post("/v1/stories", headers=h1, json={"media_type": "image", "media_url": "javascript:alert(1)"}).status_code == 400

    # Create valid 24h text story
    s_res = c.post(
        "/v1/stories",
        headers=h1,
        json={"media_type": "text", "caption": "Hello 24h!", "bg_style": "gradient_messenger", "music_label": "Lo-Fi"},
    )
    assert s_res.status_code == 200
    sid = s_res.json()["id"]

    # Bob sees story with has_unviewed=True; blocked Eve sees nothing
    bob_groups = c.get("/v1/stories", headers=h2).json()
    assert any(g["author_id"] == u1["id"] and g["has_unviewed"] is True for g in bob_groups)
    assert not any(g["author_id"] == u1["id"] for g in c.get("/v1/stories", headers=h3).json())

    # View deduplication (calling twice counts as 1 viewer)
    assert c.post(f"/v1/stories/{sid}/view", headers=h2).json()["view_count"] == 1
    assert c.post(f"/v1/stories/{sid}/view", headers=h2).json()["view_count"] == 1
    bob_after = c.get("/v1/stories", headers=h2).json()
    assert any(g["author_id"] == u1["id"] and g["has_unviewed"] is False for g in bob_after)

    # Non-author gets 403 on viewer list & delete
    assert c.get(f"/v1/stories/{sid}/viewers", headers=h2).status_code == 403
    assert c.delete(f"/v1/stories/{sid}", headers=h2).status_code == 403
    viewers = c.get(f"/v1/stories/{sid}/viewers", headers=h1).json()
    assert len(viewers) == 1 and viewers[0]["user_id"] == u2["id"]

    # Private story reply creates DM with story_reply metadata
    rep = c.post(f"/v1/stories/{sid}/reply", headers=h2, json={"text": "Love this vibe!"})
    assert rep.status_code == 200
    assert rep.json()["message"]["metadata"]["story_reply"]["story_id"] == sid
    assert rep.json()["message"]["metadata"]["story_reply"]["preview_text"] == "Hello 24h!"

    # Blocked Eve cannot reply to story
    assert c.post(f"/v1/stories/{sid}/reply", headers=h3, json={"text": "blocked"}).status_code == 403

    # Expired story hidden from list & purged by reaper
    db._run_query("UPDATE stories SET expires_at = ? WHERE id = ?", (int(time.time()) - 10, sid))
    assert not any(g["author_id"] == u1["id"] for g in c.get("/v1/stories", headers=h2).json())
    purged = db.purge_expired_ephemeral()
    assert purged["stories_purged"] >= 1


def test_notes_60_char_limit_upsert_delete_and_expiry():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "nt_alice", "Alice")
    t2, u2 = _reg(c, "nt_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"})

    # Reject empty and 61-char note
    assert c.post("/v1/notes", headers=h1, json={"content": "   "}).status_code == 400
    assert c.post("/v1/notes", headers=h1, json={"content": "a" * 61}).status_code == 400

    # Valid 60-char note and upsert overwrite
    assert c.post("/v1/notes", headers=h1, json={"content": "b" * 60}).status_code == 200
    assert c.post("/v1/notes", headers=h1, json={"content": "Coffee time ☕"}).status_code == 200
    bob_notes = c.get("/v1/notes", headers=h2).json()
    assert any(n["user_id"] == u1["id"] and n["content"] == "Coffee time ☕" for n in bob_notes)

    # Delete clears note immediately
    assert c.delete("/v1/notes", headers=h1).status_code == 200
    assert not any(n["user_id"] == u1["id"] for n in c.get("/v1/notes", headers=h2).json())

    # Expiry filtering + reaper
    c.post("/v1/notes", headers=h1, json={"content": "Old note"})
    db._run_query("UPDATE user_notes SET expires_at = ? WHERE user_id = ?", (int(time.time()) - 5, u1["id"]))
    assert not any(n["user_id"] == u1["id"] for n in c.get("/v1/notes", headers=h2).json())
    assert db.purge_expired_ephemeral()["notes_purged"] >= 1


def test_vanish_mode_screenshot_alert_and_disappearing_messages():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "vn_alice", "Alice")
    t2, u2 = _reg(c, "vn_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"})
    dm = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()
    dmid = dm["id"]

    # Normal message saved before Vanish Mode MUST survive vanish:clear
    norm_msg, _ = db.save_conv_message(dmid, u1["id"], "norm-1", "Keep me forever")

    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")

        # Turn ON Vanish Mode
        ep = c.patch(f"/v1/conversations/{dmid}/ephemeral", headers=h1, json={"vanish_mode": True})
        assert ep.status_code == 200 and ep.json()["vanish_mode"] is True
        assert _recv_until(ws2, "conversation:ephemeral_updated")["vanish_mode"] is True

        # Send vanish message
        ws1.send_json({
            "type": "message:send",
            "conversation_id": dmid,
            "client_msg_id": "van-1",
            "content": "secret vanish message",
        })
        van_ack = _recv_until(ws1, "message:ack")
        van_id = van_ack["server_msg_id"]
        # Skip the "Alice turned on Vanish Mode" system message that precedes van-1
        van_new = _recv_until(ws2, "message:new")
        while van_new.get("id") != van_id:
            van_new = _recv_until(ws2, "message:new")
        assert van_new["is_vanish"] is True

        # Screenshot detection alert
        ws2.send_json({"type": "ephemeral:screenshot", "conversation_id": dmid})
        shot_ev = _recv_until(ws1, "message:new")
        while "screenshot" not in (shot_ev.get("text") or "").lower():
            shot_ev = _recv_until(ws1, "message:new")
        assert shot_ev["kind"] == "system"

        # Mark vanish message as read by Bob, then clear vanish messages
        db.mark_messages_read(dmid, u2["id"], van_id)
        ws2.send_json({"type": "vanish:clear", "conversation_id": dmid})
        cleared = _recv_until(ws1, "vanish:cleared")
        assert van_id in cleared["message_ids"]

    hist = c.get(f"/v1/conversations/{dmid}/messages", headers=h1).json()
    ids_left = {m["id"] for m in hist}
    assert norm_msg["id"] in ids_left
    assert van_id not in ids_left

    # Disappearing Messages: invalid timer rejected (400), valid timer sets expires_at & reaper purges
    assert c.patch(f"/v1/conversations/{dmid}/ephemeral", headers=h1, json={"vanish_mode": False, "disappearing_sec": 42}).status_code == 400
    assert c.patch(f"/v1/conversations/{dmid}/ephemeral", headers=h1, json={"vanish_mode": False, "disappearing_sec": 300}).status_code == 200

    with c.websocket_connect("/ws") as ws1:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        _recv_until(ws1, "ready")
        ws1.send_json({
            "type": "message:send",
            "conversation_id": dmid,
            "client_msg_id": "disp-1",
            "content": "will expire",
        })
        disp_id = _recv_until(ws1, "message:ack")["server_msg_id"]

    row = db.get_message_by_id(disp_id)
    assert row is not None and row["expires_at"] is not None

    # Force expiry -> hidden immediately from API & purged by reaper
    db._run_query("UPDATE messages SET expires_at = ? WHERE id = ?", (int(time.time()) - 5, disp_id))
    hist_after_exp = c.get(f"/v1/conversations/{dmid}/messages", headers=h1).json()
    assert disp_id not in {m["id"] for m in hist_after_exp}
    assert db.purge_expired_ephemeral()["messages_purged"] >= 1
    assert db.get_message_by_id(disp_id) is None

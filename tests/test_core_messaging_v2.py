"""Comprehensive tests for Step 3 Core Messaging Engine (v2 WS protocol & /v1/ REST APIs)."""

import time
import uuid

from fastapi.testclient import TestClient
import pytest

from app import db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_v2_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "msg_v2_test.db"))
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
        json={"username": username, "full_name": display, "display_name": display, "password": "StrongPass9!"},
    )
    assert r.status_code == 200
    d = r.json()
    return d["token"], d["user"]


def _recv_until(ws, expected_type: str, max_frames: int = 80) -> dict:
    for _ in range(max_frames):
        frame = ws.receive_json()
        if frame.get("type") == expected_type:
            return frame
    raise AssertionError(f"Did not receive {expected_type!r} within {max_frames} WS frames")


def test_v2_idempotency_receipts_typing_and_reactions():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "v2_alice", "Alice")
    t2, u2 = _reg(c, "v2_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    cmid = str(uuid.uuid4())
    with c.websocket_connect("/ws") as ws1:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ready1 = _recv_until(ws1, "ready")
        assert ready1["protocol"] == "v2"

        # Typing start & stop broadcast
        with c.websocket_connect("/ws") as ws2:
            ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
            _recv_until(ws2, "ready")

            ws1.send_json({"type": "typing:start", "conversation_id": dmid})
            t_start = _recv_until(ws2, "typing:start")
            assert t_start["user_id"] == u1["id"]
            assert t_start["conversation_id"] == dmid

            ws1.send_json({"type": "typing:stop", "conversation_id": dmid})
            t_stop = _recv_until(ws2, "typing:stop")
            assert t_stop["user_id"] == u1["id"]

            # Send message with UUID client_msg_id
            ws1.send_json({
                "type": "message:send",
                "conversation_id": dmid,
                "client_msg_id": cmid,
                "content": "hello v2",
                "attachments": [],
            })
            ack1 = _recv_until(ws1, "message:ack")
            assert ack1["client_msg_id"] == cmid
            assert ack1["status"] == "delivered"
            mid = ack1["server_msg_id"]

            new_ev = _recv_until(ws2, "message:new")
            assert new_ev["id"] == mid
            assert new_ev["content"] == "hello v2"

            # Explicit client message:delivered ack
            ws2.send_json({"type": "message:delivered", "conversation_id": dmid, "message_id": mid})

            # Duplicate send with same client_msg_id returns exact same server_msg_id
            ws1.send_json({
                "type": "message:send",
                "conversation_id": dmid,
                "client_msg_id": cmid,
                "content": "hello v2",
            })
            ack2 = _recv_until(ws1, "message:ack")
            assert ack2["server_msg_id"] == mid
            rows = c.get(f"/v1/conversations/{dmid}/messages?limit=40", headers=h1).json()
            assert len(rows) == 1

            # Read receipt via REST /v1/conversations/{id}/read -> WS message:read
            r_read = c.post(f"/v1/conversations/{dmid}/read", headers=h2, json={"last_read_message_id": mid})
            assert r_read.status_code == 200
            read_ev = _recv_until(ws1, "message:read")
            assert read_ev["last_read_message_id"] == mid
            assert read_ev["user_id"] == u2["id"]

            # Conversation list exposes member_reads for mini Seen avatar
            v1_convs = c.get("/v1/conversations?limit=30", headers=h1).json()["items"]
            dm_item = next(x for x in v1_convs if x["id"] == dmid)
            assert dm_item["member_reads"][0]["last_read_message_id"] == mid
            assert dm_item["member_reads"][0]["user_id"] == u2["id"]

            # Reactions: add, replace, custom emoji, toggle off, and details
            ws2.send_json({"type": "reaction:toggle", "message_id": mid, "emoji": "❤️"})
            r1 = _recv_until(ws1, "reaction:update")
            assert r1["counts"] == {"❤️": 1}
            assert r1["details"][0]["user_id"] == u2["id"]

            ws2.send_json({"type": "reaction:toggle", "message_id": mid, "emoji": "😆"})
            r2 = _recv_until(ws1, "reaction:update")
            assert r2["counts"] == {"😆": 1}

            res_custom = c.post(f"/v1/messages/{mid}/reactions", headers=h2, json={"emoji": "🔥"})
            assert res_custom.status_code == 200
            assert res_custom.json()["counts"] == {"🔥": 1}
            r_rest = _recv_until(ws1, "reaction:update")
            assert r_rest["counts"] == {"🔥": 1}

            ws2.send_json({"type": "reaction:toggle", "message_id": mid, "emoji": "🔥"})
            r3 = _recv_until(ws1, "reaction:update")
            assert r3["counts"] == {}


def test_v2_edit_15m_unsend_remove_pin_and_forward():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "e2_alice", "Alice")
    t2, u2 = _reg(c, "e2_bob", "Bob")
    t3, u3 = _reg(c, "e2_carol", "Carol")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    dm_ab = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()["id"]
    dm_ac = c.post("/api/conversations/dm", headers=h1, json={"user_id": u3["id"]}).json()["id"]
    grp = c.post("/api/groups", headers=h1, json={"name": "Crew", "member_ids": [u2["id"], u3["id"]]}).json()["group"]["id"]

    fresh, _ = db.save_conv_message(dm_ab, u1["id"], "v2-fresh", "initial content", ts=int(time.time()))
    mid = fresh["id"]
    old, _ = db.save_conv_message(dm_ab, u1["id"], "v2-old", "ancient msg", ts=int(time.time()) - 950)
    old_id = old["id"]

    # Non-sender cannot edit (403)
    assert c.patch(f"/v1/messages/{mid}", headers=h2, json={"content": "hacked"}).status_code == 403
    # Expired >15m edit rejected (400)
    assert c.patch(f"/v1/messages/{old_id}", headers=h1, json={"content": "too late"}).status_code == 400
    # Valid edit within 15m succeeds & broadcasts message:edited
    with c.websocket_connect("/ws") as ws2:
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws2, "ready")

        ed = c.patch(f"/v1/messages/{mid}", headers=h1, json={"content": "updated content"})
        assert ed.status_code == 200
        assert ed.json()["content"] == "updated content"
        ed_ws = _recv_until(ws2, "message:edited")
        assert ed_ws["message_id"] == mid
        assert ed_ws["content"] == "updated content"

        # Pin & Unpin broadcast
        pin_res = c.post(f"/v1/conversations/{dm_ab}/pins/{mid}", headers=h2)
        assert pin_res.status_code == 200
        assert pin_res.json()["pinned"] is True
        pin_ws = _recv_until(ws2, "message:pinned")
        assert pin_ws["message_id"] == mid
        assert pin_ws["pinned"] is True
        assert len(c.get(f"/v1/conversations/{dm_ab}/pins", headers=h1).json()) == 1

        # Forward to multiple destinations (DM + Group)
        fwd = c.post(
            f"/v1/messages/{mid}/forward",
            headers=h1,
            json={"target_conversation_ids": [dm_ac, grp]},
        )
        assert fwd.status_code == 200
        items = fwd.json()["items"]
        assert len(items) == 2
        assert all(it["forwarded"] is True and it["forwarded_from_id"] == mid for it in items)
        grp_msgs = c.get(f"/v1/conversations/{grp}/messages?limit=40", headers=h3).json()
        assert any(m["forwarded"] is True and m["content"] == "updated content" for m in grp_msgs)

        # Unpin
        unpin_res = c.delete(f"/v1/conversations/{dm_ab}/pins/{mid}", headers=h1)
        assert unpin_res.status_code == 200
        assert c.get(f"/v1/conversations/{dm_ab}/pins", headers=h1).json() == []

        # Non-sender cannot unsend for everyone (403)
        assert c.delete(f"/v1/messages/{mid}?scope=all", headers=h2).status_code == 403

        # Remove for you hides only for Bob
        assert c.delete(f"/v1/messages/{old_id}?scope=me", headers=h2).status_code == 200
        assert all(m["id"] != old_id for m in c.get(f"/v1/conversations/{dm_ab}/messages", headers=h2).json())
        assert any(m["id"] == old_id for m in c.get(f"/v1/conversations/{dm_ab}/messages", headers=h1).json())

        # Unsend for everyone clears server content and broadcasts message:unsent
        uns = c.delete(f"/v1/messages/{mid}?scope=all", headers=h1)
        assert uns.status_code == 200
        uns_ws = _recv_until(ws2, "message:unsent")
        assert uns_ws["message_id"] == mid
        raw_row = db.get_message_by_id(mid)
        assert raw_row["text"] is None
        assert raw_row["deleted_for_all_at"] is not None


def test_v2_cursor_pagination_and_show_active_privacy():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "pg_alice", "Alice")
    t2, u2 = _reg(c, "pg_bob", "Bob")
    t3, u3 = _reg(c, "pg_carol", "Carol")
    t4, u4 = _reg(c, "pg_dave", "Dave")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    dm1 = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()["id"]
    dm2 = c.post("/api/conversations/dm", headers=h1, json={"user_id": u3["id"]}).json()["id"]
    dm3 = c.post("/api/conversations/dm", headers=h1, json={"user_id": u4["id"]}).json()["id"]

    # Pin dm2 so ordering puts dm2 first
    c.patch(f"/api/conversations/{dm2}/me", headers=h1, json={"pinned": True})

    # Add 25 messages to dm1 to verify cursor message pagination
    for i in range(25):
        db.save_conv_message(dm1, u1["id"], f"page-{i}", f"msg-{i}", ts=1700000000 + i)

    # Conversation cursor pagination (limit=2 -> 2 pages across Lobby + 3 DMs -> None cursor)
    p1 = c.get("/v1/conversations?limit=2", headers=h1).json()
    assert len(p1["items"]) == 2
    assert p1["items"][0]["id"] == dm2
    assert p1["next_cursor"] is not None
    p2 = c.get(f"/v1/conversations?cursor={p1['next_cursor']}&limit=2", headers=h1).json()
    assert len(p2["items"]) == 2
    assert p2["next_cursor"] is None
    all_ids = [x["id"] for x in p1["items"] + p2["items"]]
    assert {dm1, dm2, dm3}.issubset(set(all_ids))
    assert len(all_ids) == len(set(all_ids)) == 4

    # Message cursor pagination
    m_page1 = c.get(f"/v1/conversations/{dm1}/messages?limit=10", headers=h1).json()
    assert len(m_page1) == 10
    assert [m["content"] for m in m_page1] == [f"msg-{i}" for i in range(24, 14, -1)]
    m_page2 = c.get(f"/v1/conversations/{dm1}/messages?before_id={m_page1[-1]['id']}&limit=10", headers=h1).json()
    assert len(m_page2) == 10
    m_page3 = c.get(f"/v1/conversations/{dm1}/messages?before_id={m_page2[-1]['id']}&limit=10", headers=h1).json()
    assert len(m_page3) == 5
    assert [m["content"] for m in m_page3] == ["msg-4", "msg-3", "msg-2", "msg-1", "msg-0"]

    # show_active privacy toggle hides both sides in Messenger style + broadcasts presence:update
    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        _recv_until(ws1, "ready")
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws2, "ready")

        # Initially visible
        convs_a = c.get("/v1/conversations", headers=h1).json()["items"]
        assert next(x for x in convs_a if x["id"] == dm1)["other_user"]["online"] is True

        # Alice disables show_active -> neither Alice nor Bob sees active status
        r_set = c.put("/api/me/settings", headers=h1, json={"show_active": False})
        assert r_set.status_code == 200
        assert r_set.json()["show_active"] is False

        pres_ev = _recv_until(ws2, "presence:update")
        assert pres_ev["user_id"] == u1["id"]
        assert pres_ev["is_online"] is False
        assert pres_ev["last_seen_at"] is None

        convs_a_off = c.get("/v1/conversations", headers=h1).json()["items"]
        assert next(x for x in convs_a_off if x["id"] == dm1)["other_user"]["online"] is False
        convs_b_off = c.get("/v1/conversations", headers=h2).json()["items"]
        assert next(x for x in convs_b_off if x["id"] == dm1)["other_user"]["online"] is False

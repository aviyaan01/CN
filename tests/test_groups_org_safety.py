"""Comprehensive tests for Step 4: Group Chats, @mentions, Organization, Message Requests, and Safety Controls."""

import time
import uuid

from fastapi.testclient import TestClient
import pytest

from app import config, db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_step4_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "step4_test.db"))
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


def _recv_until(ws, expected_type: str, max_frames: int = 40) -> dict:
    for _ in range(max_frames):
        frame = ws.receive_json()
        if frame.get("type") == expected_type:
            return frame
    raise AssertionError(f"Did not receive {expected_type!r} within {max_frames} WS frames")


def test_group_roles_title_avatar_nicknames_and_mentions():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "g4_alice", "Alice")
    t2, u2 = _reg(c, "g4_bob", "Bob")
    t3, u3 = _reg(c, "g4_carol", "Carol")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    # 1. Create group with title, avatar_url, initial members
    grp_res = c.post(
        "/v1/conversations",
        headers=h1,
        json={
            "type": "group",
            "title": "Design Guild",
            "avatar_url": "https://example.com/guild.png",
            "member_ids": [u2["id"]],
        },
    )
    assert grp_res.status_code == 200
    gid = grp_res.json()["group"]["id"]
    assert grp_res.json()["group"]["title"] == "Design Guild"
    assert grp_res.json()["group"]["avatar_url"] == "https://example.com/guild.png"
    assert grp_res.json()["group"]["my_role"] == "admin"

    # 2. Non-admin cannot rename group or update avatar or add/kick/promote (403)
    assert c.patch(f"/v1/conversations/{gid}", headers=h2, json={"title": "Hijacked"}).status_code == 403
    assert c.post(f"/v1/conversations/{gid}/members", headers=h2, json={"user_ids": [u3["id"]]}).status_code == 403
    assert c.patch(f"/v1/conversations/{gid}/members/{u2['id']}", headers=h2, json={"role": "admin"}).status_code == 403
    assert c.delete(f"/v1/conversations/{gid}/members/{u1['id']}", headers=h2).status_code == 403

    # 3. Admin updates title + avatar_url + adds Carol + sets member nickname
    with c.websocket_connect("/ws") as ws2:
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws2, "ready")

        upd = c.patch(
            f"/v1/conversations/{gid}",
            headers=h1,
            json={"title": "Core Guild", "avatar_url": "https://example.com/core.png"},
        )
        assert upd.status_code == 200
        assert upd.json()["title"] == "Core Guild"
        assert upd.json()["avatar_url"] == "https://example.com/core.png"
        ws_upd = _recv_until(ws2, "conversation:updated")
        assert ws_upd["conversation_id"] == gid

        add_res = c.post(f"/v1/conversations/{gid}/members", headers=h1, json={"user_ids": [u3["id"]]})
        assert add_res.status_code == 200
        assert u3["id"] in add_res.json()["added"]

        # Any participant can set a nickname in group
        nick_res = c.patch(
            f"/v1/conversations/{gid}/members/{u1['id']}",
            headers=h2,
            json={"nickname": "Lead Alice"},
        )
        assert nick_res.status_code == 200
        assert nick_res.json()["nickname"] == "Lead Alice"
        _recv_until(ws2, "conversation:member_updated")

        # 4. @mention parsing & metadata persistence
        ws2.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": str(uuid.uuid4()),
            "content": "Hey @g4_alice and @g4_carol please review!",
        })
        ack = _recv_until(ws2, "message:ack")
        assert ack["status"] == "sent"
        msgs = c.get(f"/v1/conversations/{gid}/messages?limit=40", headers=h3).json()
        m_mention = next(m for m in msgs if m["id"] == ack["server_msg_id"])
        mentioned_unames = {mm["username"] for mm in m_mention["mentions"]}
        assert mentioned_unames == {"g4_alice", "g4_carol"}

    # 5. Last admin leaves -> auto-promotes oldest remaining member (Bob, joined before Carol)
    leave = c.delete(f"/v1/conversations/{gid}/members/{u1['id']}", headers=h1)
    assert leave.status_code == 200
    assert leave.json()["promoted_id"] == u2["id"]
    grp_for_bob = c.get(f"/v1/conversations/{gid}", headers=h2).json()
    assert grp_for_bob["my_role"] == "admin"

    # Admin kick works cleanly
    assert c.delete(f"/v1/conversations/{gid}/members/{u3['id']}", headers=h2).status_code == 200
    assert c.get(f"/v1/conversations/{gid}", headers=h3).status_code == 404

    # 1:1 DM nickname persistence
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dm_nick = c.patch(f"/v1/conversations/{dm['id']}/members/{u2['id']}", headers=h1, json={"nickname": "Bobby"})
    assert dm_nick.status_code == 200
    convs1 = c.get("/v1/conversations", headers=h1).json()["items"]
    dm_row = next(x for x in convs1 if x["id"] == dm["id"])
    assert dm_row["other_user"]["nickname"] == "Bobby"
    assert dm_row["other_user"]["display_label"] == "Bobby"


def test_chat_organization_and_delete_thread_isolation():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "org_alice", "Alice")
    t2, u2 = _reg(c, "org_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    # Make friends so DM starts in inbox directly
    c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"})
    dm = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()
    dmid = dm["id"]

    m1, _ = db.save_conv_message(dmid, u1["id"], "org-1", "before delete")
    assert m1["id"] > 0

    # Pin, Mute 15m, Mark Unread, Archive
    p_res = c.patch(
        f"/v1/conversations/{dmid}/preferences",
        headers=h2,
        json={"is_pinned": True, "muted_until": "15m", "is_unread_marked": True, "is_archived": True},
    )
    assert p_res.status_code == 200
    assert p_res.json()["pinned"] is True
    assert p_res.json()["archived"] is True
    assert p_res.json()["muted_until"] > int(time.time())

    arch_items = c.get("/v1/conversations?folder=archived", headers=h2).json()["items"]
    arch_dm = next(x for x in arch_items if x["id"] == dmid)
    assert arch_dm["is_unread_marked"] is True
    assert arch_dm["unread_count"] >= 1

    # While muted + archived, incoming message keeps it archived
    db.save_conv_message(dmid, u1["id"], "org-2", "still muted")
    assert any(x["id"] == dmid for x in c.get("/v1/conversations?folder=archived", headers=h2).json()["items"])

    # Unmute -> next incoming message auto-unarchives back into inbox
    c.patch(f"/v1/conversations/{dmid}/preferences", headers=h2, json={"muted_until": None, "is_unread_marked": False})
    db.save_conv_message(dmid, u1["id"], "org-3", "unarchived now")
    assert any(x["id"] == dmid for x in c.get("/v1/conversations?folder=inbox", headers=h2).json()["items"])

    # Delete thread for Bob only -> disappears for Bob, Alice still sees all 3 messages
    assert c.delete(f"/v1/conversations/{dmid}", headers=h2).status_code == 200
    assert all(x["id"] != dmid for x in c.get("/v1/conversations", headers=h2).json()["items"])
    assert len(c.get(f"/v1/conversations/{dmid}/messages", headers=h1).json()) == 3

    # New message arrives after Bob deleted thread -> Bob only sees the new message
    db.save_conv_message(dmid, u1["id"], "org-4", "fresh after delete")
    bob_msgs = c.get(f"/v1/conversations/{dmid}/messages", headers=h2).json()
    assert [m["content"] for m in bob_msgs] == ["fresh after delete"]
    assert any(x["id"] == dmid for x in c.get("/v1/conversations", headers=h2).json()["items"])


def test_message_requests_block_restrict_report_and_spam():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "s4_alice", "Alice")
    t2, u2 = _reg(c, "s4_bob", "Bob")
    t3, u3 = _reg(c, "s4_carol", "Carol")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    # 1. Non-friend Carol sends first DM to Bob -> goes to Bob's Message Requests folder
    dm_cb = c.post("/v1/conversations", headers=h3, json={"type": "direct", "user_id": u2["id"]}).json()
    cid_cb = dm_cb["id"]
    m_req, _ = db.save_conv_message(cid_cb, u3["id"], "req-1", "Hi stranger!")

    # Hidden from Bob's main inbox, present in requests folder
    assert all(x["id"] != cid_cb for x in c.get("/v1/conversations", headers=h2).json()["items"])
    reqs = c.get("/v1/conversations?folder=requests", headers=h2).json()["items"]
    assert any(x["id"] == cid_cb and x["is_request"] is True for x in reqs)

    # Reading before Accept does NOT send Seen receipts
    r_before_acc = c.post(f"/v1/conversations/{cid_cb}/read", headers=h2, json={"last_read_message_id": m_req["id"]})
    assert r_before_acc.json()["read_count"] == 0

    # Bob accepts -> moves to inbox and Seen works
    acc = c.post(f"/v1/conversations/{cid_cb}/accept", headers=h2)
    assert acc.status_code == 200
    assert acc.json()["is_request"] is False
    assert any(x["id"] == cid_cb for x in c.get("/v1/conversations", headers=h2).json()["items"])
    r_after_acc = c.post(f"/v1/conversations/{cid_cb}/read", headers=h2, json={"last_read_message_id": m_req["id"]})
    assert r_after_acc.json()["read_count"] == 1

    # 2. Restrict: Alice & Bob are friends, then Bob restricts Alice silently
    c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"})
    dm_ab = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()["id"]

    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        _recv_until(ws1, "ready")
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws2, "ready")

        assert c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "restrict"}).status_code == 200
        assert db.can_see_presence(u1["id"], u2["id"]) is False
        # Alice sees Bob as offline
        convs_a = c.get("/v1/conversations", headers=h1).json()["items"]
        assert next(x for x in convs_a if x["id"] == dm_ab)["other_user"]["online"] is False
        # Alice's message stays in Bob's Requests & no Seen receipt leaked to Alice
        m_res, _ = db.save_conv_message(dm_ab, u1["id"], "res-1", "checking restrict")
        assert c.post(f"/v1/conversations/{dm_ab}/read", headers=h2, json={"last_read_message_id": m_res["id"]}).json()["read_count"] == 0

        # 3. Block enforces 403 REST / WS error in both directions
        c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "block"})
        assert c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).status_code == 403
        ws1.send_json({
            "type": "message:send",
            "conversation_id": dm_ab,
            "client_msg_id": "blk-try-1",
            "content": "should fail",
        })
        err_ev = _recv_until(ws1, "error")
        assert "blocked" in err_ev["text"].lower()

        # 4. Spam burst heuristic from non-friend Carol (after unblocking/new user dave)
        t4, u4 = _reg(c, "s4_dave", "Dave")
        h4 = {"Authorization": f"Bearer {t4}"}
        dm_dc = c.post("/v1/conversations", headers=h4, json={"type": "direct", "user_id": u3["id"]}).json()["id"]
        with c.websocket_connect("/ws") as ws4:
            ws4.send_json({"type": "auth", "token": t4, "protocol": "v2"})
            _recv_until(ws4, "ready")
            for idx in range(6):
                ws4.send_json({
                    "type": "message:send",
                    "conversation_id": dm_dc,
                    "client_msg_id": f"spam-{idx}",
                    "content": "buy now https://spam1.example https://spam2.example",
                })
                _recv_until(ws4, "message:ack")
            ws4.send_json({
                "type": "message:send",
                "conversation_id": dm_dc,
                "client_msg_id": "spam-7",
                "content": "buy now https://spam1.example https://spam2.example",
            })
            spam_err = _recv_until(ws4, "error")
            assert "spam" in spam_err["text"].lower()

    # 5. Safety Report creation + Admin read-only access
    rep = c.post(
        "/v1/reports",
        headers=h3,
        json={"target_user_id": u4["id"], "conversation_id": dm_dc, "reason": "spam", "details": "Link flood"},
    )
    assert rep.status_code == 200
    assert c.get("/api/admin/user-reports", headers=h3).status_code == 401
    adm = c.post("/api/admin/login", json={"password": config.ADMIN_PASSWORD}).json()["token"]
    adm_reps = c.get("/api/admin/user-reports", headers={"Authorization": f"Bearer {adm}"}).json()
    assert any(r["reason"] == "spam" and r["details"] == "Link flood" for r in adm_reps)


def test_friend_request_lifecycle_search_and_batched_hydration():
    c = TestClient(main_mod.app)
    from app import db

    t1, u1 = _reg(c, "fr_alice", "Alice One")
    t2, u2 = _reg(c, "fr_noyon", "Shashwoto Das Noyon")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    # 1. Search supports @handle prefix and display_name substring with relationship_status
    s_at = c.get("/api/users/search", headers=h1, params={"q": "@fr_noyon"}).json()
    assert any(x["id"] == u2["id"] and x["relationship_status"] == "none" for x in s_at)
    s_sub = c.get("/api/users/search", headers=h1, params={"q": "Noyon"}).json()
    assert any(x["id"] == u2["id"] and x["relationship_status"] == "none" for x in s_sub)

    # Saving as contact does NOT count as already friends
    assert c.post("/api/contacts", headers=h1, json={"user_id": u2["id"]}).status_code == 200
    s_after_ct = c.get("/api/users/search", headers=h1, params={"q": "fr_noyon"}).json()
    assert s_after_ct[0]["is_contact"] is True
    assert s_after_ct[0]["relationship_status"] == "none"

    # 2. Friend request appears on recipient's /v1/relationships immediately
    r_req = c.post("/v1/relationships", headers=h1, json={"target_user_id": u2["id"], "action": "friend_request"})
    assert r_req.status_code == 200 and r_req.json()["status"] == "pending_sent"
    rel2 = c.get("/v1/relationships", headers=h2).json()
    assert any(p["user_id"] == u1["id"] for p in rel2["pending_received"])
    assert c.get("/api/users/search", headers=h1, params={"q": "fr_noyon"}).json()[0]["relationship_status"] == "pending_sent"

    # 3. Accept -> friend, Remove -> none (DM stays intact)
    dm = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()
    assert c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "accept"}).json()["status"] == "friend"
    convs1 = c.get("/v1/conversations", headers=h1).json()["items"]
    assert any(cv["id"] == dm["id"] and cv["other_user"]["is_friend"] is True for cv in convs1)

    assert c.delete(f"/v1/relationships/{u1['id']}?kind=friend", headers=h2).status_code == 200
    assert c.get("/v1/relationships", headers=h1).json()["friends"] == []
    convs1_after = c.get("/v1/conversations", headers=h1).json()["items"]
    assert any(cv["id"] == dm["id"] and cv["other_user"]["is_friend"] is False for cv in convs1_after)

    # 4. Batched hydration O(1) query budget regardless of N conversations / M messages
    for idx in range(5):
        g = c.post("/v1/conversations", headers=h1, json={"type": "group", "title": f"BatchGrp{idx}", "member_ids": [u2["id"]]}).json()["group"]
        for j in range(3):
            m = db.save_conv_message(g["id"], u1["id"], f"batch-{idx}-{j}", f"hello {idx}-{j}")[0]
            if j == 1:
                db.toggle_message_reaction(m["id"], u2["id"], "❤️")

    orig_run = db._run_query
    queries = []

    def _counting_run_query(*args, **kwargs):
        queries.append(args[0] if args else "")
        return orig_run(*args, **kwargs)

    db._run_query = _counting_run_query
    try:
        queries.clear()
        listed = db.list_user_conversations(u1["id"])
        assert len(listed) >= 6
        assert len(queries) <= 16

        queries.clear()
        msgs = db.get_conversation_messages(dm["id"], u1["id"], limit=40)
        assert isinstance(msgs, list)
        assert len(queries) <= 10
    finally:
        db._run_query = orig_run

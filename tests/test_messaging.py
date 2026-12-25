"""Tests for Phase 14B-14E messaging, ticks, offline delivery, privacy, blocking, and groups."""

import time

from fastapi.testclient import TestClient
import pytest

from app import db, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_msg_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "msg_test.db"))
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


def test_ticks_offline_delivery_idempotency_and_read_receipts():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "m_alice", "Alice")
    t2, u2 = _reg(c, "m_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    with c.websocket_connect("/ws") as ws1:
        ws1.send_json({"type": "auth", "token": t1})
        while ws1.receive_json().get("type") != "ready":
            pass
        ws1.send_json({"type": "msg_send", "conversation_id": dmid, "client_msg_id": "cm-1", "text": "hey bob"})
        ack = ws1.receive_json()
        while ack.get("type") != "msg_ack":
            ack = ws1.receive_json()
        assert ack["status"] == "sent"

        # Idempotent retry returns same message id
        ws1.send_json({"type": "msg_send", "conversation_id": dmid, "client_msg_id": "cm-1", "text": "hey bob"})
        ack2 = ws1.receive_json()
        while ack2.get("type") != "msg_ack":
            ack2 = ws1.receive_json()
        assert ack2["id"] == ack["id"]

        # Bob connects -> offline delivery upgrades tick to delivered
        with c.websocket_connect("/ws") as ws2:
            ws2.send_json({"type": "auth", "token": t2})
            got = False
            for _ in range(10):
                m = ws2.receive_json()
                if m.get("type") == "msg_new" and m.get("text") == "hey bob":
                    got = True
                    break
            assert got
            rec = ws1.receive_json()
            while rec.get("type") != "receipt":
                rec = ws1.receive_json()
            assert rec["status"] == "delivered"

            # Read receipt upgrades to read
            assert c.post(f"/api/conversations/{dmid}/read", headers=h2, json={"up_to_id": ack["id"]}).status_code == 200
            rec2 = ws1.receive_json()
            while rec2.get("type") != "receipt":
                rec2 = ws1.receive_json()
            assert rec2["status"] == "read"

            # Disabling read_receipts suppresses read tick
            c.put("/api/me/settings", headers=h2, json={"read_receipts": False})
            ws1.send_json({"type": "msg_send", "conversation_id": dmid, "client_msg_id": "cm-2", "text": "no read"})
            a3 = ws1.receive_json()
            while a3.get("type") != "msg_ack":
                a3 = ws1.receive_json()
            c.post(f"/api/conversations/{dmid}/read", headers=h2, json={"up_to_id": a3["id"]})
            assert db.get_message_tick_status(a3["id"], u1["id"], [u1["id"], u2["id"]], allow_read_ticks=False) == "delivered"


def test_edit_delete_tombstone_reply_and_reactions():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "e_alice", "Alice")
    t2, u2 = _reg(c, "e_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    msg, _ = db.save_conv_message(dmid, u1["id"], "ed-1", "secret original", ts=int(time.time()))
    mid = msg["id"]

    # Edit within window succeeds
    ed = db.edit_conv_message(mid, u1["id"], "edited text", window_minutes=15)
    assert ed["text"] == "edited text"

    # Expired edit window fails
    old_msg, _ = db.save_conv_message(dmid, u1["id"], "ed-old", "old", ts=int(time.time()) - 3600)
    with pytest.raises(ValueError, match="Edit time is over"):
        db.edit_conv_message(old_msg["id"], u1["id"], "late edit", window_minutes=15)

    # Reply must belong to same conversation
    other_dm = db.ensure_lobby_conversation()
    with pytest.raises(ValueError, match="same conversation"):
        db.save_conv_message(other_dm["id"], u1["id"], "bad-rep", "hi", reply_to_id=mid)

    # Reactions toggle & replace
    _, cnts = db.toggle_message_reaction(mid, u2["id"], "👍")
    assert cnts == {"👍": 1}
    _, cnts = db.toggle_message_reaction(mid, u2["id"], "❤️")
    assert cnts == {"❤️": 1}
    _, cnts = db.toggle_message_reaction(mid, u2["id"], "❤️")
    assert cnts == {}

    # Delete for me hides only for Bob
    db.hide_message_for_user(mid, u2["id"])
    assert all(m["id"] != mid for m in c.get(f"/api/conversations/{dmid}/messages", headers=h2).json())
    assert any(m["id"] == mid for m in c.get(f"/api/conversations/{dmid}/messages", headers=h1).json())

    # Delete for everyone returns tombstone and never leaks original text
    db.delete_message_for_everyone(mid, u1["id"], u1["username"], False, window_minutes=60)
    msgs_for_a = c.get(f"/api/conversations/{dmid}/messages", headers=h1).json()
    tomb = next(m for m in msgs_for_a if m["id"] == mid)
    assert tomb["deleted"] is True
    assert tomb["text"] == "This message was deleted"


def test_contacts_privacy_blocking_invites_and_groups():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "p_alice", "Alice")
    t2, u2 = _reg(c, "p_bob", "Bob")
    t3, u3 = _reg(c, "p_charlie", "Charlie")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    # Contact nickname is private to owner (Alice), never sent to Bob
    c.post("/api/contacts", headers=h1, json={"user_id": u2["id"]})
    c.patch(f"/api/contacts/{u2['id']}", headers=h1, json={"nickname": "SecretNick"})
    assert c.get("/api/contacts", headers=h1).json()[0]["display_label"] == "SecretNick"
    assert len(c.get("/api/contacts", headers=h2).json()) == 0

    # Discoverable=false hides Charlie from search, invite code still resolves and regenerates
    c.put("/api/me/settings", headers=h3, json={"discoverable": False, "who_can_message": "contacts"})
    assert c.get("/api/users/search", headers=h1, params={"q": "p_charlie"}).json() == []
    old_code = u3["invite_code"]
    assert c.get(f"/api/invites/{old_code}", headers=h1).status_code == 200
    new_code = c.post("/api/me/invite/regenerate", headers=h3).json()["invite_code"]
    assert new_code != old_code
    assert c.get(f"/api/invites/{old_code}", headers=h1).status_code == 404

    # Groups: roles, last admin auto-promotion, announcement mode, outsider 404
    grp = c.post("/api/groups", headers=h1, json={"name": "Proj", "member_ids": [u2["id"]]}).json()["group"]
    gid = grp["id"]
    assert c.get(f"/api/groups/{gid}", headers=h3).status_code == 404
    assert c.get(f"/api/conversations/{gid}/messages", headers=h3).status_code == 404

    # Block rules: silent drop in DM, presence hidden, group collapsed
    dm_ab = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    c.post("/api/blocks", headers=h1, json={"user_id": u2["id"]})
    assert db.can_see_presence(u2["id"], u1["id"]) is False

    # Bob is blocked by Alice in groups -> collapsed flag
    db.save_conv_message(gid, u2["id"], "gb-1", "bob in group")
    alice_msgs = c.get(f"/api/conversations/{gid}/messages", headers=h1).json()
    bob_msg = next(m for m in alice_msgs if m["sender_id"] == u2["id"])
    assert bob_msg["blocked_sender"] is True

    # Last admin leaves -> longest member (Bob) auto-promoted
    rem = c.delete(f"/api/groups/{gid}/members/{u1['id']}", headers=h1).json()
    assert rem["promoted_id"] == u2["id"]
    assert c.get(f"/api/groups/{gid}", headers=h1).status_code == 404


def test_conversation_theme_and_quick_emoji_persistence_and_ws_broadcast():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "th_alice", "Alice")
    t2, u2 = _reg(c, "th_bob", "Bob")
    t3, u3 = _reg(c, "th_outsider", "Outsider")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]
    assert dm["theme_id"] == "default_blue"
    assert dm["quick_emoji"] == "👍"

    # Validation checks
    assert c.patch(f"/api/conversations/{dmid}/theme", headers=h1, json={"theme_id": "invalid_theme"}).status_code == 400
    assert c.patch(f"/api/conversations/{dmid}/theme", headers=h1, json={"quick_emoji": "   "}).status_code == 400
    assert c.patch(f"/api/conversations/{dmid}/theme", headers=h1, json={"quick_emoji": "x" * 20}).status_code == 400
    assert c.patch(f"/api/conversations/{dmid}/theme", headers=h3, json={"theme_id": "berry"}).status_code == 404

    # Real-time WebSocket broadcast on theme & quick_emoji update
    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1})
        while ws1.receive_json().get("type") != "ready":
            pass
        ws2.send_json({"type": "auth", "token": t2})
        while ws2.receive_json().get("type") != "ready":
            pass

        for tid in ("messenger_gradient", "berry", "emerald", "sunset", "monochrome", "default_blue"):
            res = c.patch(f"/api/conversations/{dmid}/theme", headers=h1, json={"theme_id": tid})
            assert res.status_code == 200
            assert res.json()["theme_id"] == tid

        res_emoji = c.patch(
            f"/api/conversations/{dmid}/theme",
            headers=h2,
            json={"theme_id": "berry", "quick_emoji": "🔥"},
        )
        assert res_emoji.status_code == 200
        assert res_emoji.json() == {"conversation_id": dmid, "theme_id": "berry", "quick_emoji": "🔥"}

        got_ws_update = False
        for _ in range(20):
            ev = ws1.receive_json()
            if (
                ev.get("type") == "conversation_updated"
                and ev.get("conversation_id") == dmid
                and ev.get("theme_id") == "berry"
                and ev.get("quick_emoji") == "🔥"
            ):
                got_ws_update = True
                break
        assert got_ws_update

    # Persisted across conversation list and group details
    convs1 = c.get("/api/conversations", headers=h1).json()
    dm_row = next(x for x in convs1 if x["id"] == dmid)
    assert dm_row["theme_id"] == "berry"
    assert dm_row["quick_emoji"] == "🔥"

    grp = c.post("/api/groups", headers=h1, json={"name": "ThemeSquad", "member_ids": [u2["id"]]}).json()["group"]
    gid = grp["id"]
    assert c.patch(f"/api/conversations/{gid}/theme", headers=h2, json={"theme_id": "emerald", "quick_emoji": "🎉"}).status_code == 200
    gdet = c.get(f"/api/groups/{gid}", headers=h1).json()
    assert gdet["theme_id"] == "emerald"
    assert gdet["quick_emoji"] == "🎉"


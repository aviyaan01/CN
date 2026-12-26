"""Step 6 tests: WebRTC 1:1 & group call signaling, targeted SDP/ICE relay,
media_state broadcast, disconnect/timeout cleanup, call log cards, and security checks.
"""

import time

from fastapi.testclient import TestClient
import pytest

from app import config, db, main as main_mod
from app.hub import hub


@pytest.fixture(autouse=True)
def _isolated_step6_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_step6.db"))
    monkeypatch.delenv("ICE_SERVERS_JSON", raising=False)
    monkeypatch.setattr(config, "ICE_SERVERS_JSON", "")
    monkeypatch.setattr(config, "CALL_RING_TIMEOUT_SECONDS", 45)
    with hub._lock:
        hub._active_calls.clear()
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
    yield
    with hub._lock:
        hub._active_calls.clear()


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


def test_rtc_config_defaults_and_custom_json(monkeypatch):
    c = TestClient(main_mod.app)
    t1, _u1 = _reg(c, "rtc_u1", "UserOne")
    h1 = {"Authorization": f"Bearer {t1}"}

    assert c.get("/v1/rtc/config").status_code == 401
    def_cfg = c.get("/v1/rtc/config", headers=h1)
    assert def_cfg.status_code == 200
    servers = def_cfg.json()["iceServers"]
    assert any("stun.l.google.com:19302" in str(s.get("urls", "")) for s in servers)

    monkeypatch.setenv(
        "ICE_SERVERS_JSON",
        '[{"urls":"turn:turn.example.com:3478","username":"u","credential":"p"}]',
    )
    custom = c.get("/v1/rtc/config", headers=h1).json()["iceServers"]
    assert custom[0]["urls"] == "turn:turn.example.com:3478"


def test_1v1_call_lifecycle_relay_media_state_and_security():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "c1_alice", "Alice")
    t2, u2 = _reg(c, "c1_bob", "Bob")
    t3, _u3 = _reg(c, "c1_eve", "Eve")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    dm = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()
    dmid = dm["id"]

    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2, c.websocket_connect("/ws") as ws3:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        ws3.send_json({"type": "auth", "token": t3, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")
        _recv_until(ws3, "ready")

        # 1. Invite
        ws1.send_json({"type": "call:invite", "conversation_id": dmid, "call_type": "video"})
        created = _recv_until(ws1, "call:created")
        call_id = created["call_id"]
        inv = _recv_until(ws2, "call:invite")
        assert inv["call_id"] == call_id and inv["call_type"] == "video"

        # 2. Accept
        ws2.send_json({"type": "call:accept", "call_id": call_id, "call_type": "video"})
        acc1 = _recv_until(ws1, "call:accepted")
        acc2 = _recv_until(ws2, "call:accepted")
        assert set(acc1["participants"]) == {u1["id"], u2["id"]}
        assert set(acc2["participants"]) == {u1["id"], u2["id"]}

        # 3. Non-participant Eve CANNOT inject SDP or ICE
        ws3.send_json({"type": "call:sdp", "call_id": call_id, "target_user_id": u1["id"], "sdp": {"type": "offer", "sdp": "v=0"}})
        assert _recv_until(ws3, "error")["type"] == "error"
        ws3.send_json({"type": "call:ice", "call_id": call_id, "target_user_id": u2["id"], "candidate": {"candidate": "c"}})
        assert _recv_until(ws3, "error")["type"] == "error"

        # 4. Targeted SDP & ICE relay
        ws1.send_json({"type": "call:sdp", "call_id": call_id, "target_user_id": u2["id"], "sdp": {"type": "offer", "sdp": "v=0-offer"}})
        sdp_ev = _recv_until(ws2, "call:sdp")
        assert sdp_ev["from_user_id"] == u1["id"] and sdp_ev["sdp"]["sdp"] == "v=0-offer"

        ws2.send_json({"type": "call:ice", "call_id": call_id, "target_user_id": u1["id"], "candidate": {"candidate": "cand1"}})
        ice_ev = _recv_until(ws1, "call:ice")
        assert ice_ev["from_user_id"] == u2["id"] and ice_ev["candidate"]["candidate"] == "cand1"

        # 5. Live media_state broadcast
        ws1.send_json({"type": "call:media_state", "call_id": call_id, "audio_muted": True, "video_enabled": False, "screen_sharing": True})
        ms_ev = _recv_until(ws2, "call:media_state")
        assert ms_ev["audio_muted"] is True and ms_ev["video_enabled"] is False and ms_ev["screen_sharing"] is True

        # 6. End call -> finalized 'ended' + kind='call' message + GET /v1/calls
        ws1.send_json({"type": "call:end", "call_id": call_id})
        end1 = _recv_until(ws1, "call:ended")
        end2 = _recv_until(ws2, "call:ended")
        assert end1["status"] == "ended" and end2["status"] == "ended"
        log_msg = _recv_until(ws2, "message:new")
        assert log_msg["kind"] == "call" and log_msg["metadata"]["call_id"] == call_id

        # Blocked user cannot place call
        c.post("/v1/relationships", headers=h2, json={"target_user_id": u1["id"], "action": "block"})
        ws1.send_json({"type": "call:invite", "conversation_id": dmid, "call_type": "audio"})
        assert "blocked" in _recv_until(ws1, "error")["text"].lower()

    calls_alice = c.get("/v1/calls", headers=h1).json()
    assert calls_alice[0]["call_id"] == call_id and calls_alice[0]["direction"] == "outgoing" and calls_alice[0]["status"] == "ended"
    calls_bob = c.get("/v1/calls", headers=h2).json()
    assert calls_bob[0]["call_id"] == call_id and calls_bob[0]["direction"] == "incoming"


def test_call_reject_disconnect_timeout_and_group_partial_leave(monkeypatch):
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "g6_alice", "Alice")
    t2, u2 = _reg(c, "g6_bob", "Bob")
    t3, u3 = _reg(c, "g6_carol", "Carol")
    h1 = {"Authorization": f"Bearer {t1}"}

    dm = c.post("/v1/conversations", headers=h1, json={"type": "direct", "user_id": u2["id"]}).json()
    dmid = dm["id"]
    grp = c.post("/v1/conversations", headers=h1, json={"type": "group", "title": "Standup", "member_ids": [u2["id"], u3["id"]]}).json()["group"]
    gid = grp["id"]

    # 1. 1:1 reject -> 'declined'
    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")

        ws1.send_json({"type": "call:invite", "conversation_id": dmid, "call_type": "audio"})
        cid_rej = _recv_until(ws1, "call:created")["call_id"]
        _recv_until(ws2, "call:invite")
        ws2.send_json({"type": "call:reject", "call_id": cid_rej, "reason": "busy"})
        assert _recv_until(ws1, "call:ended")["status"] == "declined"
        assert db.get_call_record(cid_rej)["status"] == "declined"

    # 2. Caller disconnects while ringing -> auto-finalized as 'missed' + callee notified
    with c.websocket_connect("/ws") as ws2:
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws2, "ready")
        with c.websocket_connect("/ws") as ws1:
            ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
            _recv_until(ws1, "ready")
            ws1.send_json({"type": "call:invite", "conversation_id": dmid, "call_type": "audio"})
            cid_disc = _recv_until(ws1, "call:created")["call_id"]
            _recv_until(ws2, "call:invite")
        end_ev = _recv_until(ws2, "call:ended")
        assert end_ev["call_id"] == cid_disc and end_ev["status"] == "missed"
        assert db.get_call_record(cid_disc)["status"] == "missed"

    # 3. Ringing timeout reaper -> 'missed'
    monkeypatch.setattr(config, "CALL_RING_TIMEOUT_SECONDS", 1)
    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")
        ws1.send_json({"type": "call:invite", "conversation_id": dmid, "call_type": "audio"})
        cid_to = _recv_until(ws1, "call:created")["call_id"]
        with hub._lock:
            hub._active_calls[cid_to]["started_at"] = time.time() - 60
        hub._reap_ringing_calls()
        assert db.get_call_record(cid_to)["status"] == "missed"

    # 4. Group 3-way call: 2 accept -> 1 leaves (call stays ongoing) -> next leaves (finalizes 'ended')
    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2, c.websocket_connect("/ws") as ws3:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        ws3.send_json({"type": "auth", "token": t3, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")
        _recv_until(ws3, "ready")

        ws1.send_json({"type": "call:invite", "conversation_id": gid, "call_type": "video"})
        cid_grp = _recv_until(ws1, "call:created")["call_id"]
        _recv_until(ws2, "call:invite")
        _recv_until(ws3, "call:invite")

        ws2.send_json({"type": "call:accept", "call_id": cid_grp})
        ws3.send_json({"type": "call:accept", "call_id": cid_grp})
        _recv_until(ws1, "call:accepted")
        _recv_until(ws1, "call:accepted")

        # Bob leaves -> Alice & Carol remain, call stays ongoing!
        ws2.send_json({"type": "call:end", "call_id": cid_grp})
        left_ev = _recv_until(ws1, "call:participant_left")
        assert left_ev["user_id"] == u2["id"]
        assert set(left_ev["participants"]) == {u1["id"], u3["id"]}
        assert db.get_call_record(cid_grp)["status"] == "ongoing"

        # Carol leaves -> only Alice remains (<2), call finalizes as 'ended'!
        ws3.send_json({"type": "call:end", "call_id": cid_grp})
        end_grp = _recv_until(ws1, "call:ended")
        assert end_grp["call_id"] == cid_grp and end_grp["status"] == "ended"
        assert db.get_call_record(cid_grp)["status"] == "ended"

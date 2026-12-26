"""Step 5 tests: HD multi-photo metadata, shared albums, voice waveform, SSRF-safe link previews,
polls (single/multi + WS poll:updated), GIF fallback, stickers, and location messages.
"""

import base64
import hashlib
import socket
import time
import zlib

from fastapi.testclient import TestClient
import pytest

from app import config, db, filetransfer, linkpreview, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_step5_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_step5.db"))
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "GIPHY_API_KEY", "")
    monkeypatch.setattr(config, "TENOR_API_KEY", "")
    linkpreview._mem_cache.clear()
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


def _upload_ws(ws, conv_id: int, name: str, data: bytes, **extra) -> dict:
    sha = hashlib.sha256(data).hexdigest()
    ws.send_json(
        {
            "type": "file_start",
            "conversation_id": conv_id,
            "name": name,
            "size": len(data),
            "chunk_size": 1024,
            "client_msg_id": f"s5-{name}-{time.time_ns()}",
            **extra,
        }
    )
    _recv_until(ws, "file_ack")
    b64 = base64.b64encode(data).decode("ascii")
    crc = zlib.crc32(data) & 0xFFFFFFFF
    ws.send_json({"type": "file_chunk", "seq": 0, "data": b64, "crc": crc})
    assert _recv_until(ws, "file_ack")["ok"] is True
    ws.send_json({"type": "file_end", "sha256": sha})
    return _recv_until(ws, "msg_ack")


def test_hd_multi_photo_albums_and_voice_waveform():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "rm_alice", "Alice")
    t2, u2 = _reg(c, "rm_bob", "Bob")
    t3, _u3 = _reg(c, "rm_eve", "Eve")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    grp = c.post("/v1/conversations", headers=h1, json={"type": "group", "title": "Trip", "member_ids": [u2["id"]]}).json()["group"]
    gid = grp["id"]

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"PNGDATA123456789" * 4
    ogg_bytes = b"OggS\x00\x02" + b"AUDIO_FRAME_BYTES" * 4

    with c.websocket_connect("/ws") as ws1:
        ws1.send_json({"type": "auth", "token": t1})
        _recv_until(ws1, "ready")

        ack1 = _upload_ws(ws1, gid, "pic1.png", png_bytes, kind="image", is_hd=True, batch_id="batchA", batch_index=0, batch_total=2)
        ack2 = _upload_ws(ws1, gid, "pic2.png", png_bytes, kind="image", is_hd=True, batch_id="batchA", batch_index=1, batch_total=2)
        assert ack1["attachment"]["is_hd"] is True
        assert ack1["attachment"]["batch_id"] == "batchA"
        assert ack2["attachment"]["batch_index"] == 1

        # Voice message with duration_ms and waveform_json
        v_ack = _upload_ws(
            ws1,
            gid,
            "note.ogg",
            ogg_bytes,
            kind="audio",
            duration_ms=4200,
            waveform_json=[0.2, 0.55, 0.9, 0.35],
        )
        v_att = v_ack["attachment"]
        assert v_att["duration_ms"] == 4200
        assert v_att["waveform"] == [0.2, 0.55, 0.9, 0.35]

        # Verify message_attachments table persisted metadata
        ma = db._run_query("SELECT * FROM message_attachments WHERE file_id = ?", (v_att["file_id"],), fetch="one")
        assert ma is not None and ma["media_type"] == "audio" and int(ma["duration_ms"]) == 4200

        # Shared Albums CRUD
        fid1 = ack1["attachment"]["file_id"]
        fid2 = ack2["attachment"]["file_id"]
        cr = c.post(f"/v1/conversations/{gid}/albums", headers=h1, json={"album_name": "Cox's Bazar", "attachment_ids": [fid1, fid2]})
        assert cr.status_code == 200
        assert cr.json()["item_count"] == 2

        listed = c.get(f"/v1/conversations/{gid}/albums", headers=h2)
        assert listed.status_code == 200 and listed.json()[0]["album_name"] == "Cox's Bazar"

        # Outsider Eve cannot access or mutate album
        assert c.get(f"/v1/conversations/{gid}/albums", headers=h3).status_code == 404
        assert c.delete(f"/v1/conversations/{gid}/albums/Cox's%20Bazar/items/{fid1}", headers=h3).status_code == 404

        rm = c.delete(f"/v1/conversations/{gid}/albums/Cox's%20Bazar/items/{fid1}", headers=h2)
        assert rm.status_code == 200 and rm.json()["removed"] is True
        after = c.get(f"/v1/conversations/{gid}/albums", headers=h1).json()
        assert after[0]["item_count"] == 1

    # MAX_UPLOAD_MB configurable default 100 while preserving legacy 10 MB default
    lims = c.get("/api/limits").json()
    assert lims["max_upload_mb"] == 100
    assert lims["max_file_size_mb"] == 10


def test_link_preview_opengraph_and_strict_ssrf_blocking(monkeypatch):
    c = TestClient(main_mod.app)
    t1, _u1 = _reg(c, "lp_alice", "Alice")
    h1 = {"Authorization": f"Bearer {t1}"}

    # All dangerous/private/internal URLs must be blocked with HTTP 400
    blocked_urls = [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://172.16.0.5/secret",
        "http://192.168.1.1/router",
        "http://[::1]/loopback",
        "http://localhost:8000/health",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
    ]
    for bad in blocked_urls:
        r = c.post("/v1/links/preview", headers=h1, json={"url": bad})
        assert r.status_code == 400, f"Expected 400 for {bad}, got {r.status_code}: {r.text}"

    # DNS resolving to private IP must also be blocked (DNS rebinding defense)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))])
    assert c.post("/v1/links/preview", headers=h1, json={"url": "https://evil-rebind.example"}).status_code == 400

    # Mock public DNS + HTML OpenGraph response
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])

    class _FakeStreamResp:
        def __init__(self, status_code, headers, body: bytes):
            self.status_code = status_code
            self.headers = headers
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            yield self._body

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method, url):
            if "redir-ssrf.example" in url:
                return _FakeStreamResp(302, {"location": "http://169.254.169.254/latest/meta-data/"}, b"")
            html_doc = (
                '<html><head>'
                '<meta property="og:title" content="NetChat &amp; Friends &lt;script&gt;x&lt;/script&gt;" />'
                '<meta property="og:description" content="Fast encrypted messaging demo" />'
                '<meta property="og:image" content="/assets/card.png" />'
                '</head><body></body></html>'
            ).encode("utf-8")
            return _FakeStreamResp(200, {"content-type": "text/html; charset=utf-8"}, html_doc)

    monkeypatch.setattr(linkpreview.httpx, "Client", _FakeClient)

    # Redirect to metadata IP must be blocked
    assert c.post("/v1/links/preview", headers=h1, json={"url": "https://redir-ssrf.example/go"}).status_code == 400

    # Valid public OpenGraph preview
    ok_r = c.post("/v1/links/preview", headers=h1, json={"url": "https://example.org/post/1"})
    assert ok_r.status_code == 200
    d = ok_r.json()
    assert d["domain"] == "example.org"
    assert "NetChat & Friends" in d["title"]
    assert d["description"] == "Fast encrypted messaging demo"
    assert d["image_url"] == "https://example.org/assets/card.png"


def test_polls_gif_fallback_stickers_and_location():
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "ex_alice", "Alice")
    t2, u2 = _reg(c, "ex_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}

    grp = c.post("/v1/conversations", headers=h1, json={"type": "group", "title": "Express", "member_ids": [u2["id"]]}).json()["group"]
    gid = grp["id"]

    # 1. GIF search fallback (no API keys) + built-in SVG asset served safely
    gifs = c.get("/v1/gifs/search?q=party", headers=h1)
    assert gifs.status_code == 200
    gd = gifs.json()
    assert gd["source"] == "fallback" and len(gd["items"]) >= 1 and gd["note"]
    svg_r = c.get(gd["items"][0]["url"])
    assert svg_r.status_code == 200 and "image/svg+xml" in svg_r.headers["content-type"]

    with c.websocket_connect("/ws") as ws1, c.websocket_connect("/ws") as ws2:
        ws1.send_json({"type": "auth", "token": t1, "protocol": "v2"})
        ws2.send_json({"type": "auth", "token": t2, "protocol": "v2"})
        _recv_until(ws1, "ready")
        _recv_until(ws2, "ready")

        # 2. Sticker message
        ws1.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": "stk-1",
            "kind": "sticker",
            "metadata": {"sticker_id": "cat-hi", "pack": "Cute Cats", "label": "Meow Hi"},
        })
        assert _recv_until(ws1, "message:ack")["status"] in {"sent", "delivered"}
        stk_new = _recv_until(ws2, "message:new")
        assert stk_new["kind"] == "sticker" and stk_new["metadata"]["sticker_id"] == "cat-hi"

        # 3. GIF rejects javascript: URL
        ws1.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": "gif-bad",
            "kind": "gif",
            "metadata": {"url": "javascript:alert(1)", "title": "bad"},
        })
        assert _recv_until(ws1, "error")["type"] == "error"

        # 4. Valid GIF + Location + invalid coordinates check
        ws1.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": "gif-ok",
            "kind": "gif",
            "metadata": {"gif_id": "fb-party", "url": "/api/gifs/builtin/fb-party.svg", "title": "Party"},
        })
        assert _recv_until(ws2, "message:new")["kind"] == "gif"

        ws1.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": "loc-bad",
            "kind": "location",
            "metadata": {"lat": 120.0, "lng": 90.0, "label": "Mars"},
        })
        assert _recv_until(ws1, "error")["type"] == "error"

        ws1.send_json({
            "type": "message:send",
            "conversation_id": gid,
            "client_msg_id": "loc-ok",
            "kind": "location",
            "metadata": {"lat": 23.8103, "lng": 90.4125, "label": "Dhaka"},
        })
        loc_new = _recv_until(ws2, "message:new")
        assert loc_new["kind"] == "location" and loc_new["metadata"]["label"] == "Dhaka"

        # 5. Single-choice poll + real-time poll:updated without leaking my_option_ids
        p_res = c.post(
            f"/v1/conversations/{gid}/polls",
            headers=h1,
            json={"question": "Lunch?", "options": ["Biryani", "Pizza"], "allow_multiple": False},
        )
        assert p_res.status_code == 200
        poll = p_res.json()["poll"]
        pid = poll["id"]
        o1, o2 = poll["options"][0]["id"], poll["options"][1]["id"]

        # Reject 2 choices on single-choice poll
        assert c.post(f"/v1/polls/{pid}/vote", headers=h1, json={"option_ids": [o1, o2]}).status_code == 400

        v1 = c.post(f"/v1/polls/{pid}/vote", headers=h1, json={"option_ids": [o1]})
        assert v1.status_code == 200 and v1.json()["poll"]["options"][0]["vote_count"] == 1
        ev1 = _recv_until(ws1, "poll:updated")
        ev2 = _recv_until(ws2, "poll:updated")
        assert ev1["poll"]["my_option_ids"] == [o1]
        assert ev2["poll"]["my_option_ids"] == []

        # Re-vote option 2
        v1b = c.post(f"/v1/polls/{pid}/vote", headers=h1, json={"option_ids": [o2]}).json()["poll"]
        assert v1b["options"][0]["vote_count"] == 0 and v1b["options"][1]["vote_count"] == 1

        # 6. Multi-choice poll
        mp = c.post(
            f"/v1/conversations/{gid}/polls",
            headers=h2,
            json={"question": "Days?", "options": ["Sat", "Sun", "Mon"], "allow_multiple": True},
        ).json()["poll"]
        m_opts = [o["id"] for o in mp["options"]]
        mv = c.post(f"/v1/polls/{mp['id']}/vote", headers=h1, json={"option_ids": [m_opts[0], m_opts[2]]})
        assert mv.status_code == 200
        assert mv.json()["poll"]["total_voters"] == 1
        assert mv.json()["poll"]["total_votes"] == 2
        assert set(mv.json()["poll"]["my_option_ids"]) == {m_opts[0], m_opts[2]}

    # Messages endpoint returns hydrated poll + sticker + location metadata
    hist = c.get(f"/v1/conversations/{gid}/messages", headers=h2).json()
    assert any(m["kind"] == "poll" and m["poll"] and m["poll"]["total_votes"] == 2 for m in hist)
    assert any(m["kind"] == "sticker" and m["metadata"]["sticker_id"] == "cat-hi" for m in hist)
    assert any(m["kind"] == "location" and m["metadata"]["label"] == "Dhaka" for m in hist)

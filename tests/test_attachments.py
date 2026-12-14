"""Attachment security, MIME sniffing, Range 206, signed URL, and cleanup tests (Phase A)."""

import base64
import hashlib
import os
import time
import zlib

from fastapi.testclient import TestClient
import pytest

from app import db, filetransfer, main as main_mod


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_att.db"))
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path / "uploads")
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()
        main_mod._user_login_failures.clear()
        main_mod._user_login_locks.clear()
    yield


def _reg(client: TestClient, username: str, display: str) -> tuple[str, dict]:
    r = client.post(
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


def _upload_via_ws(ws, conv_id: int, name: str, data: bytes, kind: str = "file", bad_crc_first: bool = False):
    sha = hashlib.sha256(data).hexdigest()
    ws.send_json(
        {
            "type": "file_start",
            "conversation_id": conv_id,
            "name": name,
            "size": len(data),
            "chunk_size": 1024,
            "kind": kind,
            "client_msg_id": f"cm-{name}-{time.time_ns()}",
        }
    )
    ack = ws.receive_json()
    while ack.get("type") not in {"file_ack", "error"}:
        ack = ws.receive_json()
    if ack["type"] == "error":
        return ack

    chunks = [data[i : i + 1024] for i in range(0, len(data), 1024)] or [b""]
    for seq, ch in enumerate(chunks):
        b64 = base64.b64encode(ch).decode("ascii")
        real_crc = zlib.crc32(ch) & 0xFFFFFFFF
        if bad_crc_first and seq == 0:
            ws.send_json({"type": "file_chunk", "seq": seq, "data": b64, "crc": real_crc ^ 0xFFFFFFFF})
            bad_ack = ws.receive_json()
            assert bad_ack["type"] == "file_ack" and bad_ack["seq"] == 0 and bad_ack["ok"] is False
        ws.send_json({"type": "file_chunk", "seq": seq, "data": b64, "crc": real_crc})
        c_ack = ws.receive_json()
        assert c_ack["type"] == "file_ack" and c_ack["seq"] == seq and c_ack["ok"] is True

    ws.send_json({"type": "file_end", "sha256": sha})
    # Wait for msg_ack (skipping msg_new)
    while True:
        ev = ws.receive_json()
        if ev.get("type") in {"msg_ack", "error"}:
            return ev


def test_attachment_membership_range_signed_url_and_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path)
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "att_alice", "Alice")
    t2, u2 = _reg(c, "att_bob", "Bob")
    t3, _u3 = _reg(c, "att_eve", "Eve")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    h3 = {"Authorization": f"Bearer {t3}"}

    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    # Valid PNG magic bytes + payload
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"0123456789ABCDEF" * 4

    with c.websocket_connect("/ws") as ws1:
        _ws_auth(ws1, t1)
        # Upload with bad CRC on chunk 0 (rejected & retried) + path traversal name sanitized
        res = _upload_via_ws(ws1, dmid, "../../pic\x00.png", png_bytes, kind="image", bad_crc_first=True)
        assert res["type"] == "msg_ack"
        att = res["attachment"]
        fid = att["file_id"]
        msg_id = res["id"]
        assert att["name"] == "pic.png"
        assert att["mime"] == "image/png"
        assert att["kind"] == "image"

        # Outsider Eve gets 404 on start, download, signed URL, and media list
        with c.websocket_connect("/ws") as ws3:
            _ws_auth(ws3, t3)
            ws3.send_json(
                {
                    "type": "file_start",
                    "conversation_id": dmid,
                    "name": "hack.txt",
                    "size": 5,
                    "chunk_size": 1024,
                }
            )
            err = ws3.receive_json()
            assert err["type"] == "error"

        assert c.get(f"/api/files/{fid}", headers=h3).status_code == 404
        assert c.post(f"/api/files/{fid}/url", headers=h3).status_code == 404
        assert c.get(f"/api/conversations/{dmid}/media", headers=h3).status_code == 404

        # Member Bob can download inline with nosniff
        r_full = c.get(f"/api/files/{fid}", headers=h2)
        assert r_full.status_code == 200
        assert r_full.content == png_bytes
        assert r_full.headers["x-content-type-options"] == "nosniff"
        assert "inline" in r_full.headers["content-disposition"]

        # Range request -> 206 Partial Content with exact bytes
        r_range = c.get(f"/api/files/{fid}", headers={**h2, "Range": "bytes=4-15"})
        assert r_range.status_code == 206
        assert r_range.content == png_bytes[4:16]
        assert r_range.headers["content-range"] == f"bytes 4-15/{len(png_bytes)}"

        # Signed URL works, and expired signed URL fails with 401
        su = c.post(f"/api/files/{fid}/url", headers=h2).json()
        r_signed = c.get(su["url"])
        assert r_signed.status_code == 200 and r_signed.content == png_bytes

        expired_tok, _ = filetransfer.create_signed_file_token(fid, u2["id"], ttl_seconds=1)
        future_ts = time.time() + 120
        monkeypatch.setattr(filetransfer.time, "time", lambda: future_ts)
        assert c.get(f"/api/files/{fid}?t={expired_tok}").status_code == 401
        monkeypatch.setattr(filetransfer.time, "time", time.time)

        # Media drawer endpoint lists the image
        media_items = c.get(f"/api/conversations/{dmid}/media?kind=media", headers=h2).json()
        assert any(it["attachment"]["file_id"] == fid for it in media_items)

        # Delete for everyone marks file deleted, removes from disk, and returns 404
        ws1.send_json({"type": "msg_delete", "id": msg_id, "scope": "all"})
        while ws1.receive_json().get("type") != "msg_deleted":
            pass
        assert c.get(f"/api/files/{fid}", headers=h2).status_code == 404
        assert not any(tmp_path.glob(f"{fid}_*"))


def test_mime_sniffing_svg_never_inline_and_magic_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path)
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "mime_alice", "Alice")
    t2, u2 = _reg(c, "mime_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    with c.websocket_connect("/ws") as ws1:
        _ws_auth(ws1, t1)

        # 1. Fake PNG (wrong magic bytes) -> stored as application/octet-stream & attachment
        res1 = _upload_via_ws(ws1, dmid, "fake.png", b"NOT_A_PNG_AT_ALL", kind="image")
        assert res1["type"] == "msg_ack"
        fid1 = res1["attachment"]["file_id"]
        assert res1["attachment"]["mime"] == "application/octet-stream"
        assert res1["attachment"]["kind"] == "file"
        dl1 = c.get(f"/api/files/{fid1}", headers=h1)
        assert dl1.status_code == 200
        assert dl1.headers["content-type"].startswith("application/octet-stream")
        assert "attachment" in dl1.headers["content-disposition"]

        # 2. SVG -> NEVER inline, always octet-stream + attachment
        svg_data = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
        res2 = _upload_via_ws(ws1, dmid, "xss.svg", svg_data, kind="image")
        assert res2["type"] == "msg_ack"
        fid2 = res2["attachment"]["file_id"]
        assert res2["attachment"]["mime"] == "application/octet-stream"
        dl2 = c.get(f"/api/files/{fid2}", headers=h1)
        assert "attachment" in dl2.headers["content-disposition"]
        assert dl2.headers["x-content-type-options"] == "nosniff"


def test_blocked_dm_size_limit_wrong_sha_and_part_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path)
    c = TestClient(main_mod.app)
    t1, u1 = _reg(c, "blk_alice", "Alice")
    t2, u2 = _reg(c, "blk_bob", "Bob")
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    dm = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()
    dmid = dm["id"]

    with c.websocket_connect("/ws") as ws1:
        _ws_auth(ws1, t1)

        # Size limit (20 MB > default 10 MB) rejected on file_start
        ws1.send_json(
            {
                "type": "file_start",
                "conversation_id": dmid,
                "name": "huge.pdf",
                "size": 20 * 1024 * 1024,
                "chunk_size": 8192,
            }
        )
        err_sz = ws1.receive_json()
        assert err_sz["type"] == "error" and "size" in err_sz["text"].lower()

        # Wrong SHA-256 deletes .part file
        payload = b"%PDF-1.7 sample pdf content"
        ws1.send_json(
            {
                "type": "file_start",
                "conversation_id": dmid,
                "name": "doc.pdf",
                "size": len(payload),
                "chunk_size": 1024,
            }
        )
        assert ws1.receive_json()["ok"] is True
        ws1.send_json(
            {
                "type": "file_chunk",
                "seq": 0,
                "data": base64.b64encode(payload).decode("ascii"),
                "crc": zlib.crc32(payload) & 0xFFFFFFFF,
            }
        )
        assert ws1.receive_json()["ok"] is True
        ws1.send_json({"type": "file_end", "sha256": "0" * 64})
        err_sha = ws1.receive_json()
        assert err_sha["type"] == "error" and "sha-256" in err_sha["text"].lower()
        assert list(tmp_path.glob("*.part")) == []

        # Disconnect mid-upload cleans up .part file
        ws1.send_json(
            {
                "type": "file_start",
                "conversation_id": dmid,
                "name": "partial.txt",
                "size": 100,
                "chunk_size": 50,
            }
        )
        assert ws1.receive_json()["ok"] is True
        assert len(list(tmp_path.glob("*.part"))) == 1
    # After ws1 closes, .part file must be cleaned up
    assert list(tmp_path.glob("*.part")) == []

    # Blocked DM refuses file_start
    c.post("/api/blocks", headers=h2, json={"user_id": u1["id"]})
    with c.websocket_connect("/ws") as ws1:
        _ws_auth(ws1, t1)
        ws1.send_json(
            {
                "type": "file_start",
                "conversation_id": dmid,
                "name": "blocked.txt",
                "size": 10,
                "chunk_size": 1024,
            }
        )
        err_blk = ws1.receive_json()
        assert err_blk["type"] == "error"

    # Stale .part cleanup (> 1 hour old)
    old_part = tmp_path / "stale123.part"
    old_part.write_bytes(b"leftover")
    old_time = time.time() - 7200
    os.utime(old_part, (old_time, old_time))
    assert filetransfer.cleanup_stale_parts(3600) == 1
    assert not old_part.exists()

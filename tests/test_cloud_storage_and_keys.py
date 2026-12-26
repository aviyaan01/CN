"""Tests for Supabase Storage file persistence and non-ephemeral server RSA keys."""

import base64
import hashlib
import time
import zlib

from fastapi.testclient import TestClient

from app import config, crypto, db, filetransfer, main as main_mod
from app.hub import Client


def test_cloud_file_upload_redirect_and_delete_without_local_disk(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "ephemeral_uploads"
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "cloud_test.db"))
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", uploads_dir)
    monkeypatch.setattr(config, "SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_KEY", "service-role-secret")
    monkeypatch.setattr(config, "SUPABASE_STORAGE_BUCKET", "netchat-uploads")
    db.init_db()
    with main_mod._user_auth_lock:
        main_mod._register_hits.clear()

    stored_objects: dict[str, tuple[bytes, str]] = {}
    deleted_prefixes: list[str] = []

    class FakeResp:
        def __init__(self, status_code=200, json_data=None, text=""):
            self.status_code = status_code
            self._json = json_data
            self.text = text

        def json(self):
            return self._json

    def fake_post(url, *, content=None, json=None, headers=None, timeout=None):
        if "/storage/v1/object/sign/" in url:
            key = url.split("/storage/v1/object/sign/netchat-uploads/", 1)[1]
            return FakeResp(200, {"signedURL": f"/object/sign/netchat-uploads/{key}?token=sig123"})
        if "/storage/v1/object/netchat-uploads/" in url:
            key = url.split("/storage/v1/object/netchat-uploads/", 1)[1]
            stored_objects[key] = (content, headers["Content-Type"])
            return FakeResp(200, {"Key": f"netchat-uploads/{key}"})
        raise AssertionError(f"Unexpected POST {url}")

    def fake_request(method, url, *, json=None, headers=None, timeout=None):
        assert method == "DELETE"
        deleted_prefixes.extend(json["prefixes"])
        for p in json["prefixes"]:
            stored_objects.pop(p, None)
        return FakeResp(200, [])

    monkeypatch.setattr(filetransfer.httpx, "post", fake_post)
    monkeypatch.setattr(filetransfer.httpx, "request", fake_request)

    c = TestClient(main_mod.app)
    r1 = c.post(
        "/api/auth/register",
        json={"username": "cloud_alice", "full_name": "Alice", "password": "Password123!"},
    )
    r2 = c.post(
        "/api/auth/register",
        json={"username": "cloud_bob", "full_name": "Bob", "password": "Password123!"},
    )
    t1, u1 = r1.json()["token"], r1.json()["user"]
    t2, u2 = r2.json()["token"], r2.json()["user"]
    h1 = {"Authorization": f"Bearer {t1}"}
    h2 = {"Authorization": f"Bearer {t2}"}
    dmid = c.post("/api/conversations/dm", headers=h1, json={"user_id": u2["id"]}).json()["id"]

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"CLOUDDATA" * 4
    sha = hashlib.sha256(png_bytes).hexdigest()

    with c.websocket_connect("/ws") as ws1:
        ws1.send_json({"type": "auth", "token": t1})
        while ws1.receive_json().get("type") != "ready":
            pass
        ws1.send_json(
            {
                "type": "file_start",
                "conversation_id": dmid,
                "name": "photo.png",
                "size": len(png_bytes),
                "chunk_size": 1024,
                "kind": "image",
                "client_msg_id": f"cm-cloud-{time.time_ns()}",
            }
        )
        assert ws1.receive_json()["ok"] is True
        ws1.send_json(
            {
                "type": "file_chunk",
                "seq": 0,
                "data": base64.b64encode(png_bytes).decode("ascii"),
                "crc": zlib.crc32(png_bytes) & 0xFFFFFFFF,
            }
        )
        assert ws1.receive_json()["ok"] is True
        ws1.send_json({"type": "file_end", "sha256": sha})
        while True:
            ev = ws1.receive_json()
            if ev.get("type") == "msg_ack":
                break

        fid = ev["attachment"]["file_id"]
        msg_id = ev["id"]

        # Zero files written to local ephemeral uploads_dir
        assert not uploads_dir.exists()
        rec = db.get_file_record(fid)
        assert rec is not None and rec["path"].startswith("supabase://netchat-uploads/")
        assert len(stored_objects) == 1

        # Inline download redirects to Supabase signed URL (without &download=)
        dl_inline = c.get(f"/api/files/{fid}", headers=h2, follow_redirects=False)
        assert dl_inline.status_code == 307
        assert dl_inline.headers["location"].startswith(
            "https://proj.supabase.co/storage/v1/object/sign/netchat-uploads/"
        )
        assert "download=" not in dl_inline.headers["location"]

        # Forced attachment (?download=1) appends download=filename
        dl_att = c.get(f"/api/files/{fid}?download=1", headers=h2, follow_redirects=False)
        assert dl_att.status_code == 307
        assert "download=photo.png" in dl_att.headers["location"]

        # Legacy /files/{fid} requires auth + RLS membership, then redirects as attachment
        assert c.get(f"/files/{fid}", follow_redirects=False).status_code == 401
        dl_legacy = c.get(f"/files/{fid}", headers=h2, follow_redirects=False)
        assert dl_legacy.status_code == 307
        assert "download=photo.png" in dl_legacy.headers["location"]

        # Delete message triggers cloud object deletion
        ws1.send_json({"type": "msg_delete", "id": msg_id, "scope": "all"})
        while ws1.receive_json().get("type") != "msg_deleted":
            pass
        assert len(deleted_prefixes) == 1
        assert stored_objects == {}


def test_cloud_transfer_cleanup_on_cancel(monkeypatch):
    monkeypatch.setattr(config, "SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(config, "SUPABASE_KEY", "service-role-secret")
    fm = filetransfer.FileTransferManager()
    inbox: list[dict] = []
    cli = Client(nickname="cuser", kind="tcp", addr="127.0.0.1:1234", send=inbox.append)
    fm.start(cli, "notes.txt", 10, 1024)
    fm.cancel(cli)
    assert inbox[-1]["cancelled"] is True


def test_server_rsa_key_from_env_and_external_db_without_disk(tmp_path, monkeypatch):
    keys_dir = tmp_path / "ephemeral_keys"
    monkeypatch.setattr(crypto, "KEYS_DIR", keys_dir)
    monkeypatch.setattr(crypto, "PRIVATE_KEY_PATH", keys_dir / "server_private.pem")

    # 1. Stored in external DB (Turso file: DB) without writing keys_dir
    turso_file = tmp_path / "keys_turso.db"
    monkeypatch.setattr(db, "TURSO_DATABASE_URL", "file:" + str(turso_file).replace("\\", "/"))
    monkeypatch.setattr(db, "TURSO_AUTH_TOKEN", "")
    monkeypatch.setattr(config, "SERVER_RSA_PRIVATE_KEY", "")
    try:
        db.init_db()
        priv1, pub1 = crypto.load_or_create_server_key()
        assert not keys_dir.exists()
        assert db.get_server_secret("server_rsa_private_pem") is not None

        # Clear in-memory cache and verify reload gets identical key from DB
        monkeypatch.setattr(crypto, "_cached_private_key", None)
        monkeypatch.setattr(crypto, "_cached_public_pem", None)
        priv2, pub2 = crypto.load_or_create_server_key()
        assert pub1 == pub2
        assert not keys_dir.exists()
        assert priv1.key_size == priv2.key_size == 2048

        # 2. Explicit env var (base64 PEM) overrides without touching disk
        _, pem_bytes = crypto._generate_rsa_keypair_pem()
        b64_pem = base64.b64encode(pem_bytes).decode("ascii")
        monkeypatch.setattr(config, "SERVER_RSA_PRIVATE_KEY", b64_pem)
        _, pub_env = crypto.load_or_create_server_key()
        assert pub_env != pub1
        assert not keys_dir.exists()

        aes = b"0123456789ABCDEF" * 2
        assert crypto.rsa_decrypt_key(crypto.rsa_encrypt_key(pub_env, aes)) == aes
    finally:
        db._reset_turso_client()

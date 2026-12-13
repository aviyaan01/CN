"""Unit tests for app.filetransfer.FileTransferManager."""

import base64
import hashlib
import zlib

from app import filetransfer
from app.filetransfer import FileTransferManager, sanitize_filename
from app.hub import Client


def _make_fake(nick: str):
    inbox = []
    client = Client(nickname=nick, kind="tcp", addr="127.0.0.1:8888", send=inbox.append)
    return client, inbox


def test_sanitize_filename_blocks_path_traversal():
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("..\\..\\secret?.txt") == "secret_.txt"
    assert sanitize_filename("...") == "file.bin"


def test_assemble_file_from_chunks_and_bad_crc(tmp_path, monkeypatch):
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path)
    fm = FileTransferManager()
    c, inbox = _make_fake("Uploader")

    payload = b"Hello NetChat file transfer! " * 20
    sha = hashlib.sha256(payload).hexdigest()
    chunks = [payload[:200], payload[200:]]

    fm.start(c, "../hello.txt", len(payload), 200)
    assert inbox[-1]["type"] == "file_ack" and inbox[-1]["ok"] is True

    # Bad CRC on chunk 0 -> rejected (ok: False)
    b64_0 = base64.b64encode(chunks[0]).decode("ascii")
    fm.chunk(c, 0, b64_0, 0xDEADBEEF)
    assert inbox[-1]["type"] == "file_ack" and inbox[-1]["seq"] == 0 and inbox[-1]["ok"] is False

    # Valid CRC on chunk 0 and chunk 1 -> accepted
    fm.chunk(c, 0, b64_0, zlib.crc32(chunks[0]) & 0xFFFFFFFF)
    assert inbox[-1]["seq"] == 0 and inbox[-1]["ok"] is True

    b64_1 = base64.b64encode(chunks[1]).decode("ascii")
    fm.chunk(c, 1, b64_1, zlib.crc32(chunks[1]) & 0xFFFFFFFF)
    assert inbox[-1]["seq"] == 1 and inbox[-1]["ok"] is True

    result = fm.end(c, sha)
    assert result is not None
    file_id, safe_name, size = result
    assert safe_name == "hello.txt" and size == len(payload)
    resolved = fm.resolve_file(file_id)
    assert resolved is not None and resolved[0].read_bytes() == payload


def test_wrong_sha256_rejected_and_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setattr(filetransfer, "UPLOADS_DIR", tmp_path)
    fm = FileTransferManager()
    c, inbox = _make_fake("BadSha")

    data = b"abc123"
    fm.start(c, "bad.bin", len(data), 1024)
    fm.chunk(c, 0, base64.b64encode(data).decode("ascii"), zlib.crc32(data) & 0xFFFFFFFF)
    res = fm.end(c, "0" * 64)
    assert res is None
    assert inbox[-1]["type"] == "error" and "SHA-256" in inbox[-1]["text"]
    assert list(tmp_path.glob("*.part")) == []

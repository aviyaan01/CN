"""Server-side chunked file transfer receiver for NetChat (Phase 6B-3).

Handles file_start, file_chunk (with CRC32 + ACK/retry), file_end (with
whole-file SHA-256 verification), path sanitization inside uploads/, and
cleanup if a client disconnects mid-transfer.
"""

import base64
import hashlib
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid
import zlib

from app import db
from app.config import MAX_FILE_SIZE_MB
from app.events import log_app
from app.ratelimit import TokenBucket

UPLOADS_DIR = Path(__file__).resolve().parent.parent / "uploads"
MAX_FILE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_filename(name: str) -> str:
    """Strip directory components and unsafe characters from an uploaded filename."""
    base = os.path.basename(name or "").strip()
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "file.bin"
    return cleaned[:100]


class FileTransferManager:
    """Manages active chunked uploads and completed file lookups."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Active transfers keyed by id(client)
        self._active: dict[int, dict[str, Any]] = {}
        # Completed files keyed by transfer_id -> (Path, safe_name)
        self._completed: dict[str, tuple[Path, str]] = {}

    def start(self, client: Any, name: str, size: Any, chunk_size: Any) -> None:
        """Validate metadata and open a temporary .part file in uploads/."""
        max_mb = int(db.get_setting("max_file_size_mb"))
        max_bytes = max_mb * 1024 * 1024
        if not isinstance(size, int) or size < 0 or size > max_bytes:
            client.send(
                {
                    "type": "error",
                    "text": f"Invalid file size (max {max_mb} MB).",
                }
            )
            return

        if not isinstance(chunk_size, int) or chunk_size <= 0 or chunk_size > 65536:
            client.send({"type": "error", "text": "Invalid chunk_size."})
            return

        safe_name = sanitize_filename(str(name))
        transfer_id = uuid.uuid4().hex[:12]
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        part_path = UPLOADS_DIR / f"{transfer_id}.part"

        # Abort any previous incomplete transfer from this client
        self.cleanup_client(client)

        fh = open(part_path, "wb")
        with self._lock:
            self._active[id(client)] = {
                "id": transfer_id,
                "name": safe_name,
                "expected_size": size,
                "part_path": part_path,
                "fh": fh,
                "expected_seq": 0,
                "bytes_received": 0,
                "chunks_ok": 0,
                "retries": 0,
                # Flow control by bytes/sec (2 MB/s, 4 MB burst)
                "byte_bucket": TokenBucket(rate=2 * 1024 * 1024, capacity=4 * 1024 * 1024),
            }

        client.send({"type": "file_ack", "seq": -1, "ok": True, "id": transfer_id})

    def chunk(self, client: Any, seq: Any, data_b64: Any, crc: Any) -> None:
        """Verify chunk CRC32 and sequence number, write bytes, and send file_ack."""
        with self._lock:
            state = self._active.get(id(client))

        if state is None:
            client.send({"type": "error", "text": "No active file transfer."})
            return

        if not isinstance(seq, int):
            client.send({"type": "file_ack", "seq": -1, "ok": False})
            return

        # Handle duplicate resend of the immediately preceding chunk
        if seq == state["expected_seq"] - 1:
            state["retries"] += 1
            client.send({"type": "file_ack", "seq": seq, "ok": True})
            return

        if seq != state["expected_seq"]:
            client.send({"type": "file_ack", "seq": seq, "ok": False})
            return

        try:
            raw_bytes = base64.b64decode(str(data_b64), validate=True)
        except Exception:
            state["retries"] += 1
            client.send({"type": "file_ack", "seq": seq, "ok": False})
            return

        actual_crc = zlib.crc32(raw_bytes) & 0xFFFFFFFF
        if not isinstance(crc, int) or actual_crc != crc:
            state["retries"] += 1
            log_app(
                "WARNING",
                f"File chunk CRC mismatch from {client.nickname} (file={state['name']}, seq={seq})",
            )
            client.send({"type": "file_ack", "seq": seq, "ok": False})
            return

        if state["bytes_received"] + len(raw_bytes) > MAX_FILE_BYTES:
            self.cleanup_client(client)
            client.send({"type": "error", "text": "File exceeds maximum allowed size."})
            return

        # Flow-control by bytes per second
        bucket: TokenBucket = state["byte_bucket"]
        with bucket._lock:
            now = time.monotonic()
            bucket.tokens = min(
                bucket.capacity,
                bucket.tokens + (now - bucket.last_refill) * bucket.rate,
            )
            bucket.last_refill = now
            bucket.tokens -= len(raw_bytes)
            deficit = -bucket.tokens if bucket.tokens < 0 else 0.0
        if deficit > 0:
            time.sleep(min(0.5, deficit / bucket.rate))

        state["fh"].write(raw_bytes)
        state["fh"].flush()
        state["bytes_received"] += len(raw_bytes)
        state["expected_seq"] += 1
        state["chunks_ok"] += 1

        client.send({"type": "file_ack", "seq": seq, "ok": True})

    def end(self, client: Any, sha256_hex: Any) -> tuple[str, str, int] | None:
        """Verify whole-file SHA-256, finalize in uploads/, and return metadata."""
        with self._lock:
            state = self._active.pop(id(client), None)

        if state is None:
            client.send({"type": "error", "text": "No active file transfer to finish."})
            return None

        state["fh"].close()
        part_path: Path = state["part_path"]
        transfer_id: str = state["id"]
        safe_name: str = state["name"]
        bytes_received: int = state["bytes_received"]
        chunks_ok: int = state["chunks_ok"]
        retries: int = state["retries"]

        hasher = hashlib.sha256()
        with open(part_path, "rb") as rf:
            while block := rf.read(65536):
                hasher.update(block)
        computed_sha = hasher.hexdigest().lower()

        expected_sha = str(sha256_hex or "").strip().lower()
        if expected_sha and expected_sha != computed_sha:
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            log_app(
                "WARNING",
                f"File {safe_name} ({bytes_received}B, chunks={chunks_ok}, retries={retries}) failed SHA-256",
            )
            client.send({"type": "error", "text": "File SHA-256 verification failed."})
            return None

        final_path = UPLOADS_DIR / f"{transfer_id}_{safe_name}"
        os.replace(part_path, final_path)
        with self._lock:
            self._completed[transfer_id] = (final_path, safe_name)
        try:
            db.record_file(
                transfer_id,
                safe_name,
                bytes_received,
                getattr(client, "nickname", ""),
                getattr(client, "room", "general"),
                str(final_path),
            )
        except Exception:
            pass

        log_app(
            "INFO",
            f"File {safe_name} ({bytes_received}B, chunks={chunks_ok}, retries={retries}, ok) from {client.nickname}",
        )
        return transfer_id, safe_name, bytes_received

    def cleanup_client(self, client: Any) -> None:
        """Remove and delete any incomplete .part file if the client disconnects."""
        with self._lock:
            state = self._active.pop(id(client), None)
        if state is None:
            return
        try:
            state["fh"].close()
        except OSError:
            pass
        try:
            state["part_path"].unlink(missing_ok=True)
        except OSError:
            pass
        log_app(
            "WARNING",
            f"Cleaned up incomplete file transfer {state['name']} from {client.nickname}",
        )

    def resolve_file(self, file_id: str) -> tuple[Path, str] | None:
        """Return (resolved_path, original_name) for a completed transfer_id."""
        if not file_id.isalnum():
            return None
        with self._lock:
            entry = self._completed.get(file_id)
        if entry is None:
            return None
        path, name = entry
        resolved = path.resolve()
        uploads_root = UPLOADS_DIR.resolve()
        if resolved.parent != uploads_root or not resolved.is_file():
            return None
        return resolved, name


file_manager = FileTransferManager()

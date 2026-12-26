"""Server-side chunked file transfer receiver for NetChat (Phase 6B-3 + Phase A).

Handles file_start (conversation-aware), file_chunk (CRC32 + ACK/retry + byte rate limit),
file_end (whole-file SHA-256 + magic-byte MIME sniffing), filename sanitization,
signed short-lived media URL tokens, and .part cleanup on cancel/disconnect/expiry.
"""

import base64
import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import quote
import zlib

import httpx

from app import config as _config
from app import db
from app.config import ADMIN_PASSWORD, FILE_URL_TTL_SECONDS, MAX_FILE_SIZE_MB
from app.events import log_app
from app.ratelimit import TokenBucket

UPLOADS_DIR = Path(__file__).resolve().parent.parent / "uploads"
CLOUD_URI_PREFIX = "supabase://"
MAX_FILE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_THUMB_BYTES = 15 * 1024
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ALLOWED_KINDS = frozenset({"file", "image", "video", "audio", "voice"})

# Safe media MIME types that may be served inline (NEVER SVG or HTML)
INLINE_SAFE_MIMES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "video/mp4",
        "video/webm",
        "audio/webm",
        "audio/ogg",
        "audio/mpeg",
        "audio/mp4",
        "audio/wav",
    }
)

# Extension allowlist paired with magic-number sniffing
_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".mp4",
        ".webm",
        ".weba",
        ".ogg",
        ".oga",
        ".mp3",
        ".m4a",
        ".wav",
        ".pdf",
        ".txt",
        ".zip",
        ".docx",
        ".xlsx",
        ".pptx",
    }
)

_SIGNING_KEY = hashlib.sha256(f"netchat-file-sign:{ADMIN_PASSWORD}".encode("utf-8")).digest()


def sanitize_filename(name: str) -> str:
    """Strip control chars, directory components, and unsafe chars from a filename."""
    cleaned_raw = "".join(ch for ch in str(name or "") if ord(ch) >= 32 and ord(ch) != 127)
    base = os.path.basename(cleaned_raw.replace("\\", "/")).strip()
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "file.bin"
    return cleaned[:100]


def detect_mime(filename: str, first_bytes: bytes, requested_kind: str = "file") -> str:
    """Detect a safe MIME type using extension allowlist + magic bytes.

    Never returns image/svg+xml or text/html. Any mismatch or unknown format
    falls back to application/octet-stream (always downloaded as attachment).
    """
    ext = Path(filename or "").suffix.lower()
    head = first_bytes[:64]
    head_l = head.lstrip().lower()

    # Explicitly block SVG / HTML from ever being treated as inline media or text
    if ext in {".svg", ".svgz", ".html", ".htm", ".xhtml", ".xml"}:
        return "application/octet-stream"
    if head_l.startswith((b"<svg", b"<?xml", b"<!doctype html", b"<html", b"<script")):
        return "application/octet-stream"

    if ext not in _ALLOWED_EXTENSIONS:
        return "application/octet-stream"

    # Images
    if ext == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if ext in {".jpg", ".jpeg"} and head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if ext == ".gif" and (head.startswith(b"GIF87a") or head.startswith(b"GIF89a")):
        return "image/gif"
    if ext == ".webp" and len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"

    # Video / Audio
    if ext == ".mp4" and len(head) >= 8 and head[4:8] == b"ftyp":
        return "video/mp4"
    if ext == ".m4a" and len(head) >= 8 and head[4:8] == b"ftyp":
        return "audio/mp4"
    if ext in {".webm", ".weba"} and head.startswith(b"\x1a\x45\xdf\xa3"):
        if ext == ".weba" or requested_kind in {"audio", "voice"}:
            return "audio/webm"
        return "video/webm"
    if ext in {".ogg", ".oga"} and head.startswith(b"OggS"):
        return "audio/ogg"
    if ext == ".mp3" and (
        head.startswith(b"ID3")
        or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    ):
        return "audio/mpeg"
    if ext == ".wav" and len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"

    # Documents & Archives
    if ext == ".pdf" and head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        if ext == ".zip":
            return "application/zip"
        if ext == ".docx":
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".xlsx":
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if ext == ".pptx":
            return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    if ext == ".txt":
        if b"\x00" not in head:
            try:
                head.decode("utf-8")
                return "text/plain"
            except UnicodeDecodeError:
                pass

    return "application/octet-stream"


def create_signed_file_token(
    file_id: str, user_id: int, ttl_seconds: int = FILE_URL_TTL_SECONDS
) -> tuple[str, int]:
    """Create an HMAC-signed short-lived download token bound to (file_id, user_id, exp)."""
    exp = int(time.time()) + max(1, int(ttl_seconds))
    payload = f"{file_id}:{user_id}:{exp}"
    sig = hmac.new(_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    token = f"{user_id}.{exp}.{sig}"
    return token, exp


def verify_signed_file_token(file_id: str, token: str) -> int | None:
    """Verify a signed file token and return user_id if valid and unexpired, else None."""
    try:
        parts = str(token or "").split(".")
        if len(parts) != 3:
            return None
        uid = int(parts[0])
        exp = int(parts[1])
        given_sig = parts[2]
    except (ValueError, TypeError):
        return None
    if exp < int(time.time()):
        return None
    payload = f"{file_id}:{uid}:{exp}"
    expected_sig = hmac.new(_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(given_sig, expected_sig):
        return None
    return uid


def _sanitize_thumb(raw_thumb: Any) -> str | None:
    """Validate optional client-generated JPEG thumbnail data URL (max 15 KB)."""
    if not isinstance(raw_thumb, str) or not raw_thumb.startswith("data:image/jpeg;base64,"):
        return None
    if len(raw_thumb.encode("utf-8")) > MAX_THUMB_BYTES:
        return None
    return raw_thumb


def _cloud_config() -> tuple[str, str, str]:
    """Return (supabase_url, supabase_key, bucket) from runtime config."""
    url = (_config.SUPABASE_URL or "").strip().rstrip("/")
    key = (_config.SUPABASE_KEY or "").strip()
    bucket = (_config.SUPABASE_STORAGE_BUCKET or "netchat-uploads").strip() or "netchat-uploads"
    return url, key, bucket


def apply_cloudinary_transforms(
    url: str | None,
    *,
    kind: str = "image",
    transforms: str = "f_auto,q_auto",
) -> str:
    """Inject Cloudinary CDN delivery transforms (f_auto,q_auto) idempotently.

    Only transforms HTTPS/HTTP URLs served from res.cloudinary.com for image/video
    assets using the /upload/ delivery segment. Non-Cloudinary and raw URLs are
    returned unchanged.
    """
    raw = (url or "").strip()
    if not raw or not transforms or kind not in {"image", "video", "avatar", "photo"}:
        return raw
    from urllib.parse import urlparse

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        return raw
    host = (parsed.hostname or "").lower()
    if host != "res.cloudinary.com":
        return raw
    if "/raw/upload/" in parsed.path:
        return raw
    marker = "/upload/"
    idx = parsed.path.find(marker)
    if idx == -1:
        return raw
    after = parsed.path[idx + len(marker) :]
    first_seg = after.split("/", 1)[0] if after else ""
    if "f_auto" in first_seg and "q_auto" in first_seg:
        return raw
    prefix = parsed.path[: idx + len(marker)]
    new_path = f"{prefix}{transforms.strip('/')}/{after.lstrip('/')}"
    rebuilt = f"{parsed.scheme}://{parsed.netloc}{new_path}"
    if parsed.query:
        rebuilt = f"{rebuilt}?{parsed.query}"
    if parsed.fragment:
        rebuilt = f"{rebuilt}#{parsed.fragment}"
    return rebuilt


def use_cloud_storage() -> bool:
    """Return True when Supabase Storage credentials are configured."""
    url, key, bucket = _cloud_config()
    return bool(url and key and bucket)


def _parse_cloud_uri(stored_path: str) -> tuple[str, str] | None:
    """Parse 'supabase://<bucket>/<object_key>' into (bucket, object_key)."""
    if not stored_path.startswith(CLOUD_URI_PREFIX):
        return None
    rest = stored_path[len(CLOUD_URI_PREFIX) :]
    bucket, sep, object_key = rest.partition("/")
    if not sep or not bucket or not object_key:
        return None
    return bucket, object_key


def _upload_to_supabase(object_key: str, data: bytes, mime: str) -> str:
    """Upload bytes to Supabase Storage and return a persistent 'supabase://...' URI."""
    url, key, bucket = _cloud_config()
    endpoint = f"{url}/storage/v1/object/{quote(bucket, safe='')}/{quote(object_key, safe='/')}"
    resp = httpx.post(
        endpoint,
        content=data,
        headers={
            "Authorization": f"Bearer {key}",
            "apikey": key,
            "Content-Type": mime,
            "x-upsert": "true",
        },
        timeout=30.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Supabase upload failed ({resp.status_code}): {resp.text[:200]}")
    returned_key = f"{bucket}/{object_key}"
    try:
        body = resp.json()
        if isinstance(body, dict) and body.get("Key"):
            returned_key = str(body["Key"]).lstrip("/")
    except Exception:
        pass
    return f"{CLOUD_URI_PREFIX}{returned_key}"


def create_cloud_signed_url(
    stored_path: str,
    expires_in: int = FILE_URL_TTL_SECONDS,
    download_name: str | None = None,
) -> str | None:
    """Create a short-lived signed download URL from Supabase Storage."""
    parsed = _parse_cloud_uri(stored_path)
    if parsed is None:
        return None
    bucket, object_key = parsed
    url, key, _ = _cloud_config()
    if not url or not key:
        return None
    endpoint = f"{url}/storage/v1/object/sign/{quote(bucket, safe='')}/{quote(object_key, safe='/')}"
    resp = httpx.post(
        endpoint,
        json={"expiresIn": max(1, int(expires_in))},
        headers={
            "Authorization": f"Bearer {key}",
            "apikey": key,
        },
        timeout=15.0,
    )
    if resp.status_code >= 400:
        return None
    body = resp.json()
    signed = str(body.get("signedURL") or body.get("signedUrl") or "").strip()
    if not signed:
        return None
    if signed.startswith("/storage/v1/"):
        signed = f"{url}{signed}"
    elif signed.startswith("/"):
        signed = f"{url}/storage/v1{signed}"
    if download_name:
        sep = "&" if "?" in signed else "?"
        signed = f"{signed}{sep}download={quote(download_name)}"
    return signed


def cleanup_stale_parts(max_age_seconds: int = 3600) -> int:
    """Delete leftover .part files in uploads/ older than max_age_seconds."""
    if not UPLOADS_DIR.is_dir():
        return 0
    cutoff = time.time() - max_age_seconds
    removed = 0
    for p in UPLOADS_DIR.glob("*.part"):
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


def _sanitize_waveform(raw_wf: Any) -> str | None:
    """Validate normalized amplitude bars (~1..64 floats in [0.0, 1.0]) and return compact JSON."""
    if raw_wf is None:
        return None
    import json as _json
    data = raw_wf
    if isinstance(raw_wf, str):
        if len(raw_wf) > 4096:
            return None
        try:
            data = _json.loads(raw_wf)
        except Exception:
            return None
    if not isinstance(data, list) or not data:
        return None
    bars: list[float] = []
    for item in data[:64]:
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            continue
        v = float(item)
        if not (0.0 <= v <= 10.0):
            continue
        bars.append(round(max(0.05, min(1.0, v)), 3))
    if not bars:
        return None
    return _json.dumps(bars, separators=(",", ":"))


class FileTransferManager:
    """Manages active chunked uploads and completed file lookups."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Active transfers keyed by id(client)
        self._active: dict[int, dict[str, Any]] = {}
        # Completed files keyed by transfer_id -> (Path, safe_name)
        self._completed: dict[str, tuple[Path, str]] = {}
        # Metadata from last completed upload keyed by transfer_id
        self._completed_meta: dict[str, dict[str, Any]] = {}

    def start(
        self,
        client: Any,
        name: str,
        size: Any,
        chunk_size: Any,
        conversation_id: Any = None,
        mime: Any = None,
        kind: Any = "file",
        duration: Any = None,
        width: Any = None,
        height: Any = None,
        thumb: Any = None,
        caption: Any = "",
        client_msg_id: Any = None,
        reply_to: Any = None,
        is_hd: Any = False,
        duration_ms: Any = None,
        waveform_json: Any = None,
        album_name: Any = None,
        batch_id: Any = None,
        batch_index: Any = None,
        batch_total: Any = None,
    ) -> None:
        """Validate permissions and metadata, then open a temporary .part file in uploads/."""
        settings = db.get_runtime_settings()
        max_mb = int(settings.get("max_file_size_mb", MAX_FILE_SIZE_MB))
        max_bytes = max_mb * 1024 * 1024

        conv_id: int | None = None
        if conversation_id is not None:
            uid = getattr(client, "user_id", None)
            if uid is None:
                client.send({"type": "error", "text": "Authentication required."})
                return
            if not isinstance(conversation_id, int):
                client.send({"type": "error", "text": "Invalid conversation_id."})
                return
            conv_id = conversation_id
            if settings.get("maintenance_mode") and not getattr(client, "is_admin", False):
                client.send({"type": "error", "text": "Server is in maintenance mode."})
                return
            if settings.get("global_read_only") and not getattr(client, "is_admin", False):
                client.send({"type": "error", "text": "Server is currently in global read-only mode."})
                return
            if not db.is_conversation_member(conv_id, uid):
                client.send({"type": "error", "text": "Conversation not found."})
                return
            mute = db.get_mute(getattr(client, "nickname", ""))
            if mute is not None:
                rem = max(1, mute["until_ts"] - int(time.time()))
                client.send({"type": "error", "text": f"You are muted for {rem}s."})
                return
            conv_info = db.get_conversation_for_user(conv_id, uid)
            if conv_info:
                if conv_info["type"] == "dm":
                    members = db.get_conversation_member_ids(conv_id)
                    others = [m for m in members if m != uid]
                    if others and (db.is_blocked(others[0], uid) or db.is_blocked(uid, others[0])):
                        client.send({"type": "error", "text": "Cannot send files in this conversation."})
                        return
                elif conv_info["type"] == "group":
                    if (
                        conv_info.get("announce_only")
                        and conv_info.get("my_role") != "admin"
                        and not getattr(client, "is_admin", False)
                    ):
                        client.send(
                            {
                                "type": "error",
                                "text": "Only group admins can send messages in this group.",
                            }
                        )
                        return
                    rmeta = db.get_room_meta(conv_info.get("name", ""))
                    if rmeta and rmeta["read_only"] and not getattr(client, "is_admin", False):
                        client.send({"type": "error", "text": f"Group '{conv_info['name']}' is read-only."})
                        return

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
        clean_kind = str(kind or "file").strip().lower()
        if clean_kind not in _ALLOWED_KINDS:
            clean_kind = "file"

        clean_duration = float(duration) if isinstance(duration, (int, float)) and duration >= 0 else None
        clean_dur_ms = (
            int(duration_ms)
            if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and 0 <= duration_ms <= 3_600_000
            else (int(round(clean_duration * 1000)) if clean_duration is not None else None)
        )
        if clean_duration is None and clean_dur_ms is not None:
            clean_duration = round(clean_dur_ms / 1000.0, 2)
        clean_wf = _sanitize_waveform(waveform_json)
        clean_hd = bool(is_hd)
        clean_album = str(album_name or "").strip()[:60] or None
        raw_bid = str(batch_id or "").strip()
        clean_batch_id = re.sub(r"[^A-Za-z0-9_-]", "", raw_bid)[:64] or None
        clean_batch_idx = int(batch_index) if isinstance(batch_index, int) and 0 <= batch_index < 20 else None
        clean_batch_tot = int(batch_total) if isinstance(batch_total, int) and 1 <= batch_total <= 20 else None
        clean_width = int(width) if isinstance(width, int) and 0 < width <= 16384 else None
        clean_height = int(height) if isinstance(height, int) and 0 < height <= 16384 else None
        clean_thumb = _sanitize_thumb(thumb)
        clean_caption = str(caption or "").strip()[: int(settings.get("max_message_length", 500))]
        clean_cmid = str(client_msg_id or "").strip() or f"file-{secrets.token_hex(8)}"
        clean_reply = reply_to if isinstance(reply_to, int) else None

        transfer_id = secrets.token_hex(16)
        cloud = use_cloud_storage()

        # Abort any previous incomplete transfer from this client
        self.cleanup_client(client)

        if cloud:
            state_storage: dict[str, Any] = {
                "cloud": True,
                "buf": io.BytesIO(),
            }
        else:
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            part_path = UPLOADS_DIR / f"{transfer_id}.part"
            state_storage = {
                "cloud": False,
                "part_path": part_path,
                "fh": open(part_path, "wb"),
            }

        with self._lock:
            self._active[id(client)] = {
                "id": transfer_id,
                "name": safe_name,
                "expected_size": size,
                "max_bytes": max_bytes,
                **state_storage,
                "expected_seq": 0,
                "bytes_received": 0,
                "chunks_ok": 0,
                "retries": 0,
                "conversation_id": conv_id,
                "requested_kind": clean_kind,
                "duration": clean_duration,
                "duration_ms": clean_dur_ms,
                "waveform_json": clean_wf,
                "is_hd": clean_hd,
                "album_name": clean_album,
                "batch_id": clean_batch_id,
                "batch_index": clean_batch_idx,
                "batch_total": clean_batch_tot,
                "width": clean_width,
                "height": clean_height,
                "thumb": clean_thumb,
                "caption": clean_caption,
                "client_msg_id": clean_cmid,
                "reply_to": clean_reply,
                # Flow control by bytes/sec (2 MB/s, 4 MB burst)
                "byte_bucket": TokenBucket(rate=2 * 1024 * 1024, capacity=4 * 1024 * 1024),
            }

        client.send({"type": "file_ack", "seq": -1, "ok": True, "id": transfer_id})

    def cancel(self, client: Any) -> None:
        """Cancel an active upload from this client and delete its .part file."""
        self.cleanup_client(client)
        client.send({"type": "file_ack", "seq": -2, "ok": True, "cancelled": True})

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

        max_bytes = int(state.get("max_bytes", MAX_FILE_BYTES))
        if state["bytes_received"] + len(raw_bytes) > max_bytes:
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

        if state.get("cloud"):
            state["buf"].write(raw_bytes)
        else:
            state["fh"].write(raw_bytes)
            state["fh"].flush()
        state["bytes_received"] += len(raw_bytes)
        state["expected_seq"] += 1
        state["chunks_ok"] += 1

        client.send({"type": "file_ack", "seq": seq, "ok": True})

    def end(self, client: Any, sha256_hex: Any) -> tuple[str, str, int] | None:
        """Verify whole-file SHA-256, sniff MIME, finalize in cloud or uploads/, and return metadata."""
        with self._lock:
            state = self._active.pop(id(client), None)

        if state is None:
            client.send({"type": "error", "text": "No active file transfer to finish."})
            return None

        is_cloud = bool(state.get("cloud"))
        transfer_id: str = state["id"]
        safe_name: str = state["name"]
        bytes_received: int = state["bytes_received"]
        chunks_ok: int = state["chunks_ok"]
        retries: int = state["retries"]

        if is_cloud:
            payload = state["buf"].getvalue()
            state["buf"].close()
            computed_sha = hashlib.sha256(payload).hexdigest().lower()
            first_bytes = payload[:64]
            part_path: Path | None = None
        else:
            state["fh"].close()
            part_path = state["part_path"]
            payload = b""
            hasher = hashlib.sha256()
            first_bytes = b""
            with open(part_path, "rb") as rf:
                while block := rf.read(65536):
                    if not first_bytes:
                        first_bytes = block[:64]
                    hasher.update(block)
            computed_sha = hasher.hexdigest().lower()

        expected_sha = str(sha256_hex or "").strip().lower()
        if expected_sha and expected_sha != computed_sha:
            if part_path is not None:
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

        detected_mime = detect_mime(safe_name, first_bytes, state["requested_kind"])
        final_kind = state["requested_kind"]
        # Downgrade media kind to generic "file" if magic bytes didn't match safe media
        if final_kind in {"image", "video", "audio", "voice"} and detected_mime not in INLINE_SAFE_MIMES:
            final_kind = "file"

        if is_cloud:
            try:
                stored_path = _upload_to_supabase(
                    f"{transfer_id}_{safe_name}", payload, detected_mime
                )
            except Exception as exc:
                log_app("WARNING", f"Cloud upload failed for {safe_name}: {exc}")
                client.send({"type": "error", "text": "Cloud file upload failed."})
                return None
        else:
            assert part_path is not None
            final_path = UPLOADS_DIR / f"{transfer_id}_{safe_name}"
            os.replace(part_path, final_path)
            stored_path = str(final_path)

        meta = {
            "file_id": transfer_id,
            "name": safe_name,
            "size": bytes_received,
            "mime": detected_mime,
            "kind": final_kind,
            "sha256": computed_sha,
            "duration": state["duration"],
            "duration_ms": state["duration_ms"],
            "waveform_json": state["waveform_json"],
            "is_hd": state["is_hd"],
            "album_name": state["album_name"],
            "batch_id": state["batch_id"],
            "batch_index": state["batch_index"],
            "batch_total": state["batch_total"],
            "width": state["width"],
            "height": state["height"],
            "thumb": state["thumb"] if final_kind == "image" else None,
            "conversation_id": state["conversation_id"],
            "caption": state["caption"],
            "client_msg_id": state["client_msg_id"],
            "reply_to": state["reply_to"],
        }
        with self._lock:
            self._completed[transfer_id] = (stored_path, safe_name)
            self._completed_meta[transfer_id] = meta

        try:
            db.record_file(
                transfer_id,
                safe_name,
                bytes_received,
                getattr(client, "nickname", ""),
                getattr(client, "room", "general"),
                stored_path,
                conversation_id=state["conversation_id"],
                uploader_id=getattr(client, "user_id", None),
                mime=detected_mime,
                sha256=computed_sha,
                kind=final_kind,
                duration=state["duration"],
                width=state["width"],
                height=state["height"],
                thumb=meta["thumb"],
                is_hd=state["is_hd"],
                duration_ms=state["duration_ms"],
                waveform_json=state["waveform_json"],
                album_name=state["album_name"],
            )
        except Exception:
            pass

        log_app(
            "INFO",
            f"File {safe_name} ({bytes_received}B, mime={detected_mime}, chunks={chunks_ok}, retries={retries}, ok) from {client.nickname}",
        )
        return transfer_id, safe_name, bytes_received

    def get_completed_meta(self, transfer_id: str) -> dict[str, Any] | None:
        """Return rich metadata for a recently completed transfer."""
        with self._lock:
            meta = self._completed_meta.get(transfer_id)
            return dict(meta) if meta else None

    def cleanup_client(self, client: Any) -> None:
        """Remove and delete any incomplete upload buffer or .part file on cancel/disconnect."""
        with self._lock:
            state = self._active.pop(id(client), None)
        if state is None:
            return
        if state.get("cloud"):
            try:
                state["buf"].close()
            except Exception:
                pass
        else:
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

    def delete_stored_file(self, stored_path: str) -> None:
        """Delete a stored file from Supabase Storage or local uploads/."""
        if not stored_path:
            return
        parsed = _parse_cloud_uri(stored_path)
        if parsed is not None:
            bucket, object_key = parsed
            url, key, _ = _cloud_config()
            if url and key:
                try:
                    httpx.request(
                        "DELETE",
                        f"{url}/storage/v1/object/{quote(bucket, safe='')}",
                        json={"prefixes": [object_key]},
                        headers={
                            "Authorization": f"Bearer {key}",
                            "apikey": key,
                        },
                        timeout=15.0,
                    )
                except Exception as exc:
                    log_app("WARNING", f"Failed to delete cloud object {object_key}: {exc}")
            return
        try:
            target_path = Path(stored_path).resolve()
            uploads_root = UPLOADS_DIR.resolve()
            if (target_path.parent == uploads_root or uploads_root in target_path.parents) and target_path.is_file():
                target_path.unlink(missing_ok=True)
        except OSError:
            pass

    def resolve_file_target(self, file_id: str) -> tuple[str, Path | str, str] | None:
        """Return ('cloud', uri, name) or ('local', Path, name) for an active completed file."""
        if not file_id or not file_id.isalnum():
            return None
        try:
            row = db.get_file_record(file_id)
        except Exception:
            row = None
        if row is not None:
            if row.get("deleted_at") is not None:
                return None
            stored = str(row["path"])
            name = str(row["name"])
        else:
            with self._lock:
                entry = self._completed.get(file_id)
            if entry is None:
                return None
            stored = str(entry[0])
            name = entry[1]

        if stored.startswith(CLOUD_URI_PREFIX):
            if _parse_cloud_uri(stored) is None:
                return None
            return "cloud", stored, name

        resolved = Path(stored).resolve()
        uploads_root = UPLOADS_DIR.resolve()
        if resolved.parent != uploads_root or not resolved.is_file():
            return None
        return "local", resolved, name

    def resolve_file(self, file_id: str) -> tuple[Path, str] | None:
        """Return (resolved_path, original_name) for a local completed transfer_id."""
        target = self.resolve_file_target(file_id)
        if target is None or target[0] != "local":
            return None
        assert isinstance(target[1], Path)
        return target[1], target[2]


file_manager = FileTransferManager()
